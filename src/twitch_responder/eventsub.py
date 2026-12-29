"""Twitch EventSub WebSocket client with seamless reconnect and keepalive handling."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Optional

from .models import ChatMention, ChatMessage

logger = logging.getLogger(__name__)

DEFAULT_EVENTSUB_WS_URL = "wss://eventsub.wss.twitch.tv/ws?keepalive_timeout_seconds=30"


def parse_chat_notification(payload: dict[str, Any]) -> Optional[ChatMessage]:
    """Convert an EventSub channel.chat.message notification payload into ChatMessage."""
    subscription = payload.get("subscription") or {}
    if subscription.get("type") != "channel.chat.message":
        return None

    event = payload.get("event") or {}
    msg_obj = event.get("message") or {}

    mentions: list[ChatMention] = []
    for fragment in msg_obj.get("fragments") or []:
        if fragment.get("type") == "mention" and isinstance(fragment.get("mention"), dict):
            m = fragment["mention"]
            mentions.append(
                ChatMention(
                    user_id=str(m.get("user_id", "")),
                    user_login=str(m.get("user_login", "")).lower(),
                    user_name=str(m.get("user_name", "")),
                )
            )

    return ChatMessage(
        message_id=str(event.get("message_id", "")),
        broadcaster_user_id=str(event.get("broadcaster_user_id", "")),
        broadcaster_user_login=str(event.get("broadcaster_user_login", "")).lower(),
        chatter_user_id=str(event.get("chatter_user_id", "")),
        chatter_user_login=str(event.get("chatter_user_login", "")).lower(),
        chatter_user_name=str(event.get("chatter_user_name") or event.get("chatter_user_login", "")),
        text=str(msg_obj.get("text", "")),
        mentions=tuple(mentions),
    )


SessionReadyCallback = Callable[[str], Awaitable[None]]
ChatMessageCallback = Callable[[ChatMessage], Awaitable[None]]
RevocationCallback = Callable[[str, str], Awaitable[None]]


class EventSubClient:
    """Manages a single Twitch EventSub WebSocket connection when live channels exist.

    Twitch closes an EventSub WebSocket with code 4003 if it has zero subscriptions
    for 10 seconds. The orchestrator calls `ensure_connected()` once at least one
    watched channel is live and `disconnect()` when all watched channels go offline.
    """

    def __init__(
        self,
        session: Any,
        *,
        on_session_ready: SessionReadyCallback,
        on_chat_message: ChatMessageCallback,
        on_revocation: Optional[RevocationCallback] = None,
        ws_url: str = DEFAULT_EVENTSUB_WS_URL,
        keepalive_grace_seconds: float = 15.0,
        max_backoff_seconds: float = 60.0,
    ) -> None:
        self._session = session
        self._on_session_ready = on_session_ready
        self._on_chat_message = on_chat_message
        self._on_revocation = on_revocation
        self._ws_url = ws_url
        self._keepalive_grace = keepalive_grace_seconds
        self._max_backoff = max_backoff_seconds

        self._ws: Any = None
        self._session_id: Optional[str] = None
        self._keepalive_timeout: float = 30.0
        self._runner_task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and not self._ws.closed and self._session_id is not None

    async def ensure_connected(self, wait_timeout: float = 20.0) -> Optional[str]:
        """Start the WebSocket loop if not running and wait until a session_id is ready."""
        if self._runner_task is None or self._runner_task.done():
            self._stop_event.clear()
            self._ready_event.clear()
            self._runner_task = asyncio.create_task(self._run_loop(), name="eventsub-ws")

        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for EventSub WebSocket session_welcome.")
        return self._session_id

    async def disconnect(self) -> None:
        """Stop the WebSocket loop cleanly (e.g. when no watched channels are live)."""
        self._stop_event.set()
        ws = self._ws
        self._ws = None
        self._session_id = None
        self._ready_event.clear()

        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass

        if self._runner_task is not None:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            self._runner_task = None

    async def _receive_json(self, ws: Any, timeout: float) -> Optional[dict[str, Any]]:
        import aiohttp

        msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
        if msg.type == aiohttp.WSMsgType.TEXT:
            return json.loads(msg.data)
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
            logger.info("EventSub WebSocket closed by server (data=%s, extra=%s).", msg.data, msg.extra)
            return None
        if msg.type == aiohttp.WSMsgType.ERROR:
            raise RuntimeError(f"EventSub WebSocket error: {ws.exception()}")
        return {}

    async def _connect_and_welcome(self, url: str) -> tuple[Any, str, float]:
        ws = await self._session.ws_connect(url, heartbeat=None)
        try:
            frame = await self._receive_json(ws, timeout=15.0)
            if not frame:
                raise RuntimeError("EventSub WebSocket closed before session_welcome.")
            msg_type = (frame.get("metadata") or {}).get("message_type")
            if msg_type != "session_welcome":
                raise RuntimeError(f"Expected session_welcome, received {msg_type!r}.")
            sess = (frame.get("payload") or {}).get("session") or {}
            session_id = str(sess.get("id", ""))
            if not session_id:
                raise RuntimeError("session_welcome missing session id.")
            keepalive = float(sess.get("keepalive_timeout_seconds") or 30.0)
            return ws, session_id, keepalive
        except Exception:
            await ws.close()
            raise

    async def _run_loop(self) -> None:
        backoff = 1.0
        next_url = self._ws_url
        is_graceful_reconnect = False

        while not self._stop_event.is_set():
            try:
                logger.info("Connecting to Twitch EventSub WebSocket...")
                ws, session_id, keepalive = await self._connect_and_welcome(next_url)

                old_ws = self._ws
                self._ws = ws
                self._session_id = session_id
                self._keepalive_timeout = keepalive
                backoff = 1.0
                next_url = self._ws_url

                if old_ws is not None and not old_ws.closed:
                    await old_ws.close()

                logger.info(
                    "EventSub WebSocket connected (session_id=%s, keepalive=%.0fs).",
                    session_id,
                    keepalive,
                )

                # On a fresh connect (not a Twitch session_reconnect migration),
                # ask the orchestrator to subscribe to all currently live channels.
                if not is_graceful_reconnect:
                    await self._on_session_ready(session_id)
                is_graceful_reconnect = False
                self._ready_event.set()

                reconnect_url = await self._listen(ws)
                if reconnect_url and not self._stop_event.is_set():
                    logger.info("EventSub requested graceful session_reconnect.")
                    next_url = reconnect_url
                    is_graceful_reconnect = True
                    continue

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("EventSub WebSocket disconnected or failed: %s", exc)

            # Clear state on unexpected disconnect and back off before reconnecting.
            self._ready_event.clear()
            self._session_id = None
            if self._ws is not None and not self._ws.closed:
                try:
                    await self._ws.close()
                except Exception:
                    pass
            self._ws = None
            is_graceful_reconnect = False
            next_url = self._ws_url

            if self._stop_event.is_set():
                break

            logger.info("Reconnecting to EventSub WebSocket in %.1fs...", backoff)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(self._max_backoff, backoff * 2.0)

    async def _listen(self, ws: Any) -> Optional[str]:
        """Listen on an active WebSocket; returns a reconnect_url on session_reconnect."""
        while not self._stop_event.is_set():
            timeout = self._keepalive_timeout + self._keepalive_grace
            try:
                frame = await self._receive_json(ws, timeout=timeout)
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"EventSub keepalive timed out after {timeout:.0f}s with no messages."
                )

            if frame is None:
                return None
            if not frame:
                continue

            msg_type = (frame.get("metadata") or {}).get("message_type")
            payload = frame.get("payload") or {}

            if msg_type == "session_keepalive":
                continue

            if msg_type == "session_reconnect":
                sess = payload.get("session") or {}
                reconnect_url = str(sess.get("reconnect_url") or "")
                return reconnect_url or None

            if msg_type == "revocation":
                sub = payload.get("subscription") or {}
                broadcaster_id = str((sub.get("condition") or {}).get("broadcaster_user_id", ""))
                reason = str(sub.get("status", "revoked"))
                logger.warning(
                    "EventSub subscription revoked for broadcaster_id=%s (reason=%s).",
                    broadcaster_id,
                    reason,
                )
                if self._on_revocation is not None:
                    await self._on_revocation(broadcaster_id, reason)
                continue

            if msg_type == "notification":
                chat_msg = parse_chat_notification(payload)
                if chat_msg is not None:
                    asyncio.create_task(
                        self._dispatch_chat_message(chat_msg),
                        name=f"chat-{chat_msg.broadcaster_user_login}",
                    )

        return None

    async def _dispatch_chat_message(self, chat_msg: ChatMessage) -> None:
        try:
            await self._on_chat_message(chat_msg)
        except Exception:
            logger.exception(
                "Unhandled error processing chat message %s in #%s",
                chat_msg.message_id,
                chat_msg.broadcaster_user_login,
            )
