"""Twitch Helix REST API client for users, streams, EventSub subscriptions, and chat messages."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from .auth import TokenManager
from .models import StreamInfo, TwitchUser

logger = logging.getLogger(__name__)

HELIX_BASE_URL = "https://api.twitch.tv/helix"
MAX_TWITCH_CHAT_LENGTH = 500


class TwitchAPIError(RuntimeError):
    """Raised when a Twitch Helix API call fails."""

    def __init__(self, status: int, message: str, payload: Optional[dict[str, Any]] = None) -> None:
        super().__init__(f"Twitch Helix API error (HTTP {status}): {message}")
        self.status = status
        self.payload = payload or {}


class HelixClient:
    """Async client for Twitch Helix endpoints used by the chat responder."""

    def __init__(self, token_manager: TokenManager, session: Any) -> None:
        self._tokens = token_manager
        self._session = session

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[list[tuple[str, str]]] = None,
        json_body: Optional[dict[str, Any]] = None,
        allow_404: bool = False,
    ) -> dict[str, Any]:
        url = f"{HELIX_BASE_URL}{path}"
        retried_auth = False
        retried_rate_limit = False

        while True:
            token = await self._tokens.get_valid_token()
            headers = {
                "Client-Id": self._tokens.client_id,
                "Authorization": f"Bearer {token}",
            }
            if json_body is not None:
                headers["Content-Type"] = "application/json"

            async with self._session.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
            ) as resp:
                if resp.status == 401 and not retried_auth:
                    retried_auth = True
                    logger.info("Helix %s %s returned 401; refreshing token and retrying.", method, path)
                    await self._tokens.refresh(failed_token=token)
                    continue

                if resp.status == 429 and not retried_rate_limit:
                    retried_rate_limit = True
                    reset_raw = resp.headers.get("Ratelimit-Reset")
                    wait_seconds = 2.0
                    if reset_raw and reset_raw.isdigit():
                        wait_seconds = max(0.5, min(30.0, int(reset_raw) - time.time() + 0.5))
                    logger.warning(
                        "Helix %s %s rate limited (429); retrying in %.1fs.",
                        method,
                        path,
                        wait_seconds,
                    )
                    await asyncio.sleep(wait_seconds)
                    continue

                if resp.status == 204 or (allow_404 and resp.status == 404):
                    return {}

                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = {"message": await resp.text()}
                if not isinstance(payload, dict):
                    payload = {"data": payload}

                if not (200 <= resp.status < 300):
                    msg = str(payload.get("message") or payload.get("error") or payload)
                    raise TwitchAPIError(resp.status, msg, payload)

                return payload

    async def get_users(self, logins: list[str]) -> dict[str, TwitchUser]:
        """Resolve Twitch logins to TwitchUser objects in batches of 100."""
        result: dict[str, TwitchUser] = {}
        unique_logins = sorted({login.strip().lower() for login in logins if login.strip()})
        for i in range(0, len(unique_logins), 100):
            batch = unique_logins[i : i + 100]
            params = [("login", login) for login in batch]
            payload = await self._request("GET", "/users", params=params)
            for item in payload.get("data", []):
                user = TwitchUser(
                    user_id=str(item["id"]),
                    login=str(item["login"]).lower(),
                    display_name=str(item.get("display_name") or item["login"]),
                )
                result[user.login] = user
        return result

    async def get_live_streams(self, user_ids: list[str]) -> dict[str, StreamInfo]:
        """Return currently live streams keyed by broadcaster user_id."""
        live: dict[str, StreamInfo] = {}
        unique_ids = sorted({uid.strip() for uid in user_ids if uid.strip()})
        for i in range(0, len(unique_ids), 100):
            batch = unique_ids[i : i + 100]
            params = [("user_id", uid) for uid in batch] + [("type", "live")]
            payload = await self._request("GET", "/streams", params=params)
            for item in payload.get("data", []):
                if str(item.get("type", "")).lower() != "live":
                    continue
                info = StreamInfo(
                    stream_id=str(item["id"]),
                    user_id=str(item["user_id"]),
                    user_login=str(item["user_login"]).lower(),
                    user_name=str(item.get("user_name") or item["user_login"]),
                    title=str(item.get("title") or ""),
                    game_name=str(item.get("game_name") or ""),
                    started_at=str(item.get("started_at") or ""),
                )
                live[info.user_id] = info
        return live

    async def subscribe_chat_messages(
        self,
        broadcaster_user_id: str,
        user_id: str,
        session_id: str,
    ) -> str:
        """Subscribe a WebSocket session to channel.chat.message (cost: 0 for user auth)."""
        payload = await self._request(
            "POST",
            "/eventsub/subscriptions",
            json_body={
                "type": "channel.chat.message",
                "version": "1",
                "condition": {
                    "broadcaster_user_id": broadcaster_user_id,
                    "user_id": user_id,
                },
                "transport": {
                    "method": "websocket",
                    "session_id": session_id,
                },
            },
        )
        data = payload.get("data") or []
        if not data or "id" not in data[0]:
            raise TwitchAPIError(500, f"Unexpected EventSub subscription response: {payload}", payload)
        return str(data[0]["id"])

    async def delete_subscription(self, subscription_id: str) -> None:
        """Delete an EventSub subscription (no-op if already removed)."""
        await self._request(
            "DELETE",
            "/eventsub/subscriptions",
            params=[("id", subscription_id)],
            allow_404=True,
        )

    async def send_chat_message(
        self,
        broadcaster_id: str,
        sender_id: str,
        message: str,
        reply_parent_message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Send a chat message using Helix POST /helix/chat/messages."""
        cleaned = " ".join(message.splitlines()).strip()
        if len(cleaned) > MAX_TWITCH_CHAT_LENGTH:
            cleaned = cleaned[: MAX_TWITCH_CHAT_LENGTH - 3] + "..."

        body: dict[str, Any] = {
            "broadcaster_id": broadcaster_id,
            "sender_id": sender_id,
            "message": cleaned,
        }
        if reply_parent_message_id:
            body["reply_parent_message_id"] = reply_parent_message_id

        payload = await self._request("POST", "/chat/messages", json_body=body)
        data = payload.get("data") or []
        result = data[0] if data else {}
        if result and not result.get("is_sent", True):
            drop_reason = result.get("drop_reason") or {}
            logger.warning(
                "Twitch dropped chat message in broadcaster_id=%s: %s",
                broadcaster_id,
                drop_reason,
            )
        return result
