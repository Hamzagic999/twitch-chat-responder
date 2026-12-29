"""Tests for configuration parsing, validation, and CLI --check-config."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from twitch_responder.__main__ import main as cli_main
from twitch_responder.config import ConfigError, load_config, parse_config_dict


def _valid_raw_config() -> dict:
    return {
        "bot": {
            "username": "@MyTwitchBot",
            "poll_interval_seconds": 20,
            "reply_delay_min_seconds": 0.5,
            "reply_delay_max_seconds": 1.5,
            "default_cooldown_seconds": 30,
            "global_rate_limit_seconds": 1.0,
            "dry_run": False,
            "health_port": 8080,
        },
        "channels": [
            {
                "name": "#StreamerOne",
                "enabled": True,
                "rules": [
                    {
                        "name": "streamer-mention",
                        "trigger_type": "mention",
                        "from_users": ["@StreamerOne", "ModUser"],
                        "reply_as_thread": True,
                        "replies": ["Hey @{chatter}!"],
                    }
                ],
            }
        ],
        "global_rules": [
            {
                "name": "global-phrase",
                "trigger_type": "phrase",
                "from_users": ["*"],
                "phrases": ["roll call"],
                "match_mode": "contains",
                "replies": ["Present!"],
            }
        ],
    }


class TestConfig(unittest.TestCase):
    def test_valid_config_normalizes_logins(self) -> None:
        cfg = parse_config_dict(_valid_raw_config())
        self.assertEqual(cfg.bot.username, "mytwitchbot")
        self.assertEqual(cfg.channels[0].name, "streamerone")
        self.assertEqual(cfg.channels[0].rules[0].from_users, ("streamerone", "moduser"))
        self.assertEqual(len(cfg.rules_for_channel("STREAMERONE")), 2)

    def test_load_json_file_and_cli_check_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(_valid_raw_config()), encoding="utf-8")

            cfg = load_config(cfg_path)
            self.assertEqual(len(cfg.enabled_channels()), 1)

            rc = cli_main(["--config", str(cfg_path), "--check-config"])
            self.assertEqual(rc, 0)

    def test_load_from_config_json_env_var(self) -> None:
        raw_json = json.dumps(_valid_raw_config())
        with mock.patch.dict(os.environ, {"CONFIG_JSON": raw_json}, clear=False):
            cfg = load_config()
            self.assertEqual(cfg.channels[0].name, "streamerone")

    def test_invalid_trigger_type_raises(self) -> None:
        raw = _valid_raw_config()
        raw["channels"][0]["rules"][0]["trigger_type"] = "bogus"
        with self.assertRaises(ConfigError):
            parse_config_dict(raw)

    def test_phrase_rule_requires_phrases(self) -> None:
        raw = _valid_raw_config()
        raw["channels"][0]["rules"][0]["trigger_type"] = "phrase"
        raw["channels"][0]["rules"][0]["phrases"] = []
        with self.assertRaises(ConfigError):
            parse_config_dict(raw)

    def test_invalid_regex_raises(self) -> None:
        raw = _valid_raw_config()
        raw["global_rules"][0]["match_mode"] = "regex"
        raw["global_rules"][0]["phrases"] = ["[unclosed"]
        with self.assertRaises(ConfigError):
            parse_config_dict(raw)

    def test_delay_max_less_than_min_raises(self) -> None:
        raw = _valid_raw_config()
        raw["bot"]["reply_delay_min_seconds"] = 5
        raw["bot"]["reply_delay_max_seconds"] = 2
        with self.assertRaises(ConfigError):
            parse_config_dict(raw)

    def test_duplicate_channel_raises(self) -> None:
        raw = _valid_raw_config()
        raw["channels"].append(raw["channels"][0])
        with self.assertRaises(ConfigError):
            parse_config_dict(raw)

    def test_enabled_channel_without_rules_or_global_rules_raises(self) -> None:
        raw = _valid_raw_config()
        raw["global_rules"] = []
        raw["channels"][0]["rules"] = []
        with self.assertRaises(ConfigError):
            parse_config_dict(raw)


if __name__ == "__main__":
    unittest.main()
