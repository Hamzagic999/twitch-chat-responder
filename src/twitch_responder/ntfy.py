"""Instant phone push notifications via ntfy (https://ntfy.sh or self-hosted)."""

from __future__ import annotations

import logging
import os
import urllib.parse
from typing import Any, Awaitable, Callable, Optional

from .models import MatchedReply, NtfySettings

logger = logging.getLogger(__name__)


class NtfyError(RuntimeError):
    """Raised when sending an ntfy notification fails."""


NtfyPostFn = Callable[[str, bytes, dict[str, str]], Awaitable[tuple[int, str]]]


def _sanitize_header(value: str) -> str:
    """Keep HTTP header values single-line ASCII so aiohttp/ntfy accept them cleanly."""
    single_line = " ".join(value.splitlines()).strip()
    return single_line.encode("ascii", errors="ignore").decode("ascii").strip()


class NtfyNotifier:
    """Sends instant push notifications to ntfy when a Twitch rule triggers."""

    def __init__(
        self,
        session: Any = None,
        *,
        poster: Optional[NtfyPostFn] = None,
    ) -> None:
        self._session = session
        self._poster = poster

    def attach_session(self, session: Any) -> None:
        self._session = session

    @staticmethod
    def resolve_topic(settings: NtfySettings) -> str:
        return (settings.topic or os.getenv("NTFY_TOPIC", "")).strip().lstrip("/")

    @staticmethod
    def resolve_token(settings: NtfySettings) -> str:
        return (settings.token or os.getenv("NTFY_TOKEN", "")).strip()

    async def send(
        self,
        settings: NtfySettings,
        *,
        title: str,
        body: str,
        click_url: Optional[str] = None,
    ) -> None:
        topic = self.resolve_topic(settings)
        if not topic:
            raise NtfyError("ntfy topic is not configured.")

        base = settings.server_url.rstrip("/")
        url = f"{base}/{urllib.parse.quote(topic, safe='')}"

        headers: dict[str, str] = {
            "Title": _sanitize_header(title) or "Twitch Chat Responder",
            "Priority": settings.priority,
        }
        if settings.tags:
            tags_clean = _sanitize_header(settings.tags)
            if tags_clean:
                headers["Tags"] = tags_clean
        if click_url:
            headers["Click"] = _sanitize_header(click_url)

        token = self.resolve_token(settings)
        if token:
            headers["Authorization"] = f"Bearer {token}"

        encoded_body = body.encode("utf-8")

        if self._poster is not None:
            status, resp_text = await self._poster(url, encoded_body, headers)
        else:
            if self._session is None:
                raise NtfyError("HTTP session is not attached to NtfyNotifier.")
            async with self._session.post(url, data=encoded_body, headers=headers) as resp:
                status = resp.status
                resp_text = await resp.text()

        if not (200 <= status < 300):
            raise NtfyError(f"ntfy returned HTTP {status}: {resp_text.strip()}")

    async def notify_activation(
        self,
        settings: NtfySettings,
        matched: MatchedReply,
        trigger_text: str,
        *,
        dry_run: bool = False,
    ) -> bool:
        """Send an instant activation alert if ntfy is enabled for this rule & mode."""
        if not settings.enabled or not matched.notify:
            return False
        if dry_run and not settings.notify_on_dry_run:
            return False
        if not self.resolve_topic(settings):
            return False

        prefix = "[DRY RUN] " if dry_run else ""
        title = f"{prefix}Twitch #{matched.channel_login} ({matched.rule_name})"
        action_label = "Would reply" if dry_run else "Replying"
        body = (
            f"@{matched.chatter_login} in #{matched.channel_login}:\n"
            f"\"{trigger_text}\"\n\n"
            f"{action_label}: \"{matched.text}\""
        )
        click_url = f"https://www.twitch.tv/{matched.channel_login}"

        await self.send(settings, title=title, body=body, click_url=click_url)
        logger.info(
            "Sent ntfy push notification for #%s (rule=%s).",
            matched.channel_login,
            matched.rule_name,
        )
        return True

    async def send_test(self, settings: NtfySettings, bot_login: str = "") -> None:
        """Send a test push notification to verify phone delivery."""
        who = f" (@{bot_login})" if bot_login else ""
        await self.send(
            settings,
            title="Twitch Chat Responder - Test Ping",
            body=f"Success! Your phone will be pinged instantly whenever a Twitch rule activates{who}.",
            click_url="https://www.twitch.tv",
        )
