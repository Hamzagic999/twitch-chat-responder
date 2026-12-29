"""Tests for Web UI authentication, config persistence/hot-reload, and rule simulator."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from twitch_responder.config import default_empty_config, load_config, serialize_config
from twitch_responder.models import StreamInfo, TwitchUser
from twitch_responder.orchestrator import BotOrchestrator
from twitch_responder.web_ui import STATIC_DIR, UIAuth, WebUIController


class FakeHelix:
    def __init__(self, users: dict[str, TwitchUser]) -> None:
        self._users = users
        self.live_streams: dict[str, StreamInfo] = {}
        self.sub_counter = 0
        self.deleted_subs: list[str] = []

    async def get_users(self, logins: list[str]) -> dict[str, TwitchUser]:
        return {login: self._users[login] for login in logins if login in self._users}

    async def get_live_streams(self, user_ids: list[str]) -> dict[str, StreamInfo]:
        return {uid: info for uid, info in self.live_streams.items() if uid in user_ids}

    async def subscribe_chat_messages(self, broadcaster_user_id: str, user_id: str, session_id: str) -> str:
        self.sub_counter += 1
        return f"sub-{self.sub_counter}"

    async def delete_subscription(self, subscription_id: str) -> None:
        self.deleted_subs.append(subscription_id)


class FakeEventSub:
    def __init__(self) -> None:
        self.session_id = None
        self.on_session_ready = None

    @property
    def is_connected(self) -> bool:
        return self.session_id is not None

    async def ensure_connected(self):
        if not self.is_connected:
            self.session_id = "ws-1"
            if self.on_session_ready:
                await self.on_session_ready(self.session_id)
        return self.session_id

    async def disconnect(self) -> None:
        self.session_id = None


class TestUIAuth(unittest.TestCase):
    def test_password_and_cookie_signing(self) -> None:
        auth = UIAuth(password="super-secret-123")
        self.assertTrue(auth.enabled)
        self.assertTrue(auth.verify_password("super-secret-123"))
        self.assertFalse(auth.verify_password("wrong"))

        token = auth.create_token(now=1000.0)
        self.assertTrue(auth.verify_token(token, now=1010.0))
        # Tampered token rejected
        self.assertFalse(auth.verify_token(token + "x", now=1010.0))
        # Expired token rejected
        self.assertFalse(auth.verify_token(token, now=1000.0 + 40 * 24 * 3600))

    def test_empty_password_disables_auth(self) -> None:
        auth = UIAuth(password="")
        self.assertFalse(auth.enabled)
        self.assertTrue(auth.verify_token(None))


class TestWebUIController(unittest.IsolatedAsyncioTestCase):
    async def test_empty_startup_save_hot_reload_and_simulator(self) -> None:
        users = {
            "streamer_one": TwitchUser("100", "streamer_one", "StreamerOne"),
            "streamer_two": TwitchUser("200", "streamer_two", "StreamerTwo"),
        }
        helix = FakeHelix(users)
        helix.live_streams = {
            "100": StreamInfo("s1", "100", "streamer_one", "StreamerOne", "Live", "Chatting", "2026-12-29T00:00:00Z")
        }
        eventsub = FakeEventSub()
        bot_user = TwitchUser("999", "myaccount", "MyAccount")

        orch = BotOrchestrator(
            config=default_empty_config(),
            helix=helix,
            eventsub=eventsub,
            bot_user=bot_user,
        )
        eventsub.on_session_ready = orch.on_session_ready
        await orch.initialize()
        self.assertEqual(orch.watched_users, {})

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            controller = WebUIController(
                orchestrator=orch,
                config_path=cfg_path,
                auth=UIAuth(password="pw"),
            )

            # Save new multi-channel config via controller -> persists to disk & hot-reloads live!
            res = await controller.update_config_payload(
                {
                    "config": {
                        "bot": {
                            "poll_interval_seconds": 15,
                            "dry_run": True,
                        },
                        "channels": [
                            {
                                "name": "streamer_one",
                                "enabled": True,
                                "rules": [
                                    {
                                        "name": "streamer-mention",
                                        "trigger_type": "mention",
                                        "from_users": ["streamer_one"],
                                        "reply_as_thread": True,
                                        "replies": ["Yo @{chatter}!"],
                                    }
                                ],
                            },
                            {
                                "name": "nonexistent_user",
                                "enabled": True,
                                "rules": [
                                    {
                                        "name": "phrase-test",
                                        "trigger_type": "phrase",
                                        "phrases": ["hello"],
                                        "replies": ["hi!"],
                                    }
                                ],
                            },
                        ],
                        "global_rules": [],
                    }
                }
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["missing_channels"], ["nonexistent_user"])
            self.assertTrue(cfg_path.is_file())
            # streamer_one was live, so hot-reload immediately connected and subscribed!
            self.assertEqual(set(orch.subscriptions.keys()), {"100"})

            # Reloading persisted file reproduces saved config cleanly
            reloaded = load_config(cfg_path, allow_empty_channels=True)
            self.assertEqual(serialize_config(reloaded)["bot"]["poll_interval_seconds"], 15.0)
            self.assertEqual(len(reloaded.channels), 2)

            # Simulator tests rules without affecting live state or cooldowns
            sim_hit = controller.test_rule_payload(
                {
                    "channel": "streamer_one",
                    "chatter": "streamer_one",
                    "text": "hey @myaccount how's it going?",
                }
            )
            self.assertTrue(sim_hit["matched"])
            self.assertEqual(sim_hit["rule_name"], "streamer-mention")
            self.assertEqual(sim_hit["reply"], "Yo @streamer_one!")
            self.assertTrue(sim_hit["reply_as_thread"])

            sim_miss = controller.test_rule_payload(
                {
                    "channel": "streamer_one",
                    "chatter": "random_person",
                    "text": "hey @myaccount",
                }
            )
            self.assertFalse(sim_miss["matched"])

            # Removing all channels disconnects cleanly
            await controller.update_config_payload(
                {"config": {"bot": {"poll_interval_seconds": 15}, "channels": [], "global_rules": []}}
            )
            self.assertEqual(orch.subscriptions, {})
            self.assertFalse(eventsub.is_connected)
            self.assertEqual(len(helix.deleted_subs), 1)

    def test_static_index_html_exists(self) -> None:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn("Twitch Chat Responder", html)
        self.assertIn("/api/config", html)


if __name__ == "__main__":
    unittest.main()
