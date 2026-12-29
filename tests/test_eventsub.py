"""Tests for EventSub channel.chat.message payload parsing."""

from __future__ import annotations

import unittest

from twitch_responder.eventsub import parse_chat_notification


class TestEventSubParsing(unittest.TestCase):
    def test_parses_chat_message_with_mention_fragments(self) -> None:
        payload = {
            "subscription": {
                "id": "sub-1",
                "type": "channel.chat.message",
                "cost": 0,
            },
            "event": {
                "broadcaster_user_id": "100",
                "broadcaster_user_login": "StreamerOne",
                "chatter_user_id": "200",
                "chatter_user_login": "ModUser",
                "chatter_user_name": "ModUser",
                "message_id": "msg-abc",
                "message": {
                    "text": "Hey @MyAccount check this out",
                    "fragments": [
                        {"type": "text", "text": "Hey ", "mention": None},
                        {
                            "type": "mention",
                            "text": "@MyAccount",
                            "mention": {
                                "user_id": "999",
                                "user_login": "MyAccount",
                                "user_name": "MyAccount",
                            },
                        },
                        {"type": "text", "text": " check this out", "mention": None},
                    ],
                },
            },
        }

        msg = parse_chat_notification(payload)
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertEqual(msg.message_id, "msg-abc")
        self.assertEqual(msg.broadcaster_user_login, "streamerone")
        self.assertEqual(msg.chatter_user_login, "moduser")
        self.assertEqual(len(msg.mentions), 1)
        self.assertEqual(msg.mentions[0].user_id, "999")
        self.assertEqual(msg.mentions[0].user_login, "myaccount")

    def test_ignores_non_chat_notifications(self) -> None:
        payload = {"subscription": {"type": "stream.online"}, "event": {}}
        self.assertIsNone(parse_chat_notification(payload))


if __name__ == "__main__":
    unittest.main()
