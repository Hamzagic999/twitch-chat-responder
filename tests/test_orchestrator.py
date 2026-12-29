"""Tests for BotOrchestrator: overlapping live streams, WS lifecycle, and concurrent replies."""

from __future__ import annotations

import asyncio
import unittest
from typing import Optional

from twitch_responder.config import parse_config_dict
from twitch_responder.models import ChatMessage, StreamInfo, TwitchUser
from twitch_responder.orchestrator import BotOrchestrator


class FakeHelix:
    def __init__(self, users: dict[str, TwitchUser]) -> None:
        self._users = users
        self.live_streams: dict[str, StreamInfo] = {}
        self.sub_counter = 0
        self.created_subs: list[tuple[str, str, str]] = []
        self.deleted_subs: list[str] = []
        self.sent_messages: list[dict] = []

    async def get_users(self, logins: list[str]) -> dict[str, TwitchUser]:
        return {login: self._users[login] for login in logins if login in self._users}

    async def get_live_streams(self, user_ids: list[str]) -> dict[str, StreamInfo]:
        return {uid: info for uid, info in self.live_streams.items() if uid in user_ids}

    async def subscribe_chat_messages(
        self, broadcaster_user_id: str, user_id: str, session_id: str
    ) -> str:
        self.sub_counter += 1
        sub_id = f"sub-{self.sub_counter}"
        self.created_subs.append((broadcaster_user_id, user_id, session_id))
        return sub_id

    async def delete_subscription(self, subscription_id: str) -> None:
        self.deleted_subs.append(subscription_id)

    async def send_chat_message(
        self,
        broadcaster_id: str,
        sender_id: str,
        message: str,
        reply_parent_message_id: Optional[str] = None,
    ) -> dict:
        self.sent_messages.append(
            {
                "broadcaster_id": broadcaster_id,
                "sender_id": sender_id,
                "message": message,
                "reply_parent_message_id": reply_parent_message_id,
            }
        )
        return {"message_id": "sent-1", "is_sent": True}


class FakeEventSub:
    def __init__(self) -> None:
        self.session_id: Optional[str] = None
        self.connect_count = 0
        self.disconnect_count = 0
        self.on_session_ready = None

    @property
    def is_connected(self) -> bool:
        return self.session_id is not None

    async def ensure_connected(self) -> Optional[str]:
        if not self.is_connected:
            self.connect_count += 1
            self.session_id = f"ws-session-{self.connect_count}"
            if self.on_session_ready is not None:
                await self.on_session_ready(self.session_id)
        return self.session_id

    async def disconnect(self) -> None:
        if self.is_connected:
            self.disconnect_count += 1
        self.session_id = None


def _stream(uid: str, login: str) -> StreamInfo:
    return StreamInfo(
        stream_id=f"st-{uid}",
        user_id=uid,
        user_login=login,
        user_name=login,
        title="Live Stream",
        game_name="Just Chatting",
        started_at="2026-12-29T00:00:00Z",
    )


class TestBotOrchestrator(unittest.IsolatedAsyncioTestCase):
    def _make_config(self, *, dry_run: bool = False):
        return parse_config_dict(
            {
                "bot": {
                    "poll_interval_seconds": 10,
                    "reply_delay_min_seconds": 0,
                    "reply_delay_max_seconds": 0,
                    "default_cooldown_seconds": 0,
                    "global_rate_limit_seconds": 0,
                    "dry_run": dry_run,
                },
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "ping-one",
                                "trigger_type": "mention",
                                "from_users": ["streamer_one"],
                                "reply_as_thread": True,
                                "replies": ["Hi from one, @{chatter}!"],
                            }
                        ],
                    },
                    {
                        "name": "streamer_two",
                        "rules": [
                            {
                                "name": "phrase-two",
                                "trigger_type": "phrase",
                                "from_users": ["streamer_two"],
                                "phrases": ["roll call"],
                                "replies": ["Here in two!"],
                            }
                        ],
                    },
                ],
            }
        )

    async def test_overlapping_live_streams_lifecycle_and_unison_replies(self) -> None:
        users = {
            "streamer_one": TwitchUser("100", "streamer_one", "StreamerOne"),
            "streamer_two": TwitchUser("200", "streamer_two", "StreamerTwo"),
        }
        helix = FakeHelix(users)
        eventsub = FakeEventSub()
        bot_user = TwitchUser("999", "myaccount", "MyAccount")

        orch = BotOrchestrator(
            config=self._make_config(),
            helix=helix,
            eventsub=eventsub,
            bot_user=bot_user,
        )
        eventsub.on_session_ready = orch.on_session_ready
        await orch.initialize()

        # 1. Initially 0 live streams -> WebSocket stays disconnected.
        await orch.poll_once()
        self.assertFalse(eventsub.is_connected)
        self.assertEqual(orch.subscriptions, {})

        # 2. streamer_one goes live -> connects WebSocket and subscribes.
        helix.live_streams = {"100": _stream("100", "streamer_one")}
        await orch.poll_once()
        self.assertTrue(eventsub.is_connected)
        self.assertEqual(set(orch.subscriptions.keys()), {"100"})

        # 3. streamer_two ALSO goes live (overlapping!) -> both subscribed on same WS session.
        helix.live_streams = {
            "100": _stream("100", "streamer_one"),
            "200": _stream("200", "streamer_two"),
        }
        await orch.poll_once()
        self.assertEqual(eventsub.connect_count, 1)
        self.assertEqual(set(orch.subscriptions.keys()), {"100", "200"})

        # 4. Concurrent messages arrive from BOTH overlapping streams in unison.
        msg_one = ChatMessage(
            message_id="m1",
            broadcaster_user_id="100",
            broadcaster_user_login="streamer_one",
            chatter_user_id="100",
            chatter_user_login="streamer_one",
            chatter_user_name="StreamerOne",
            text="hey @myaccount welcome!",
        )
        msg_two = ChatMessage(
            message_id="m2",
            broadcaster_user_id="200",
            broadcaster_user_login="streamer_two",
            chatter_user_id="200",
            chatter_user_login="streamer_two",
            chatter_user_name="StreamerTwo",
            text="time for roll call chat",
        )
        await asyncio.gather(
            orch.handle_chat_message(msg_one),
            orch.handle_chat_message(msg_two),
        )
        self.assertEqual(len(helix.sent_messages), 2)
        sent_by_channel = {m["broadcaster_id"]: m for m in helix.sent_messages}
        self.assertEqual(sent_by_channel["100"]["message"], "Hi from one, @StreamerOne!")
        self.assertEqual(sent_by_channel["100"]["reply_parent_message_id"], "m1")
        self.assertEqual(sent_by_channel["200"]["message"], "Here in two!")
        self.assertIsNone(sent_by_channel["200"]["reply_parent_message_id"])

        # 5. streamer_one goes offline while streamer_two stays live.
        sub_one_id = orch.subscriptions["100"]
        helix.live_streams = {"200": _stream("200", "streamer_two")}
        await orch.poll_once()
        self.assertTrue(eventsub.is_connected)
        self.assertEqual(set(orch.subscriptions.keys()), {"200"})
        self.assertIn(sub_one_id, helix.deleted_subs)

        # Late message for offline streamer_one is ignored.
        await orch.handle_chat_message(
            ChatMessage(
                message_id="m3",
                broadcaster_user_id="100",
                broadcaster_user_login="streamer_one",
                chatter_user_id="100",
                chatter_user_login="streamer_one",
                chatter_user_name="StreamerOne",
                text="@myaccount late ping",
            )
        )
        self.assertEqual(len(helix.sent_messages), 2)

        # 6. All streams go offline -> WebSocket disconnects cleanly.
        helix.live_streams = {}
        await orch.poll_once()
        self.assertFalse(eventsub.is_connected)
        self.assertEqual(eventsub.disconnect_count, 1)
        self.assertEqual(orch.subscriptions, {})

        status = orch.get_status()
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["replies_sent"], 2)
        self.assertEqual(status["live_channels"], [])

    async def test_reconnect_resubscribes_all_live_channels(self) -> None:
        users = {
            "streamer_one": TwitchUser("100", "streamer_one", "StreamerOne"),
            "streamer_two": TwitchUser("200", "streamer_two", "StreamerTwo"),
        }
        helix = FakeHelix(users)
        helix.live_streams = {
            "100": _stream("100", "streamer_one"),
            "200": _stream("200", "streamer_two"),
        }
        eventsub = FakeEventSub()
        orch = BotOrchestrator(
            config=self._make_config(),
            helix=helix,
            eventsub=eventsub,
            bot_user=TwitchUser("999", "myaccount", "MyAccount"),
        )
        eventsub.on_session_ready = orch.on_session_ready
        await orch.initialize()
        await orch.poll_once()
        self.assertEqual(len(helix.created_subs), 2)

        # Simulate unexpected WebSocket reconnect with a brand-new session ID.
        await orch.on_session_ready("ws-session-new")
        self.assertEqual(len(helix.created_subs), 4)
        self.assertEqual(set(orch.subscriptions.keys()), {"100", "200"})

    async def test_dry_run_never_calls_send_chat_message(self) -> None:
        users = {"streamer_one": TwitchUser("100", "streamer_one", "StreamerOne")}
        helix = FakeHelix(users)
        helix.live_streams = {"100": _stream("100", "streamer_one")}
        eventsub = FakeEventSub()
        orch = BotOrchestrator(
            config=self._make_config(dry_run=True),
            helix=helix,
            eventsub=eventsub,
            bot_user=TwitchUser("999", "myaccount", "MyAccount"),
        )
        eventsub.on_session_ready = orch.on_session_ready
        await orch.initialize()
        await orch.poll_once()

        await orch.handle_chat_message(
            ChatMessage(
                message_id="dry1",
                broadcaster_user_id="100",
                broadcaster_user_login="streamer_one",
                chatter_user_id="100",
                chatter_user_login="streamer_one",
                chatter_user_name="StreamerOne",
                text="@myaccount test dry run",
            )
        )
        self.assertEqual(len(helix.sent_messages), 0)
        self.assertEqual(orch.get_status()["replies_sent"], 1)


if __name__ == "__main__":
    unittest.main()
