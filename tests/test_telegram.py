"""Tests for Telegram Bot instant notifications, auto-detect chat_id, and Web UI endpoints."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from twitch_responder.config import ConfigError, parse_config_dict
from twitch_responder.models import ChatMessage, MatchedReply, StreamInfo, TelegramSettings, TwitchUser
from twitch_responder.orchestrator import BotOrchestrator
from twitch_responder.telegram import TelegramError, TelegramNotifier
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


class TestTelegramNotifier(unittest.IsolatedAsyncioTestCase):
    async def test_notify_activation_escapes_html_and_links_twitch(self) -> None:
        captured: list[tuple[str, str, dict | None]] = []

        async def fake_req(method: str, url: str, *, json_body=None):
            captured.append((method, url, json_body))
            return 200, {"ok": True, "result": {"message_id": 1}}

        notifier = TelegramNotifier(requester=fake_req)
        settings = TelegramSettings(
            enabled=True,
            bot_token="123:ABC",
            chat_id="987654",
        )
        matched = MatchedReply(
            rule_name="mention-rule",
            channel_login="streamer_one",
            broadcaster_user_id="100",
            text="Hey <@StreamerOne>!",
            chatter_login="streamer_one",
            notify=True,
        )

        sent = await notifier.notify_activation(settings, matched, "yo <@mybot> & chat!")
        self.assertTrue(sent)
        method, url, body = captured[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://api.telegram.org/bot123:ABC/sendMessage")
        assert body is not None
        self.assertEqual(body["chat_id"], "987654")
        self.assertEqual(body["parse_mode"], "HTML")
        self.assertIn("https://www.twitch.tv/streamer_one", body["text"])
        self.assertIn("&lt;@mybot&gt; &amp; chat!", body["text"])
        self.assertIn("Hey &lt;@StreamerOne&gt;!", body["text"])

    async def test_detect_chat_id_returns_latest_chat(self) -> None:
        async def fake_req(method: str, url: str, *, json_body=None):
            return 200, {
                "ok": True,
                "result": [
                    {"update_id": 1, "message": {"chat": {"id": 111, "first_name": "Old"}}},
                    {"update_id": 2, "message": {"chat": {"id": 555666, "username": "adnaan"}}},
                ],
            }

        notifier = TelegramNotifier(requester=fake_req)
        found = await notifier.detect_chat_id("123:ABC")
        self.assertEqual(found, {"chat_id": "555666", "label": "adnaan"})

    async def test_detect_chat_id_empty_raises_helpful_error(self) -> None:
        async def fake_req(method: str, url: str, *, json_body=None):
            return 200, {"ok": True, "result": []}

        notifier = TelegramNotifier(requester=fake_req)
        with self.assertRaises(TelegramError):
            await notifier.detect_chat_id("123:ABC")

    async def test_env_var_fallback(self) -> None:
        captured: list[tuple[str, str, dict | None]] = []

        async def fake_req(method: str, url: str, *, json_body=None):
            captured.append((method, url, json_body))
            return 200, {"ok": True}

        notifier = TelegramNotifier(requester=fake_req)
        with mock.patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "env_tok", "TELEGRAM_CHAT_ID": "4242"},
            clear=False,
        ):
            await notifier.send_test(TelegramSettings(enabled=True), bot_login="mybot")

        self.assertEqual(captured[0][1], "https://api.telegram.org/botenv_tok/sendMessage")
        self.assertEqual(captured[0][2]["chat_id"], "4242")

    async def test_orchestrator_fires_telegram_instantly_and_web_ui_endpoints(self) -> None:
        events_order: list[str] = []

        async def fake_req(method: str, url: str, *, json_body=None):
            if url.endswith("/getUpdates"):
                return 200, {"ok": True, "result": [{"message": {"chat": {"id": 777, "first_name": "Adnaan"}}}]}
            events_order.append("telegram")
            return 200, {"ok": True}

        async def fake_sleep(seconds: float) -> None:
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
                    "telegram": {
                        "enabled": True,
                        "bot_token": "123:XYZ",
                        "chat_id": "777",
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
        tg = TelegramNotifier(requester=fake_req)
        orch = BotOrchestrator(
            config=cfg,
            helix=helix,
            eventsub=eventsub,
            bot_user=TwitchUser("999", "myaccount", "MyAccount"),
            telegram_notifier=tg,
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

        self.assertEqual(events_order[0], "telegram")
        self.assertEqual(len(helix.sent_messages), 1)

        with tempfile.TemporaryDirectory() as tmp:
            controller = WebUIController(orch, Path(tmp) / "config.json", UIAuth(""))
            detected = await controller.detect_telegram_chat_payload({"bot_token": "123:XYZ"})
            self.assertEqual(detected["chat_id"], "777")
            tested = await controller.test_telegram_payload(
                {"telegram": {"bot_token": "123:XYZ", "chat_id": "777"}}
            )
            self.assertTrue(tested["ok"])
            with self.assertRaises(ConfigError):
                await controller.test_telegram_payload({"telegram": {"bot_token": "", "chat_id": "777"}})


if __name__ == "__main__":
    unittest.main()
