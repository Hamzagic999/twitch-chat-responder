"""Orchestrates live stream polling, concurrent overlapping subscriptions, and chat replies."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from typing import Any, Callable, Optional

from .models import (
    AppConfig,
    ChatMessage,
    MatchedReply,
    NtfySettings,
    StreamInfo,
    TelegramSettings,
    TwitchUser,
)
from .ntfy import NtfyNotifier
from .rules import RuleEngine
from .telegram import TelegramNotifier

logger = logging.getLogger(__name__)


class BotOrchestrator:
    """Coordinates live channel detection and simultaneous multi-channel chat replies."""

    def __init__(
        self,
        config: AppConfig,
        helix: Any,
        eventsub: Any,
        bot_user: TwitchUser,
        *,
        notifier: Optional[NtfyNotifier] = None,
        telegram_notifier: Optional[TelegramNotifier] = None,
        rule_engine: Optional[RuleEngine] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        rng: Optional[random.Random] = None,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._config = config
        self._helix = helix
        self._eventsub = eventsub
        self._bot_user = bot_user
        self._notifier = notifier
        self._telegram = telegram_notifier
        self._rules = rule_engine or RuleEngine(
            config=config,
            bot_login=bot_user.login,
            bot_user_id=bot_user.user_id,
            clock=clock,
            rng=rng,
        )
        self._clock = clock
        self._wall_clock = wall_clock
        self._rng = rng or random.Random()
        self._sleep = sleep_fn

        self._watched_by_id: dict[str, TwitchUser] = {}
        self._missing_channels: list[str] = []
        self._live_streams: dict[str, StreamInfo] = {}
        self._subscriptions: dict[str, str] = {}  # broadcaster_user_id -> subscription_id
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=60)

        self._sync_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._last_sent_at: float = -1e9
        self._stop_event = asyncio.Event()
        self._started_at: float = self._wall_clock()
        self._last_poll_at: Optional[float] = None
        self._messages_seen: int = 0
        self._replies_sent: int = 0
        self._pending_reply_tasks: set[asyncio.Task[None]] = set()

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def watched_users(self) -> dict[str, TwitchUser]:
        return dict(self._watched_by_id)

    @property
    def live_streams(self) -> dict[str, StreamInfo]:
        return dict(self._live_streams)

    @property
    def subscriptions(self) -> dict[str, str]:
        return dict(self._subscriptions)

    def _record_event(self, kind: str, message: str, channel: str = "") -> None:
        self._recent_events.appendleft(
            {
                "ts": round(self._wall_clock(), 3),
                "kind": kind,
                "channel": channel,
                "message": message,
            }
        )

    async def initialize(self) -> list[str]:
        """Resolve all configured enabled channel usernames to Twitch user IDs."""
        enabled_logins = [ch.name for ch in self._config.enabled_channels()]
        resolved = await self._helix.get_users(enabled_logins) if enabled_logins else {}

        new_watched: dict[str, TwitchUser] = {}
        missing: list[str] = []
        for login in enabled_logins:
            user = resolved.get(login)
            if user is None:
                missing.append(login)
            else:
                new_watched[user.user_id] = user

        async with self._sync_lock:
            self._watched_by_id = new_watched
            self._missing_channels = missing

        if missing:
            logger.warning(
                "Could not find Twitch channel(s): %s (check spelling in config).",
                ", ".join(missing),
            )
            self._record_event(
                "warning",
                f"Twitch channel(s) not found: {', '.join(missing)}",
            )

        if not new_watched:
            logger.info(
                "No active Twitch channels configured yet. Add channels in the Web UI to start monitoring."
            )
            self._record_event("info", "Waiting for channels to be configured.")
            return missing

        logger.info(
            "Monitoring %d Twitch channel(s) as @%s (id=%s): %s",
            len(new_watched),
            self._bot_user.login,
            self._bot_user.user_id,
            ", ".join(sorted(u.login for u in new_watched.values())),
        )
        return missing

    async def update_config(self, new_config: AppConfig) -> list[str]:
        """Hot-reload configuration live, reconciling watched channels and subscriptions."""
        self._config = new_config
        self._rules.update_config(new_config)
        missing = await self.initialize()

        # Remove live streams / subscriptions for channels that were removed or disabled.
        async with self._sync_lock:
            valid_ids = set(self._watched_by_id.keys())
            removed_ids = set(self._subscriptions.keys()) - valid_ids
            for uid in removed_ids:
                sub_id = self._subscriptions.pop(uid, None)
                self._live_streams.pop(uid, None)
                if sub_id:
                    await self._safe_delete_subscription(uid, sub_id)

            if not valid_ids:
                self._live_streams.clear()
                if self._subscriptions or self._eventsub.is_connected:
                    self._subscriptions.clear()
                    await self._eventsub.disconnect()

        self._record_event(
            "config",
            f"Config updated ({len(self._watched_by_id)} active channel(s), dry_run={new_config.bot.dry_run}).",
        )
        if self._watched_by_id:
            await self.poll_once()
        return missing

    def simulate_message(
        self,
        channel_login: str,
        chatter_login: str,
        text: str,
    ) -> Optional[MatchedReply]:
        """Simulate a chat message against current rules without sending or affecting cooldowns."""
        clean_channel = channel_login.strip().lstrip("#@").lower()
        clean_chatter = chatter_login.strip().lstrip("@").lower()
        synthetic = ChatMessage(
            message_id="sim-msg",
            broadcaster_user_id="sim-broadcaster",
            broadcaster_user_login=clean_channel,
            chatter_user_id="sim-chatter",
            chatter_user_login=clean_chatter,
            chatter_user_name=chatter_login.strip().lstrip("@") or clean_chatter,
            text=text,
        )
        return self._rules.simulate(synthetic)

    async def poll_once(self) -> None:
        """Poll Twitch for live streams and reconcile EventSub subscriptions."""
        if not self._watched_by_id:
            return

        live_now = await self._helix.get_live_streams(list(self._watched_by_id.keys()))
        self._last_poll_at = self._wall_clock()

        async with self._sync_lock:
            prev_ids = set(self._live_streams.keys())
            curr_ids = set(live_now.keys())

            went_live = curr_ids - prev_ids
            went_offline = prev_ids - curr_ids
            self._live_streams = live_now

            for uid in sorted(went_live):
                info = live_now[uid]
                logger.info(
                    "Stream LIVE: #%s (%s) — %s",
                    info.user_login,
                    info.game_name or "No Category",
                    info.title or "(no title)",
                )
                self._record_event(
                    "live",
                    f"Went LIVE ({info.game_name or 'No Category'})",
                    channel=info.user_login,
                )
            for uid in sorted(went_offline):
                user = self._watched_by_id.get(uid)
                login = user.login if user else uid
                logger.info("Stream OFFLINE: #%s", login)
                self._record_event("offline", "Went offline", channel=login)

            if not curr_ids:
                # No watched channels are live; close EventSub WS to avoid Twitch 4003 idle disconnect.
                if self._subscriptions or self._eventsub.is_connected:
                    logger.info("All watched channels are offline; pausing EventSub WebSocket.")
                    self._subscriptions.clear()
                    await self._eventsub.disconnect()
                return

            if len(curr_ids) > 1 and (went_live or went_offline):
                live_names = sorted(info.user_login for info in live_now.values())
                logger.info(
                    "Running in unison across %d overlapping live streams: %s",
                    len(live_names),
                    ", ".join(f"#{name}" for name in live_names),
                )

            # Remove subscriptions for channels that just went offline.
            for uid in went_offline:
                sub_id = self._subscriptions.pop(uid, None)
                if sub_id:
                    await self._safe_delete_subscription(uid, sub_id)

            need_connect = not self._eventsub.is_connected

        # Connect outside _sync_lock so on_session_ready can safely acquire _sync_lock.
        if need_connect:
            session_id = await self._eventsub.ensure_connected()
            if not session_id:
                logger.warning("EventSub WebSocket is not ready yet; will retry on next poll.")
                return

        async with self._sync_lock:
            session_id = self._eventsub.session_id
            if not self._live_streams or not session_id:
                return
            # Subscribe to any live channel not yet subscribed on this session.
            await self._subscribe_missing_locked(session_id)

    async def on_session_ready(self, session_id: str) -> None:
        """Called by EventSubClient when a fresh WebSocket session welcomes us."""
        async with self._sync_lock:
            # Reset old subscription map since subscriptions belong to the new session_id.
            self._subscriptions.clear()
            await self._subscribe_missing_locked(session_id)

    async def on_revocation(self, broadcaster_user_id: str, reason: str) -> None:
        """Called when Twitch revokes a channel.chat.message subscription."""
        async with self._sync_lock:
            self._subscriptions.pop(broadcaster_user_id, None)
        user = self._watched_by_id.get(broadcaster_user_id)
        logger.warning(
            "Removed revoked subscription for #%s (reason=%s).",
            user.login if user else broadcaster_user_id,
            reason,
        )

    async def _subscribe_missing_locked(self, session_id: str) -> None:
        missing_ids = [uid for uid in self._live_streams if uid not in self._subscriptions]
        if not missing_ids:
            return

        async def _sub_one(uid: str) -> None:
            info = self._live_streams.get(uid)
            login = info.user_login if info else uid
            try:
                sub_id = await self._helix.subscribe_chat_messages(
                    broadcaster_user_id=uid,
                    user_id=self._bot_user.user_id,
                    session_id=session_id,
                )
                self._subscriptions[uid] = sub_id
                logger.info("Joined live chat #%s (subscription_id=%s).", login, sub_id)
            except Exception as exc:
                logger.error("Failed to subscribe to chat for #%s: %s", login, exc)

        await asyncio.gather(*(_sub_one(uid) for uid in missing_ids))

    async def _safe_delete_subscription(self, broadcaster_user_id: str, sub_id: str) -> None:
        user = self._watched_by_id.get(broadcaster_user_id)
        login = user.login if user else broadcaster_user_id
        try:
            await self._helix.delete_subscription(sub_id)
            logger.info("Left offline chat #%s (subscription_id=%s).", login, sub_id)
        except Exception as exc:
            logger.warning("Failed to delete subscription %s for #%s: %s", sub_id, login, exc)

    async def handle_chat_message(self, message: ChatMessage) -> None:
        """Handle an incoming chat message from any currently live watched channel."""
        self._messages_seen += 1

        # Only respond while the channel is actively live.
        if message.broadcaster_user_id not in self._live_streams:
            return

        matched = self._rules.evaluate(message)
        if matched is None:
            return

        logger.info(
            "Rule %r matched in #%s from @%s: %r",
            matched.rule_name,
            matched.channel_login,
            matched.chatter_login,
            message.text,
        )

        # Fire instant phone push notifications (Telegram / ntfy) without waiting for reply delay.
        self._dispatch_telegram(matched, message.text)
        self._dispatch_ntfy(matched, message.text)

        # Optional human-like delay before replying.
        delay_min = self._config.bot.reply_delay_min_seconds
        delay_max = self._config.bot.reply_delay_max_seconds
        if delay_max > 0:
            delay = self._rng.uniform(delay_min, delay_max)
            if delay > 0:
                await self._sleep(delay)

        # Re-check that the stream is still live and bot is not shutting down.
        if self._stop_event.is_set() or matched.broadcaster_user_id not in self._live_streams:
            logger.info(
                "Skipping reply in #%s because stream went offline or bot is stopping.",
                matched.channel_login,
            )
            return

        # Global spacing across overlapping live channels to stay well inside Twitch chat limits.
        async with self._send_lock:
            now = self._clock()
            min_gap = self._config.bot.global_rate_limit_seconds
            wait = min_gap - (now - self._last_sent_at)
            if wait > 0:
                await self._sleep(wait)

            if self._config.bot.dry_run:
                self._last_sent_at = self._clock()
                self._replies_sent += 1
                logger.info(
                    "[DRY RUN] Would reply in #%s (rule=%s, thread=%s): %s",
                    matched.channel_login,
                    matched.rule_name,
                    bool(matched.reply_parent_message_id),
                    matched.text,
                )
                self._record_event(
                    "dry_run",
                    f"[{matched.rule_name}] Would reply to @{matched.chatter_login}: {matched.text}",
                    channel=matched.channel_login,
                )
                return

            try:
                await self._helix.send_chat_message(
                    broadcaster_id=matched.broadcaster_user_id,
                    sender_id=self._bot_user.user_id,
                    message=matched.text,
                    reply_parent_message_id=matched.reply_parent_message_id,
                )
                self._last_sent_at = self._clock()
                self._replies_sent += 1
                logger.info(
                    "Sent reply in #%s (rule=%s): %s",
                    matched.channel_login,
                    matched.rule_name,
                    matched.text,
                )
                self._record_event(
                    "reply",
                    f"[{matched.rule_name}] Replied to @{matched.chatter_login}: {matched.text}",
                    channel=matched.channel_login,
                )
            except Exception as exc:
                logger.error("Failed to send reply in #%s: %s", matched.channel_login, exc)
                self._record_event(
                    "error",
                    f"Failed to send reply ({matched.rule_name}): {exc}",
                    channel=matched.channel_login,
                )

    def _dispatch_telegram(self, matched: MatchedReply, trigger_text: str) -> None:
        if self._telegram is None:
            return
        tg_cfg = self._config.bot.telegram
        if not tg_cfg.enabled or not matched.notify:
            return
        if self._config.bot.dry_run and not tg_cfg.notify_on_dry_run:
            return

        async def _send() -> None:
            try:
                sent = await self._telegram.notify_activation(
                    tg_cfg,
                    matched,
                    trigger_text,
                    dry_run=self._config.bot.dry_run,
                )
                if sent:
                    self._record_event(
                        "telegram",
                        f"Pinged phone via Telegram ({matched.rule_name})",
                        channel=matched.channel_login,
                    )
            except Exception as exc:
                logger.warning("Failed to send Telegram notification: %s", exc)
                self._record_event(
                    "warning",
                    f"Telegram notification failed: {exc}",
                    channel=matched.channel_login,
                )

        task = asyncio.create_task(_send(), name=f"tg-{matched.channel_login}")
        self._pending_reply_tasks.add(task)
        task.add_done_callback(self._pending_reply_tasks.discard)

    async def send_test_telegram(self, settings: Optional[TelegramSettings] = None) -> None:
        """Send a test Telegram message using supplied or active settings."""
        if self._telegram is None:
            raise RuntimeError("Telegram notifier is not configured.")
        target = settings or self._config.bot.telegram
        await self._telegram.send_test(target, bot_login=self._bot_user.login)
        self._record_event("telegram", "Sent test push notification to Telegram.")

    async def detect_telegram_chat_id(self, bot_token: str = "") -> dict[str, str]:
        """Auto-detect the user's Telegram chat_id from recent bot messages."""
        if self._telegram is None:
            raise RuntimeError("Telegram notifier is not configured.")
        effective_token = bot_token.strip() or self._config.bot.telegram.bot_token
        return await self._telegram.detect_chat_id(effective_token)

    def _dispatch_ntfy(self, matched: MatchedReply, trigger_text: str) -> None:
        if self._notifier is None:
            return
        ntfy_cfg = self._config.bot.ntfy
        if not ntfy_cfg.enabled or not matched.notify:
            return
        if self._config.bot.dry_run and not ntfy_cfg.notify_on_dry_run:
            return

        async def _send() -> None:
            try:
                sent = await self._notifier.notify_activation(
                    ntfy_cfg,
                    matched,
                    trigger_text,
                    dry_run=self._config.bot.dry_run,
                )
                if sent:
                    self._record_event(
                        "ntfy",
                        f"Pinged phone via ntfy ({matched.rule_name})",
                        channel=matched.channel_login,
                    )
            except Exception as exc:
                logger.warning("Failed to send ntfy notification: %s", exc)
                self._record_event(
                    "warning",
                    f"ntfy notification failed: {exc}",
                    channel=matched.channel_login,
                )

        task = asyncio.create_task(_send(), name=f"ntfy-{matched.channel_login}")
        self._pending_reply_tasks.add(task)
        task.add_done_callback(self._pending_reply_tasks.discard)

    async def send_test_ntfy(self, settings: Optional[NtfySettings] = None) -> None:
        """Send a test ntfy push notification using supplied or active settings."""
        if self._notifier is None:
            raise RuntimeError("ntfy notifier is not configured.")
        target = settings or self._config.bot.ntfy
        await self._notifier.send_test(target, bot_login=self._bot_user.login)
        self._record_event("ntfy", "Sent test push notification to phone.")

    async def run(self) -> None:
        """Main polling loop until stop() is called."""
        await self.initialize()

        while not self._stop_event.is_set():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error while polling Twitch live streams.")

            poll_interval = self._config.bot.poll_interval_seconds
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval)
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        """Gracefully stop polling, pending reply tasks, and EventSub WebSocket."""
        self._stop_event.set()
        for task in list(self._pending_reply_tasks):
            task.cancel()
        await self._eventsub.disconnect()
        self._subscriptions.clear()

    def get_status(self) -> dict[str, Any]:
        """Return a JSON-serializable health/status snapshot."""
        return {
            "status": "ok",
            "uptime_seconds": round(self._wall_clock() - self._started_at, 1),
            "bot_user": self._bot_user.login,
            "dry_run": self._config.bot.dry_run,
            "watched_channels": sorted(u.login for u in self._watched_by_id.values()),
            "missing_channels": list(self._missing_channels),
            "live_channels": sorted(s.user_login for s in self._live_streams.values()),
            "live_details": [
                {
                    "login": s.user_login,
                    "name": s.user_name,
                    "title": s.title,
                    "game_name": s.game_name,
                    "started_at": s.started_at,
                }
                for s in sorted(self._live_streams.values(), key=lambda x: x.user_login)
            ],
            "active_subscriptions": len(self._subscriptions),
            "websocket_connected": bool(self._eventsub.is_connected),
            "messages_seen": self._messages_seen,
            "replies_sent": self._replies_sent,
            "last_poll_at": self._last_poll_at,
            "recent_events": list(self._recent_events),
        }
