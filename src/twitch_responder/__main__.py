"""CLI entrypoint for the Twitch live-aware chat responder."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path
from typing import Optional

from .auth import AuthError, TokenManager
from .config import ConfigError, load_config, resolve_config_path, save_config
from .eventsub import EventSubClient
from .gist_store import GistConfigStore
from .models import AppConfig, TwitchUser
from .ntfy import NtfyNotifier
from .orchestrator import BotOrchestrator
from .telegram import TelegramNotifier
from .twitch_api import HelixClient
from .web_ui import WebUIServer

logger = logging.getLogger("twitch_responder")


def _load_dotenv_if_present(dotenv_path: Path = Path(".env")) -> None:
    """Minimal zero-dependency .env loader (does not overwrite existing env vars)."""
    if not dotenv_path.is_file():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _apply_env_overrides(config: AppConfig, dry_run_flag: bool) -> AppConfig:
    env_dry_run = os.getenv("DRY_RUN", "").strip().lower() in {"1", "true", "yes"}
    env_port = os.getenv("PORT", "").strip()

    bot = config.bot
    if dry_run_flag or env_dry_run:
        bot = replace(bot, dry_run=True)
    if env_port.isdigit():
        bot = replace(bot, health_port=int(env_port))

    return replace(config, bot=bot)


async def _run_bot(config: AppConfig, config_path: Path, *, dry_run_flag: bool = False) -> None:
    import aiohttp

    client_id = os.getenv("TWITCH_CLIENT_ID", "")
    client_secret = os.getenv("TWITCH_CLIENT_SECRET", "")
    refresh_token = os.getenv("TWITCH_REFRESH_TOKEN", "")
    access_token = os.getenv("TWITCH_ACCESS_TOKEN", "")
    token_store_path = os.getenv("TOKEN_STORE_PATH", "").strip() or None
    ui_password = os.getenv("UI_PASSWORD", "")

    token_manager = TokenManager(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        access_token=access_token,
        token_store_path=token_store_path,
    )

    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        token_manager.attach_session(session)

        gist_store = GistConfigStore.from_env(session=session)
        if gist_store is not None:
            try:
                cloud_cfg = await gist_store.load()
                if cloud_cfg is not None:
                    config = _apply_env_overrides(cloud_cfg, dry_run_flag=dry_run_flag)
                    try:
                        save_config(config, config_path)
                    except Exception:
                        pass
            except Exception as exc:
                logger.error("Failed to load config from GitHub Gist on startup: %s", exc)

        validation = await token_manager.validate()
        bot_login = config.bot.username or validation.login
        if config.bot.username and config.bot.username != validation.login:
            logger.warning(
                "Configured bot.username (%s) differs from OAuth token login (%s); using token login.",
                config.bot.username,
                validation.login,
            )
            bot_login = validation.login

        bot_user = TwitchUser(
            user_id=validation.user_id,
            login=bot_login,
            display_name=bot_login,
        )

        helix = HelixClient(token_manager=token_manager, session=session)
        notifier = NtfyNotifier(session=session)
        telegram_notifier = TelegramNotifier(session=session)

        orchestrator: Optional[BotOrchestrator] = None

        async def _on_ready(session_id: str) -> None:
            assert orchestrator is not None
            await orchestrator.on_session_ready(session_id)

        async def _on_message(msg) -> None:
            assert orchestrator is not None
            await orchestrator.handle_chat_message(msg)

        async def _on_revocation(broadcaster_id: str, reason: str) -> None:
            assert orchestrator is not None
            await orchestrator.on_revocation(broadcaster_id, reason)

        eventsub = EventSubClient(
            session=session,
            on_session_ready=_on_ready,
            on_chat_message=_on_message,
            on_revocation=_on_revocation,
        )
        orchestrator = BotOrchestrator(
            config=config,
            helix=helix,
            eventsub=eventsub,
            bot_user=bot_user,
            notifier=notifier,
            telegram_notifier=telegram_notifier,
        )

        web_server = WebUIServer(
            port=config.bot.health_port,
            orchestrator=orchestrator,
            config_path=config_path,
            ui_password=ui_password,
            gist_store=gist_store,
        )
        await web_server.start()

        stop_triggered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _handle_signal(sig_name: str) -> None:
            logger.info("Received %s; shutting down gracefully...", sig_name)
            stop_triggered.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _handle_signal, sig.name)
            except NotImplementedError:
                pass

        bot_task = asyncio.create_task(orchestrator.run(), name="bot-orchestrator")
        stop_waiter = asyncio.create_task(stop_triggered.wait(), name="signal-waiter")

        try:
            done, _ = await asyncio.wait(
                {bot_task, stop_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if bot_task in done:
                bot_task.result()
        finally:
            stop_waiter.cancel()
            await orchestrator.stop()
            if not bot_task.done():
                bot_task.cancel()
                try:
                    await bot_task
                except asyncio.CancelledError:
                    pass
            await web_server.stop()
            logger.info("Shutdown complete.")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="twitch-responder",
        description="Live-aware multi-channel Twitch chat auto-responder with Web UI.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to YAML or JSON config file (defaults to CONFIG_PATH env var or config.yaml).",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration and exit without connecting to Twitch.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log matched replies without sending any messages to Twitch chat.",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR).",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _load_dotenv_if_present()
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    config_path = resolve_config_path(args.config)

    try:
        config = load_config(
            args.config,
            allow_empty_channels=not args.check_config,
            allow_missing=not args.check_config,
        )
        config = _apply_env_overrides(config, dry_run_flag=args.dry_run)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if args.check_config:
        enabled = config.enabled_channels()
        logger.info(
            "Configuration is valid: %d enabled channel(s), %d global rule(s), dry_run=%s.",
            len(enabled),
            len(config.global_rules),
            config.bot.dry_run,
        )
        for ch in enabled:
            rules = config.rules_for_channel(ch.name)
            logger.info("  #%s -> %d active rule(s): %s", ch.name, len(rules), [r.name for r in rules])
        return 0

    try:
        asyncio.run(_run_bot(config, config_path=config_path, dry_run_flag=args.dry_run))
    except AuthError as exc:
        logger.error("Authentication error: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
