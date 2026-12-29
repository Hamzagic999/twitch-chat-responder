"""Tests for automatic private GitHub Gist config persistence."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from twitch_responder.config import default_empty_config, parse_config_dict
from twitch_responder.gist_store import GIST_FILENAME, GistConfigStore, GistStoreError
from twitch_responder.models import StreamInfo, TwitchUser
from twitch_responder.orchestrator import BotOrchestrator
from twitch_responder.web_ui import UIAuth, WebUIController


class FakeGitHubGistAPI:
    def __init__(self) -> None:
        self.gists: dict[str, dict] = {}
        self.counter = 0

    async def __call__(self, method: str, url: str, *, headers=None, json_body=None):
        if method == "GET" and "/gists?per_page=" in url:
            return 200, list(self.gists.values())
        if method == "POST" and url.endswith("/gists"):
            self.counter += 1
            gid = f"gist-{self.counter}"
            record = {
                "id": gid,
                "public": json_body["public"],
                "description": json_body["description"],
                "files": {
                    fname: {"filename": fname, "content": fdata["content"]}
                    for fname, fdata in json_body["files"].items()
                },
            }
            self.gists[gid] = record
            return 201, record
        if method == "PATCH" and "/gists/" in url:
            gid = url.rsplit("/", 1)[-1]
            if gid not in self.gists:
                return 404, {"message": "Not Found"}
            for fname, fdata in json_body["files"].items():
                self.gists[gid]["files"][fname] = {"filename": fname, "content": fdata["content"]}
            return 200, self.gists[gid]
        if method == "GET" and "/gists/" in url:
            gid = url.rsplit("/", 1)[-1]
            if gid not in self.gists:
                return 404, {"message": "Not Found"}
            return 200, self.gists[gid]
        return 500, {"message": "unexpected"}


class FakeHelix:
    async def get_users(self, logins):
        return {login: TwitchUser(f"id-{login}", login, login) for login in logins}

    async def get_live_streams(self, user_ids):
        return {}

    async def subscribe_chat_messages(self, broadcaster_user_id, user_id, session_id):
        return "sub-1"

    async def delete_subscription(self, subscription_id):
        return None


class FakeEventSub:
    is_connected = False
    session_id = None

    async def ensure_connected(self):
        return "ws-1"

    async def disconnect(self):
        return None


class TestGistConfigStore(unittest.IsolatedAsyncioTestCase):
    async def test_create_update_and_reload_after_container_restart(self) -> None:
        api = FakeGitHubGistAPI()
        store1 = GistConfigStore(token="ghp_test", requester=api)

        # First boot: no Gist exists yet -> returns None
        self.assertIsNone(await store1.load())

        cfg = parse_config_dict(
            {
                "bot": {
                    "poll_interval_seconds": 25,
                    "telegram": {"enabled": True, "bot_token": "123:ABC", "chat_id": "999"},
                },
                "channels": [
                    {
                        "name": "streamer_one",
                        "rules": [
                            {
                                "name": "ping",
                                "trigger_type": "mention",
                                "from_users": ["streamer_one"],
                                "replies": ["Here!"],
                            }
                        ],
                    }
                ],
            }
        )

        # First save creates a PRIVATE (public=False) Gist
        gid = await store1.save(cfg)
        self.assertEqual(gid, "gist-1")
        self.assertFalse(api.gists[gid]["public"])
        self.assertIn(GIST_FILENAME, api.gists[gid]["files"])

        # Subsequent save updates the SAME Gist (doesn't create duplicates)
        gid2 = await store1.save(cfg)
        self.assertEqual(gid2, "gist-1")
        self.assertEqual(len(api.gists), 1)

        # Simulate brand-new container restart (fresh GistConfigStore with no cached gist_id)
        store2 = GistConfigStore(token="ghp_test", requester=api)
        loaded = await store2.load()
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(store2.gist_id, "gist-1")
        self.assertEqual(loaded.bot.poll_interval_seconds, 25.0)
        self.assertEqual(loaded.bot.telegram.chat_id, "999")
        self.assertEqual(loaded.channels[0].name, "streamer_one")

    async def test_web_ui_save_syncs_to_gist_and_reports_status(self) -> None:
        api = FakeGitHubGistAPI()
        store = GistConfigStore(token="ghp_test", requester=api)
        orch = BotOrchestrator(
            config=default_empty_config(),
            helix=FakeHelix(),
            eventsub=FakeEventSub(),
            bot_user=TwitchUser("999", "myaccount", "MyAccount"),
        )
        await orch.initialize()

        with tempfile.TemporaryDirectory() as tmp:
            controller = WebUIController(orch, Path(tmp) / "config.json", UIAuth(""), gist_store=store)
            self.assertTrue(controller.get_status()["cloud_sync"]["enabled"])

            res = await controller.update_config_payload(
                {
                    "config": {
                        "bot": {"poll_interval_seconds": 30},
                        "channels": [
                            {
                                "name": "streamer_one",
                                "rules": [
                                    {
                                        "name": "r1",
                                        "trigger_type": "phrase",
                                        "phrases": ["hi"],
                                        "replies": ["hello!"],
                                    }
                                ],
                            }
                        ],
                        "global_rules": [],
                    }
                }
            )
            self.assertTrue(res["cloud_synced"])
            self.assertEqual(res["cloud_error"], "")
            self.assertEqual(len(api.gists), 1)
            stored_json = json.loads(api.gists["gist-1"]["files"][GIST_FILENAME]["content"])
            self.assertEqual(stored_json["channels"][0]["name"], "streamer_one")

    async def test_invalid_token_raises_gist_store_error(self) -> None:
        async def bad_auth(method, url, *, headers=None, json_body=None):
            return 401, {"message": "Bad credentials"}

        store = GistConfigStore(token="ghp_bad", requester=bad_auth)
        with self.assertRaises(GistStoreError):
            await store.load()


if __name__ == "__main__":
    unittest.main()
