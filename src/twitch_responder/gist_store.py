"""Automatic cloud config persistence backed by a private GitHub Gist.

Requires only GITHUB_GIST_TOKEN (a GitHub Personal Access Token with the `gist` scope).
On startup, locates an existing private Gist containing `twitch-chat-responder-config.json`
(or uses GITHUB_GIST_ID if provided). On save, updates the Gist or creates a new secret Gist.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Awaitable, Callable, Optional

from .config import parse_config_dict, serialize_config
from .models import AppConfig

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
GIST_FILENAME = "twitch-chat-responder-config.json"
GIST_DESCRIPTION = "Twitch Chat Responder configuration (managed automatically)"


class GistStoreError(RuntimeError):
    """Raised when reading from or writing to the GitHub Gist store fails."""


GistRequester = Callable[..., Awaitable[tuple[int, Any]]]


class GistConfigStore:
    """Loads and saves AppConfig JSON to a private GitHub Gist."""

    def __init__(
        self,
        token: str,
        *,
        gist_id: str = "",
        filename: str = GIST_FILENAME,
        session: Any = None,
        requester: Optional[GistRequester] = None,
    ) -> None:
        self._token = token.strip()
        self._gist_id = gist_id.strip()
        self._filename = filename
        self._session = session
        self._requester = requester

    @classmethod
    def from_env(cls, session: Any = None) -> Optional["GistConfigStore"]:
        token = os.getenv("GITHUB_GIST_TOKEN", "").strip()
        if not token:
            return None
        gist_id = os.getenv("GITHUB_GIST_ID", "").strip()
        return cls(token=token, gist_id=gist_id, session=session)

    @property
    def gist_id(self) -> str:
        return self._gist_id

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    def attach_session(self, session: Any) -> None:
        self._session = session

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
    ) -> tuple[int, Any]:
        url = f"{GITHUB_API_BASE}{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "twitch-chat-responder",
        }
        if self._requester is not None:
            return await self._requester(method, url, headers=headers, json_body=json_body)
        if self._session is None:
            raise GistStoreError("HTTP session is not attached to GistConfigStore.")
        async with self._session.request(method, url, headers=headers, json=json_body) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = {"message": await resp.text()}
            return resp.status, body

    async def _find_existing_gist_id(self) -> Optional[str]:
        if self._gist_id:
            return self._gist_id

        status, body = await self._request("GET", "/gists?per_page=100")
        if status != 200 or not isinstance(body, list):
            msg = body.get("message") if isinstance(body, dict) else str(body)
            raise GistStoreError(f"GitHub Gist list failed (HTTP {status}): {msg}")

        for item in body:
            if not isinstance(item, dict):
                continue
            files = item.get("files") or {}
            if self._filename in files and item.get("id"):
                self._gist_id = str(item["id"])
                return self._gist_id
        return None

    async def load(self) -> Optional[AppConfig]:
        """Load AppConfig from the private GitHub Gist, or return None if none exists yet."""
        gist_id = await self._find_existing_gist_id()
        if not gist_id:
            logger.info("No existing GitHub Gist config found yet; will create one on first Save.")
            return None

        status, body = await self._request("GET", f"/gists/{gist_id}")
        if status == 404:
            logger.warning("Configured GitHub Gist %s was not found; will create a new one on save.", gist_id)
            self._gist_id = ""
            return None
        if status != 200 or not isinstance(body, dict):
            msg = body.get("message") if isinstance(body, dict) else str(body)
            raise GistStoreError(f"Failed to read GitHub Gist {gist_id} (HTTP {status}): {msg}")

        files = body.get("files") or {}
        file_entry = files.get(self._filename)
        if not isinstance(file_entry, dict):
            return None

        content = str(file_entry.get("content") or "").strip()
        if not content:
            return None

        try:
            raw = json.loads(content)
        except json.JSONDecodeError as exc:
            raise GistStoreError(f"GitHub Gist {gist_id} contains invalid JSON: {exc}") from exc

        cfg = parse_config_dict(raw, allow_empty_channels=True)
        logger.info(
            "Loaded config from private GitHub Gist %s (%d channel(s)).",
            gist_id,
            len(cfg.channels),
        )
        return cfg

    async def save(self, config: AppConfig) -> str:
        """Persist AppConfig to the private GitHub Gist (creating it on first save)."""
        rendered = json.dumps(serialize_config(config), indent=2, ensure_ascii=False) + "\n"
        gist_id = await self._find_existing_gist_id()

        if gist_id:
            status, body = await self._request(
                "PATCH",
                f"/gists/{gist_id}",
                json_body={
                    "description": GIST_DESCRIPTION,
                    "files": {self._filename: {"content": rendered}},
                },
            )
            if status == 200 and isinstance(body, dict):
                logger.info("Synced config to private GitHub Gist %s.", gist_id)
                return gist_id
            if status != 404:
                msg = body.get("message") if isinstance(body, dict) else str(body)
                raise GistStoreError(f"Failed to update GitHub Gist {gist_id} (HTTP {status}): {msg}")
            # If 404, fall through and create a fresh private Gist.
            self._gist_id = ""

        status, body = await self._request(
            "POST",
            "/gists",
            json_body={
                "description": GIST_DESCRIPTION,
                "public": False,
                "files": {self._filename: {"content": rendered}},
            },
        )
        if status not in (200, 201) or not isinstance(body, dict) or not body.get("id"):
            msg = body.get("message") if isinstance(body, dict) else str(body)
            raise GistStoreError(f"Failed to create private GitHub Gist (HTTP {status}): {msg}")

        self._gist_id = str(body["id"])
        logger.info("Created private GitHub Gist %s for automatic config sync.", self._gist_id)
        return self._gist_id
