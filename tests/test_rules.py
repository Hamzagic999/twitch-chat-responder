"""Tests for RuleEngine: mentions, phrases, user filtering, cooldowns, dedupe, and templating."""

from __future__ import annotations

import random
import unittest

from twitch_responder.config import parse_config_dict
from twitch_responder.models import ChatMention, ChatMessage
from twitch_responder.rules import RuleEngine


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_message(
    *,
    msg_id: str = "m1",
    channel_id: str = "100",
    channel_login: str = "streamer_one",
    chatter_id: str = "200",
    chatter_login: str = "streamer_one",
    chatter_name: str = "StreamerOne",
    text: str = "hello",
    mentions: tuple[ChatMention, ...] = (),
) -> ChatMessage:
    return ChatMessage(
        message_id=msg_id,
        broadcaster_user_id=channel_id,
        broadcaster_user_login=channel_login,
        chatter_user_id=chatter_id,
        chatter_user_login=chatter_login,
        chatter_user_name=chatter_name,
        text=text,
        mentions=mentions,
    )


class TestRuleEngine(unittest.TestCase):
    def _build_engine(self, raw_cfg: dict, clock: FakeClock | None = None) -> RuleEngine:
        cfg = parse_config_dict(raw_cfg)
        return RuleEngine(
            config=cfg,
            bot_login="myaccount",
            bot_user_id="999",
            clock=clock or FakeClock(),
            rng=random.Random(42),
        )

    def test_mention_from_specific_account_only(self) -> None:
        engine = self._build_engine(
            {
                "bot": {"default_cooldown_seconds": 0},
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "vip-mention",
                                "trigger_type": "mention",
                                "from_users": ["streamer_one", "trusted_mod"],
                                "reply_as_thread": True,
                                "replies": ["Hey @{chatter} from #{channel}!"],
                            }
                        ],
                    }
                ],
            }
        )

        # Random chatter mentions bot -> ignored because not in from_users.
        ignored = engine.evaluate(
            _make_message(
                msg_id="m1",
                chatter_id="300",
                chatter_login="random_viewer",
                text="hey @myaccount",
            )
        )
        self.assertIsNone(ignored)

        # Trusted mod mentions bot via structured Twitch fragment -> matches.
        matched = engine.evaluate(
            _make_message(
                msg_id="m2",
                chatter_id="301",
                chatter_login="trusted_mod",
                chatter_name="TrustedMod",
                text="yo @MyAccount are you here?",
                mentions=(ChatMention(user_id="999", user_login="myaccount", user_name="MyAccount"),),
            )
        )
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(matched.text, "Hey @TrustedMod from #streamer_one!")
        self.assertEqual(matched.reply_parent_message_id, "m2")

    def test_mention_word_boundary_prevents_partial_username_match(self) -> None:
        engine = self._build_engine(
            {
                "bot": {"default_cooldown_seconds": 0},
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "any-mention",
                                "trigger_type": "mention",
                                "from_users": ["*"],
                                "replies": ["Hi!"],
                            }
                        ],
                    }
                ],
            }
        )

        # Should NOT match @myaccount123
        self.assertIsNone(
            engine.evaluate(_make_message(msg_id="m1", text="hey @myaccount123 nice play"))
        )
        # SHOULD match @myaccount,
        self.assertIsNotNone(
            engine.evaluate(_make_message(msg_id="m2", text="hey @myaccount, nice play"))
        )

    def test_phrase_match_modes_and_case_sensitivity(self) -> None:
        engine = self._build_engine(
            {
                "bot": {"default_cooldown_seconds": 0},
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "word-cmd",
                                "trigger_type": "phrase",
                                "from_users": ["*"],
                                "phrases": ["!checkin"],
                                "match_mode": "word",
                                "replies": ["Checked in!"],
                            },
                            {
                                "name": "exact-case",
                                "trigger_type": "phrase",
                                "from_users": ["streamer_one"],
                                "phrases": ["ROLL CALL"],
                                "match_mode": "exact",
                                "case_sensitive": True,
                                "replies": ["Present!"],
                            },
                            {
                                "name": "regex-rule",
                                "trigger_type": "phrase",
                                "from_users": ["*"],
                                "phrases": [r"round\s+\d+"],
                                "match_mode": "regex",
                                "replies": ["Ready for next round!"],
                            },
                        ],
                    }
                ],
            }
        )

        # Word mode: !checkin2 should NOT match, "!checkin now" SHOULD match.
        self.assertIsNone(engine.evaluate(_make_message(msg_id="m1", text="use !checkin2")))
        m2 = engine.evaluate(_make_message(msg_id="m2", text="please !checkin now"))
        self.assertIsNotNone(m2)
        assert m2 is not None
        self.assertEqual(m2.rule_name, "word-cmd")

        # Exact case-sensitive: lowercase fails, exact uppercase succeeds.
        self.assertIsNone(engine.evaluate(_make_message(msg_id="m3", text="roll call")))
        m4 = engine.evaluate(_make_message(msg_id="m4", text="  ROLL CALL  "))
        self.assertIsNotNone(m4)
        assert m4 is not None
        self.assertEqual(m4.rule_name, "exact-case")

        # Regex mode
        m5 = engine.evaluate(_make_message(msg_id="m5", text="Starting Round 4 soon"))
        self.assertIsNotNone(m5)
        assert m5 is not None
        self.assertEqual(m5.rule_name, "regex-rule")

    def test_mention_or_phrase_and_mention_and_phrase(self) -> None:
        engine = self._build_engine(
            {
                "bot": {"default_cooldown_seconds": 0},
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "both-required",
                                "trigger_type": "mention_and_phrase",
                                "from_users": ["streamer_one"],
                                "phrases": ["ready"],
                                "replies": ["Always ready!"],
                            },
                            {
                                "name": "either-works",
                                "trigger_type": "mention_or_phrase",
                                "from_users": ["mod_user"],
                                "phrases": ["raffle"],
                                "replies": ["Entering!"],
                            },
                        ],
                    }
                ],
            }
        )

        # mention_and_phrase requires BOTH
        self.assertIsNone(engine.evaluate(_make_message(msg_id="m1", text="are you ready?")))
        self.assertIsNone(engine.evaluate(_make_message(msg_id="m2", text="hey @myaccount")))
        m3 = engine.evaluate(_make_message(msg_id="m3", text="@myaccount are you ready?"))
        self.assertIsNotNone(m3)
        assert m3 is not None
        self.assertEqual(m3.rule_name, "both-required")

        # mention_or_phrase matches on EITHER
        m4 = engine.evaluate(
            _make_message(msg_id="m4", chatter_login="mod_user", text="raffle starting!")
        )
        self.assertIsNotNone(m4)
        assert m4 is not None
        self.assertEqual(m4.rule_name, "either-works")

    def test_self_message_and_duplicate_message_id_ignored(self) -> None:
        engine = self._build_engine(
            {
                "bot": {"default_cooldown_seconds": 0},
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "any-phrase",
                                "trigger_type": "phrase",
                                "phrases": ["hello"],
                                "replies": ["hi back"],
                            }
                        ],
                    }
                ],
            }
        )

        # Self message ignored
        self.assertIsNone(
            engine.evaluate(
                _make_message(
                    msg_id="self1",
                    chatter_id="999",
                    chatter_login="myaccount",
                    text="hello",
                )
            )
        )

        # First delivery succeeds, duplicate message_id ignored
        self.assertIsNotNone(engine.evaluate(_make_message(msg_id="dup1", text="hello")))
        self.assertIsNone(engine.evaluate(_make_message(msg_id="dup1", text="hello")))

    def test_cooldown_is_per_channel_and_anti_repeat_replies(self) -> None:
        clock = FakeClock(100.0)
        engine = self._build_engine(
            {
                "bot": {"default_cooldown_seconds": 60},
                "channels": [
                    {"name": "streamer_one", "rules": []},
                    {"name": "streamer_two", "rules": []},
                ],
                "global_rules": [
                    {
                        "name": "roll-call",
                        "trigger_type": "phrase",
                        "phrases": ["hi"],
                        "cooldown_seconds": 30,
                        "replies": ["Reply A", "Reply B"],
                    }
                ],
            },
            clock=clock,
        )

        # Fires in streamer_one
        r1 = engine.evaluate(_make_message(msg_id="1", channel_login="streamer_one", text="hi"))
        self.assertIsNotNone(r1)

        # Blocked in streamer_one during cooldown
        self.assertIsNone(
            engine.evaluate(_make_message(msg_id="2", channel_login="streamer_one", text="hi"))
        )

        # Still fires immediately in overlapping channel streamer_two!
        r2 = engine.evaluate(
            _make_message(msg_id="3", channel_id="101", channel_login="streamer_two", text="hi")
        )
        self.assertIsNotNone(r2)

        # After cooldown elapses in streamer_one, picks the OTHER reply (no immediate repeat)
        clock.advance(31.0)
        r3 = engine.evaluate(_make_message(msg_id="4", channel_login="streamer_one", text="hi"))
        self.assertIsNotNone(r3)
        assert r1 is not None and r3 is not None
        self.assertNotEqual(r1.text, r3.text)


if __name__ == "__main__":
    unittest.main()
