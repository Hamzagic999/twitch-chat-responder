"""Tests for ntfy instant phone notifications, orchestrator integration, and UI test ping."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from twitch_responder.config import ConfigError, parse_config_dict
from twitch_responder.models import ChatMessage, MatchedReply, NtfySettings, StreamInfo, TwitchUser
from twitch_responder.ntfy import NtfyError, NtfyNotifier
from twitch_responder.orchestrator import BotOrchestrator
from twitch_responder.web_ui import UIAuth, WebUIController


class FakeHelix:
    def __init__(self, users: dict[str, TwitchUser]) -> None:
        self._users = users
        self.live_streams: dict[str, StreamInfo] = {}
        self.sent_messages: list[dict] = []

    async def get_users(self, logins: list[str]) -> dict[str, TwitchUser]:
        return {login: self._users[login] for login in logins if login in self._users}

    async def get_live_streams(self, user_ids: list[str]) -> dict[str, StreamInfo]:
        return {uid: info for uid, info in self.live_streams.items() if uid in user_ids}

    async def subscribe_chat_messages(self, broadcaster_user_id: str, user_id: str, session_id: str) -> str:
        return "sub-1"

    async def delete_subscription(self, subscription_id: str) -> None:
        return None

    async def send_chat_message(self, broadcaster_id: str, sender_id: str, message: str, reply_parent_message_id=None) -> dict:
        self.sent_messages.append({"broadcaster_id": broadcaster_id, "message": message})
        return {"is_sent": True}


class FakeEventSub:
    def __init__(self) -> None:
        self.session_id = None
        self.on_session_ready = None

    @property
    def is_connected(self) -> bool:
        return self.session_id is not None

    async def ensure_connected(self):
        self.session_id = "ws-1"
        if self.on_session_ready:
            await self.on_session_ready(self.session_id)
        return self.session_id

    async def disconnect(self) -> None:
        self.session_id = None


class TestNtfyNotifier(unittest.IsolatedAsyncioTestCase):
    async def test_notify_activation_sends_headers_click_url_and_token(self) -> None:
        captured: list[tuple[str, bytes, dict[str, str]]] = []

        async def fake_post(url: str, body: bytes, headers: dict[str, str]):
            captured.append((url, body, headers))
            return 200, "ok"

        notifier = NtfyNotifier(poster=fake_post)
        settings = NtfySettings(
            enabled=True,
            server_url="https://ntfy.sh",
            topic="my-secret-topic",
            token="tk_abc123",
            priority="urgent",
            tags="bell,twitch",
        )
        matched = MatchedReply(
            rule_name="streamer-mention",
            channel_login="streamer_one",
            broadcaster_user_id="100",
            text="Hey @StreamerOne!",
            chatter_login="streamer_one",
            notify=True,
        )

        sent = await notifier.notify_activation(settings, matched, "hey @mybot!", dry_run=False)
        self.assertTrue(sent)
        self.assertEqual(len(captured), 1)
        url, body, headers = captured[0]
        self.assertEqual(url, "https://ntfy.sh/my-secret-topic")
        self.assertEqual(headers["Priority"], "urgent")
        self.assertEqual(headers["Click"], "https://www.twitch.tv/streamer_one")
        self.assertEqual(headers["Authorization"], "Bearer tk_abc123")
        self.assertIn("streamer_one", headers["Title"])
        self.assertIn("hey @mybot!", body.decode("utf-8"))
        self.assertIn("Hey @StreamerOne!", body.decode("utf-8"))

    async def test_skips_when_rule_notify_false_or_dry_run_disabled(self) -> None:
        calls = 0

        async def fake_post(url, body, headers):
            nonlocal calls
            calls += 1
            return 200, "ok"

        notifier = NtfyNotifier(poster=fake_post)
        settings = NtfySettings(enabled=True, topic="t1", notify_on_dry_run=False)
        matched_muted = MatchedReply("r1", "ch1", "1", "hi", chatter_login="u1", notify=False)
        matched_loud = MatchedReply("r1", "ch1", "1", "hi", chatter_login="u1", notify=True)

        self.assertFalse(await notifier.notify_activation(settings, matched_muted, "ping"))
        self.assertFalse(await notifier.notify_activation(settings, matched_loud, "ping", dry_run=True))
        self.assertEqual(calls, 0)

    async def test_env_var_fallback_for_topic_and_token(self) -> None:
        captured: list[tuple[str, bytes, dict[str, str]]] = []

        async def fake_post(url, body, headers):
            captured.append((url, body, headers))
            return 200, "ok"

        notifier = NtfyNotifier(poster=fake_post)
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "env-topic", "NTFY_TOKEN": "env-tok"}, clear=False):
            await notifier.send_test(NtfySettings(enabled=True), bot_login="mybot")

        self.assertEqual(captured[0][0], "https://ntfy.sh/env-topic")
        self.assertEqual(captured[0][2]["Authorization"], "Bearer env-tok")

    async def test_http_error_raises_ntfy_error(self) -> None:
        async def fake_post(url, body, headers):
            return 403, "forbidden"

        notifier = NtfyNotifier(poster=fake_post)
        with self.assertRaises(NtfyError):
            await notifier.send_test(NtfySettings(enabled=True, topic="private"))

    async def test_orchestrator_fires_ntfy_instantly_and_web_ui_test_endpoint(self) -> None:
        events_order: list[str] = []

        async def fake_post(url, body, headers):
            events_order.append("ntfy")
            return 200, "ok"

        async def fake_sleep(seconds: float) -> None:
            # Yield once so the instant ntfy task runs before the delayed chat reply.
            await asyncio.sleep(0)
            events_order.append(f"delay:{seconds}")

        cfg = parse_config_dict(
            {
                "bot": {
                    "poll_interval_seconds": 10,
                    "reply_delay_min_seconds": 2.0,
                    "reply_delay_max_seconds": 2.0,
                    "default_cooldown_seconds": 0,
                    "global_rate_limit_seconds": 0,
                    "ntfy": {
                        "enabled": True,
                        "topic": "live-alerts",
                        "priority": "high",
                    },
                },
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "ping-me",
                                "trigger_type": "mention",
                                "from_users": ["streamer_one"],
                                "notify": True,
                                "replies": ["Here!"],
                            }
                        ],
                    }
                ],
            }
        )

        helix = FakeHelix({"streamer_one": TwitchUser("100", "streamer_one", "StreamerOne")})
        helix.live_streams = {
            "100": StreamInfo("s1", "100", "streamer_one", "StreamerOne", "Live", "Chat", "2026-12-29T00:00:00Z")
        }
        eventsub = FakeEventSub()
        notifier = NtfyNotifier(poster=fake_post)
        orch = BotOrchestrator(
            config=cfg,
            helix=helix,
            eventsub=eventsub,
            bot_user=TwitchUser("999", "myaccount", "MyAccount"),
            notifier=notifier,
            sleep_fn=fake_sleep,
        )
        eventsub.on_session_ready = orch.on_session_ready
        await orch.initialize()
        await orch.poll_once()

        await orch.handle_chat_message(
            ChatMessage(
                message_id="m1",
                broadcaster_user_id="100",
                broadcaster_user_login="streamer_one",
                chatter_user_id="100",
                chatter_user_login="streamer_one",
                chatter_user_name="StreamerOne",
                text="yo @myaccount",
            )
        )
        await asyncio.sleep(0)

        # ntfy ping fired BEFORE the reply delay finished!
        self.assertEqual(events_order[0], "ntfy")
        self.assertEqual(len(helix.sent_messages), 1)

        # Web UI test endpoint works and validates missing topic
        with tempfile.TemporaryDirectory() as tmp:
            controller = WebUIController(orch, Path(tmp) / "config.json", UIAuth(""))
            ok = await controller.test_ntfy_payload({"ntfy": {"topic": "test-topic", "priority": "high"}})
            self.assertTrue(ok["ok"])
            with self.assertRaises(ConfigError):
                await controller.test_ntfy_payload({"ntfy": {"topic": "", "priority": "high"}})


if __name__ == "__main__":
    unittest.main()
