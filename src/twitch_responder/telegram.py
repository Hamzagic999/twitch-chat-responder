"""Instant phone push notifications via Telegram Bot API."""

from __future__ import annotations

import html
import logging
import os
from typing import Any, Awaitable, Callable, Optional

from .models import MatchedReply, TelegramSettings

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramError(RuntimeError):
    """Raised when a Telegram Bot API call fails."""


TelegramRequester = Callable[..., Awaitable[tuple[int, dict[str, Any]]]]


class TelegramNotifier:
    """Sends instant push notifications to Telegram when a Twitch rule triggers."""

    def __init__(
        self,
        session: Any = None,
        *,
        requester: Optional[TelegramRequester] = None,
    ) -> None:
        self._session = session
        self._requester = requester

    def attach_session(self, session: Any) -> None:
        self._session = session

    @staticmethod
    def resolve_bot_token(settings: TelegramSettings) -> str:
        return (settings.bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()

    @staticmethod
    def resolve_chat_id(settings: TelegramSettings) -> str:
        return (settings.chat_id or os.getenv("TELEGRAM_CHAT_ID", "")).strip()

    async def _request(
        self,
        method: str,
        bot_token: str,
        endpoint: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        token = bot_token.strip()
        if not token:
            raise TelegramError(
                "Telegram Bot Token is not configured (paste it in Bot Settings or set TELEGRAM_BOT_TOKEN)."
            )

        url = f"{TELEGRAM_API_BASE}/bot{token}/{endpoint}"
        if self._requester is not None:
            status, payload = await self._requester(method, url, json_body=json_body)
        else:
            if self._session is None:
                raise TelegramError("HTTP session is not attached to TelegramNotifier.")
            async with self._session.request(method, url, json=json_body) as resp:
                status = resp.status
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    payload = {"description": await resp.text()}
                if not isinstance(payload, dict):
                    payload = {"result": payload}

        if not (200 <= status < 300) or not payload.get("ok", True):
            desc = str(payload.get("description") or payload)
            raise TelegramError(f"Telegram API error (HTTP {status}): {desc}")
        return payload

    async def send_html(self, settings: TelegramSettings, html_text: str) -> None:
        token = self.resolve_bot_token(settings)
        chat_id = self.resolve_chat_id(settings)
        if not chat_id:
            raise TelegramError(
                "Telegram Chat ID is not configured (click Auto-Detect Chat ID or set TELEGRAM_CHAT_ID)."
            )

        await self._request(
            "POST",
            token,
            "sendMessage",
            json_body={
                "chat_id": chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_notification": settings.disable_notification,
                "link_preview_options": {"is_disabled": True},
            },
        )

    async def notify_activation(
        self,
        settings: TelegramSettings,
        matched: MatchedReply,
        trigger_text: str,
        *,
        dry_run: bool = False,
    ) -> bool:
        """Send an instant Telegram alert when a Twitch rule matches."""
        if not settings.enabled or not matched.notify:
            return False
        if dry_run and not settings.notify_on_dry_run:
            return False
        if not self.resolve_bot_token(settings) or not self.resolve_chat_id(settings):
            return False

        prefix = "[DRY RUN] " if dry_run else ""
        ch = html.escape(matched.channel_login)
        rule = html.escape(matched.rule_name)
        chatter = html.escape(matched.chatter_login)
        orig = html.escape(trigger_text)
        reply = html.escape(matched.text)
        action_label = "Would reply" if dry_run else "Replying"

        text = (
            f"<b>{prefix}Twitch Triggered</b> — "
            f"<a href=\"https://www.twitch.tv/{ch}\">#{ch}</a>\n"
            f"<b>Rule:</b> <code>{rule}</code>\n"
            f"<b>@{chatter}:</b> {orig}\n"
            f"<b>{action_label}:</b> {reply}"
        )
        await self.send_html(settings, text)
        logger.info(
            "Sent Telegram notification for #%s (rule=%s).",
            matched.channel_login,
            matched.rule_name,
        )
        return True

    async def send_test(self, settings: TelegramSettings, bot_login: str = "") -> None:
        """Send a test Telegram message to confirm instant phone delivery."""
        who = f" (<code>@{html.escape(bot_login)}</code>)" if bot_login else ""
        text = (
            f"<b>Twitch Chat Responder — Test Ping</b>\n"
            f"Connected! You will get an instant ping here whenever a Twitch rule activates{who}."
        )
        await self.send_html(settings, text)

    async def detect_chat_id(self, bot_token: str) -> dict[str, str]:
        """Call getUpdates to automatically discover the user's Telegram chat_id."""
        token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        payload = await self._request("GET", token, "getUpdates")
        updates = payload.get("result") or []

        for item in reversed(updates):
            if not isinstance(item, dict):
                continue
            for key in ("message", "edited_message", "channel_post", "my_chat_member"):
                obj = item.get(key)
                if isinstance(obj, dict) and isinstance(obj.get("chat"), dict):
                    chat = obj["chat"]
                    chat_id = str(chat.get("id", "")).strip()
                    if chat_id:
                        label = (
                            chat.get("username")
                            or chat.get("first_name")
                            or chat.get("title")
                            or chat_id
                        )
                        return {"chat_id": chat_id, "label": str(label)}

        raise TelegramError(
            "No chat found yet. Open your new bot in Telegram, tap Start (or send it 'hi'), "
            "and then click Auto-Detect Chat ID again."
        )
