"""Lightweight Web UI, REST API, and /health server built on aiohttp."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional

from .config import ConfigError, _parse_ntfy, _parse_telegram, parse_config_dict, save_config, serialize_config
from .gist_store import GistConfigStore, GistStoreError
from .models import AppConfig, ChatMessage
from .ntfy import NtfyError
from .rules import RuleEngine
from .telegram import TelegramError

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "twitch_responder_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 days
STATIC_DIR = Path(__file__).resolve().parent / "static"


class UIAuth:
    """Stateless HMAC-SHA256 cookie authentication guarded by UI_PASSWORD."""

    def __init__(self, password: str, secret_key: Optional[str] = None) -> None:
        self._password = password.strip()
        if secret_key:
            self._key = secret_key.encode("utf-8")
        elif self._password:
            # Derive a stable signing key from the password + optional secret so cookies
            # survive container restarts when UI_PASSWORD stays the same.
            salt = os.getenv("UI_SESSION_SECRET", "twitch-chat-responder-v1").encode("utf-8")
            self._key = hashlib.sha256(salt + b":" + self._password.encode("utf-8")).digest()
        else:
            self._key = secrets.token_bytes(32)

    @property
    def enabled(self) -> bool:
        return bool(self._password)

    def verify_password(self, candidate: str) -> bool:
        if not self._password:
            return True
        return hmac.compare_digest(candidate.encode("utf-8"), self._password.encode("utf-8"))

    def create_token(self, now: Optional[float] = None) -> str:
        exp = int((now if now is not None else time.time()) + SESSION_TTL_SECONDS)
        nonce = secrets.token_hex(8)
        payload = f"{exp}.{nonce}"
        sig = hmac.new(self._key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_token(self, token: Optional[str], now: Optional[float] = None) -> bool:
        if not self._password:
            return True
        if not token:
            return False
        parts = token.split(".")
        if len(parts) != 3:
            return False
        exp_str, nonce, sig = parts
        if not exp_str.isdigit() or not nonce or not sig:
            return False
        payload = f"{exp_str}.{nonce}"
        expected = hmac.new(self._key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        current = now if now is not None else time.time()
        return int(exp_str) > current


class WebUIController:
    """Framework-agnostic controller for Web UI API actions (easy to unit test)."""

    def __init__(
        self,
        orchestrator: Any,
        config_path: Path,
        auth: UIAuth,
        gist_store: Optional[GistConfigStore] = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.config_path = config_path
        self.auth = auth
        self.gist_store = gist_store

    def get_public_health(self) -> dict[str, Any]:
        status = self.orchestrator.get_status()
        return {
            "status": status["status"],
            "uptime_seconds": status["uptime_seconds"],
            "live_channels_count": len(status["live_channels"]),
            "watched_channels_count": len(status["watched_channels"]),
            "websocket_connected": status["websocket_connected"],
        }

    def get_status(self) -> dict[str, Any]:
        status = self.orchestrator.get_status()
        status["config_path"] = str(self.config_path)
        status["auth_required"] = self.auth.enabled
        status["cloud_sync"] = {
            "enabled": self.gist_store is not None and self.gist_store.enabled,
            "provider": "github_gist" if self.gist_store is not None else None,
            "gist_id": self.gist_store.gist_id if self.gist_store is not None else "",
        }
        return status

    def get_config_payload(self) -> dict[str, Any]:
        return {
            "config": serialize_config(self.orchestrator.config),
            "config_path": str(self.config_path),
            "cloud_sync_enabled": self.gist_store is not None and self.gist_store.enabled,
        }

    async def update_config_payload(self, body: Any) -> dict[str, Any]:
        raw_cfg = body.get("config", body) if isinstance(body, dict) else body
        # Preserve runtime health_port from current config if omitted.
        if isinstance(raw_cfg, dict):
            bot_section = dict(raw_cfg.get("bot") or {})
            bot_section.setdefault("health_port", self.orchestrator.config.bot.health_port)
            raw_cfg = dict(raw_cfg)
            raw_cfg["bot"] = bot_section

        new_config: AppConfig = parse_config_dict(raw_cfg, allow_empty_channels=True)
        save_config(new_config, self.config_path)

        cloud_synced = False
        cloud_error = ""
        if self.gist_store is not None and self.gist_store.enabled:
            try:
                await self.gist_store.save(new_config)
                cloud_synced = True
            except GistStoreError as exc:
                logger.error("GitHub Gist sync failed: %s", exc)
                cloud_error = str(exc)

        missing = await self.orchestrator.update_config(new_config)
        return {
            "ok": True,
            "config": serialize_config(self.orchestrator.config),
            "missing_channels": missing,
            "saved_to": str(self.config_path),
            "cloud_synced": cloud_synced,
            "cloud_error": cloud_error,
        }

    def test_rule_payload(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ConfigError("Request body must be a JSON object.")

        channel = str(body.get("channel", "")).strip().lstrip("#@").lower()
        chatter = str(body.get("chatter", "")).strip().lstrip("@")
        text = str(body.get("text", ""))
        if not channel:
            raise ConfigError("Select or enter a channel to test.")
        if not chatter:
            raise ConfigError("Enter a chatter username to test.")

        draft_cfg_raw = body.get("config")
        if draft_cfg_raw is not None:
            draft_cfg = parse_config_dict(draft_cfg_raw, allow_empty_channels=True)
            bot_user = self.orchestrator._bot_user
            engine = RuleEngine(
                config=draft_cfg,
                bot_login=bot_user.login,
                bot_user_id=bot_user.user_id,
            )
            synthetic = ChatMessage(
                message_id="sim-msg",
                broadcaster_user_id="sim-broadcaster",
                broadcaster_user_login=channel,
                chatter_user_id="sim-chatter",
                chatter_user_login=chatter.lower(),
                chatter_user_name=chatter,
                text=text,
            )
            matched = engine.simulate(synthetic)
        else:
            matched = self.orchestrator.simulate_message(channel, chatter, text)

        if matched is None:
            return {"matched": False}
        return {
            "matched": True,
            "rule_name": matched.rule_name,
            "channel": matched.channel_login,
            "reply": matched.text,
            "reply_as_thread": bool(matched.reply_parent_message_id),
            "notify": matched.notify,
        }

    async def test_ntfy_payload(self, body: Any) -> dict[str, Any]:
        raw_ntfy = body.get("ntfy", body) if isinstance(body, dict) else None
        if raw_ntfy is not None:
            draft = dict(raw_ntfy) if isinstance(raw_ntfy, dict) else raw_ntfy
            if isinstance(draft, dict):
                draft["enabled"] = True
            ntfy_settings = _parse_ntfy(draft, "bot.ntfy")
        else:
            ntfy_settings = self.orchestrator.config.bot.ntfy
        await self.orchestrator.send_test_ntfy(ntfy_settings)
        return {"ok": True}

    async def detect_telegram_chat_payload(self, body: Any) -> dict[str, Any]:
        bot_token = ""
        if isinstance(body, dict):
            bot_token = str(body.get("bot_token", "")).strip()
        detected = await self.orchestrator.detect_telegram_chat_id(bot_token)
        return {"ok": True, **detected}

    async def test_telegram_payload(self, body: Any) -> dict[str, Any]:
        raw_tg = body.get("telegram", body) if isinstance(body, dict) else None
        if raw_tg is not None:
            draft = dict(raw_tg) if isinstance(raw_tg, dict) else raw_tg
            if isinstance(draft, dict):
                draft["enabled"] = True
            tg_settings = _parse_telegram(draft, "bot.telegram")
        else:
            tg_settings = self.orchestrator.config.bot.telegram
        await self.orchestrator.send_test_telegram(tg_settings)
        return {"ok": True}


class WebUIServer:
    """Serves the lightweight Web UI, JSON API, and /health endpoint."""

    def __init__(
        self,
        port: int,
        orchestrator: Any,
        config_path: Path,
        ui_password: str = "",
        gist_store: Optional[GistConfigStore] = None,
    ) -> None:
        self._port = port
        self._auth = UIAuth(password=ui_password)
        self._controller = WebUIController(
            orchestrator=orchestrator,
            config_path=config_path,
            auth=self._auth,
            gist_store=gist_store,
        )
        self._runner: Any = None
        self._index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    def _is_authenticated(self, request: Any) -> bool:
        if not self._auth.enabled:
            return True
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        if self._auth.verify_token(cookie_token):
            return True
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip()
            return self._auth.verify_password(candidate)
        return False

    async def start(self) -> None:
        if self._port <= 0:
            return
        from aiohttp import web

        def _require_auth(request: Any) -> Optional[Any]:
            if not self._is_authenticated(request):
                return web.json_response({"error": "Authentication required."}, status=401)
            return None

        async def handle_health(_request: Any) -> Any:
            return web.json_response(self._controller.get_public_health())

        async def handle_index(_request: Any) -> Any:
            return web.Response(
                text=self._index_html,
                content_type="text/html",
                charset="utf-8",
                headers={"Cache-Control": "no-store"},
            )

        async def handle_auth_status(request: Any) -> Any:
            return web.json_response(
                {
                    "auth_required": self._auth.enabled,
                    "authenticated": self._is_authenticated(request),
                }
            )

        async def handle_login(request: Any) -> Any:
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"error": "Invalid JSON body."}, status=400)
            password = str((body or {}).get("password", ""))
            if not self._auth.verify_password(password):
                return web.json_response({"error": "Incorrect password."}, status=401)

            token = self._auth.create_token()
            resp = web.json_response({"ok": True})
            is_https = (
                request.scheme == "https"
                or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
            )
            resp.set_cookie(
                SESSION_COOKIE_NAME,
                token,
                max_age=SESSION_TTL_SECONDS,
                httponly=True,
                samesite="Lax",
                secure=is_https,
                path="/",
            )
            return resp

        async def handle_logout(_request: Any) -> Any:
            resp = web.json_response({"ok": True})
            resp.del_cookie(SESSION_COOKIE_NAME, path="/")
            return resp

        async def handle_status(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            return web.json_response(self._controller.get_status())

        async def handle_get_config(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            return web.json_response(self._controller.get_config_payload())

        async def handle_put_config(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            try:
                body = await request.json()
                result = await self._controller.update_config_payload(body)
                return web.json_response(result)
            except ConfigError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                logger.exception("Failed to save/apply config via Web UI.")
                return web.json_response({"error": f"Failed to apply config: {exc}"}, status=500)

        async def handle_test_rule(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            try:
                body = await request.json()
                result = self._controller.test_rule_payload(body)
                return web.json_response(result)
            except ConfigError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        async def handle_poll_now(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            try:
                await self._controller.orchestrator.poll_once()
                return web.json_response({"ok": True, "status": self._controller.get_status()})
            except Exception as exc:
                return web.json_response({"error": str(exc)}, status=500)

        async def handle_test_ntfy(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                result = await self._controller.test_ntfy_payload(body)
                return web.json_response(result)
            except (ConfigError, NtfyError) as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"error": f"Failed to send ntfy test: {exc}"}, status=500)

        async def handle_telegram_detect(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                result = await self._controller.detect_telegram_chat_payload(body)
                return web.json_response(result)
            except (ConfigError, TelegramError) as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"error": f"Failed to detect chat ID: {exc}"}, status=500)

        async def handle_telegram_test(request: Any) -> Any:
            denied = _require_auth(request)
            if denied:
                return denied
            try:
                body = await request.json()
            except Exception:
                body = {}
            try:
                result = await self._controller.test_telegram_payload(body)
                return web.json_response(result)
            except (ConfigError, TelegramError) as exc:
                return web.json_response({"error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"error": f"Failed to send Telegram test: {exc}"}, status=500)

        app = web.Application()
        app.router.add_get("/health", handle_health)
        app.router.add_get("/", handle_index)
        app.router.add_get("/api/auth/status", handle_auth_status)
        app.router.add_post("/api/auth/login", handle_login)
        app.router.add_post("/api/auth/logout", handle_logout)
        app.router.add_get("/api/status", handle_status)
        app.router.add_get("/api/config", handle_get_config)
        app.router.add_put("/api/config", handle_put_config)
        app.router.add_post("/api/test-rule", handle_test_rule)
        app.router.add_post("/api/poll", handle_poll_now)
        app.router.add_post("/api/ntfy/test", handle_test_ntfy)
        app.router.add_post("/api/telegram/detect-chat", handle_telegram_detect)
        app.router.add_post("/api/telegram/test", handle_telegram_test)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="0.0.0.0", port=self._port)
        await site.start()

        if self._auth.enabled:
            logger.info("Web UI listening on http://0.0.0.0:%d/ (password protected)", self._port)
        else:
            logger.warning(
                "Web UI listening on http://0.0.0.0:%d/ WITHOUT UI_PASSWORD set! "
                "Set UI_PASSWORD before exposing publicly.",
                self._port,
            )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
