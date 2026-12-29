"""Tests for TokenManager OAuth refresh, locking, persistence, and validation."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from twitch_responder.auth import AuthError, TokenManager


class TestTokenManager(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_refresh_runs_once_and_persists_rotated_token(self) -> None:
        calls = 0

        async def fake_requester(method, url, *, headers=None, data=None):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return 200, {
                "access_token": "new_access_1",
                "refresh_token": "rotated_refresh_2",
                "expires_in": 3600,
            }

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "tokens.json"
            tm = TokenManager(
                client_id="cid",
                client_secret="csec",
                refresh_token="initial_refresh",
                access_token="expired_access",
                token_store_path=store,
                requester=fake_requester,
                clock=lambda: 1000.0,
            )

            results = await asyncio.gather(
                tm.refresh(failed_token="expired_access"),
                tm.refresh(failed_token="expired_access"),
                tm.refresh(failed_token="expired_access"),
            )
            self.assertEqual(results, ["new_access_1", "new_access_1", "new_access_1"])
            self.assertEqual(calls, 1)
            self.assertEqual(tm.refresh_token, "rotated_refresh_2")
            self.assertTrue(store.is_file())

            # Reloading a fresh TokenManager picks up persisted rotated refresh token.
            tm2 = TokenManager(
                client_id="cid",
                client_secret="csec",
                refresh_token="old_env_refresh",
                token_store_path=store,
                requester=fake_requester,
                clock=lambda: 1005.0,
            )
            self.assertEqual(tm2.refresh_token, "rotated_refresh_2")
            self.assertEqual(tm2.access_token, "new_access_1")

    async def test_validate_auto_refreshes_on_401_and_checks_scopes(self) -> None:
        step = 0

        async def fake_requester(method, url, *, headers=None, data=None):
            nonlocal step
            step += 1
            if url.endswith("/validate") and headers["Authorization"] == "OAuth stale":
                return 401, {"message": "invalid access token"}
            if url.endswith("/token"):
                return 200, {
                    "access_token": "fresh_tok",
                    "refresh_token": "r2",
                    "expires_in": 7200,
                }
            return 200, {
                "client_id": "cid",
                "login": "MyBot",
                "user_id": "777",
                "scopes": ["user:read:chat", "user:write:chat"],
                "expires_in": 7200,
            }

        tm = TokenManager(
            client_id="cid",
            client_secret="csec",
            refresh_token="r1",
            access_token="stale",
            requester=fake_requester,
            clock=lambda: 100.0,
        )
        validation = await tm.validate()
        self.assertEqual(validation.login, "mybot")
        self.assertEqual(validation.user_id, "777")
        self.assertEqual(tm.access_token, "fresh_tok")

    async def test_validate_rejects_missing_scopes(self) -> None:
        async def fake_requester(method, url, *, headers=None, data=None):
            return 200, {
                "client_id": "cid",
                "login": "mybot",
                "user_id": "777",
                "scopes": ["user:read:chat"],  # missing user:write:chat
                "expires_in": 3600,
            }

        tm = TokenManager(
            client_id="cid",
            client_secret="csec",
            refresh_token="r1",
            access_token="tok",
            requester=fake_requester,
        )
        with self.assertRaises(AuthError):
            await tm.validate()


if __name__ == "__main__":
    unittest.main()
