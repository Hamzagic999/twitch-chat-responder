"""Twitch OAuth user token management with automatic refresh and persistence."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
TWITCH_VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
REQUIRED_SCOPES = frozenset({"user:read:chat", "user:write:chat"})


class AuthError(RuntimeError):
    """Raised when Twitch OAuth authentication or refresh fails."""


@dataclass(frozen=True)
class TokenValidation:
    """Result from Twitch's /oauth2/validate endpoint."""

    client_id: str
    login: str
    user_id: str
    scopes: frozenset[str]
    expires_in: int


HttpRequester = Callable[..., Awaitable[tuple[int, dict[str, Any]]]]


class TokenManager:
    """Manages Twitch User Access Tokens with automatic refresh and lock coordination."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        access_token: str = "",
        token_store_path: Optional[str | Path] = None,
        refresh_margin_seconds: float = 300.0,
        session: Any = None,
        requester: Optional[HttpRequester] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self._refresh_token = refresh_token.strip()
        self._access_token = access_token.strip()
        self._expires_at: float = 0.0
        self._refresh_margin = refresh_margin_seconds
        self._session = session
        self._requester = requester
        self._clock = clock
        self._lock = asyncio.Lock()
        self._store_path = Path(token_store_path) if token_store_path else None

        if not self.client_id or not self.client_secret:
            raise AuthError("TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET are required.")

        self._load_persisted_tokens()

        if not self._refresh_token and not self._access_token:
            raise AuthError(
                "TWITCH_REFRESH_TOKEN is required (run `python3 scripts/get_token.py` to generate one)."
            )

    @property
    def access_token(self) -> str:
        return self._access_token

    @property
    def refresh_token(self) -> str:
        return self._refresh_token

    def attach_session(self, session: Any) -> None:
        self._session = session

    def _load_persisted_tokens(self) -> None:
        if not self._store_path or not self._store_path.is_file():
            return
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Could not read persisted token store %s: %s", self._store_path, exc)
            return

        stored_refresh = str(data.get("refresh_token", "")).strip()
        stored_access = str(data.get("access_token", "")).strip()
        stored_expires_at = float(data.get("expires_at", 0.0) or 0.0)

        if stored_refresh:
            self._refresh_token = stored_refresh
        if stored_access and stored_expires_at > self._clock():
            self._access_token = stored_access
            self._expires_at = stored_expires_at
            logger.info("Loaded cached Twitch tokens from %s", self._store_path)

    def _persist_tokens(self) -> None:
        if not self._store_path:
            return
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "access_token": self._access_token,
                "refresh_token": self._refresh_token,
                "expires_at": self._expires_at,
                "updated_at": self._clock(),
            }
            tmp_path = self._store_path.with_suffix(self._store_path.suffix + ".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            tmp_path.replace(self._store_path)
        except OSError as exc:
            logger.warning("Unable to persist refreshed Twitch tokens to %s: %s", self._store_path, exc)

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        data: Optional[dict[str, str]] = None,
    ) -> tuple[int, dict[str, Any]]:
        if self._requester is not None:
            return await self._requester(method, url, headers=headers, data=data)
        if self._session is None:
            raise AuthError("HTTP session is not attached to TokenManager.")
        async with self._session.request(method, url, headers=headers, data=data) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                text = await resp.text()
                body = {"message": text}
            if not isinstance(body, dict):
                body = {"data": body}
            return resp.status, body

    async def get_valid_token(self) -> str:
        """Return a valid user access token, refreshing automatically when needed."""
        now = self._clock()
        if self._access_token and (self._expires_at == 0.0 or now < self._expires_at - self._refresh_margin):
            return self._access_token
        return await self.refresh()

    async def refresh(self, failed_token: Optional[str] = None) -> str:
        """Refresh the Twitch OAuth access token safely under an asyncio lock."""
        async with self._lock:
            # If another coroutine already refreshed the token while we waited, reuse it.
            if (
                failed_token is not None
                and self._access_token
                and self._access_token != failed_token
                and (self._expires_at == 0.0 or self._clock() < self._expires_at - self._refresh_margin)
            ):
                return self._access_token

            if not self._refresh_token:
                raise AuthError("Cannot refresh Twitch token: TWITCH_REFRESH_TOKEN is empty.")

            logger.info("Refreshing Twitch OAuth access token...")
            status, payload = await self._request_json(
                "POST",
                TWITCH_TOKEN_URL,
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                },
            )
            if status != 200 or "access_token" not in payload:
                message = payload.get("message") or payload.get("error_description") or str(payload)
                raise AuthError(f"Twitch OAuth token refresh failed (HTTP {status}): {message}")

            self._access_token = str(payload["access_token"])
            if payload.get("refresh_token"):
                self._refresh_token = str(payload["refresh_token"])
            expires_in = float(payload.get("expires_in", 14400))
            self._expires_at = self._clock() + expires_in
            self._persist_tokens()
            logger.info("Twitch OAuth access token refreshed (expires in %.0fs).", expires_in)
            return self._access_token

    async def validate(self) -> TokenValidation:
        """Validate the current token (refreshing if needed) and verify required scopes."""
        token = await self.get_valid_token()
        status, payload = await self._request_json(
            "GET",
            TWITCH_VALIDATE_URL,
            headers={"Authorization": f"OAuth {token}"},
        )
        if status == 401 and self._refresh_token:
            token = await self.refresh(failed_token=token)
            status, payload = await self._request_json(
                "GET",
                TWITCH_VALIDATE_URL,
                headers={"Authorization": f"OAuth {token}"},
            )

        if status != 200:
            message = payload.get("message") or str(payload)
            raise AuthError(f"Twitch token validation failed (HTTP {status}): {message}")

        expires_in = int(payload.get("expires_in", 0))
        if expires_in > 0:
            self._expires_at = self._clock() + expires_in

        scopes = frozenset(str(s) for s in (payload.get("scopes") or []))
        missing = REQUIRED_SCOPES - scopes
        if missing:
            raise AuthError(
                f"Twitch token is missing required scopes: {sorted(missing)}. "
                "Re-run `python3 scripts/get_token.py` to grant `user:read:chat` and `user:write:chat`."
            )

        return TokenValidation(
            client_id=str(payload.get("client_id", "")),
            login=str(payload.get("login", "")).lower(),
            user_id=str(payload.get("user_id", "")),
            scopes=scopes,
            expires_in=expires_in,
        )
