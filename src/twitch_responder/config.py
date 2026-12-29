"""Configuration loader and validator supporting YAML and JSON."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from .models import (
    AppConfig,
    BotSettings,
    ChannelConfig,
    MatchMode,
    NtfyPriority,
    NtfySettings,
    RuleConfig,
    TelegramSettings,
    TriggerType,
)

VALID_TRIGGER_TYPES: set[str] = {
    "mention",
    "phrase",
    "mention_or_phrase",
    "mention_and_phrase",
}
VALID_MATCH_MODES: set[str] = {"contains", "word", "exact", "regex"}
VALID_NTFY_PRIORITIES: set[str] = {"min", "low", "default", "high", "urgent"}


class ConfigError(ValueError):
    """Raised when the configuration file or inline config is invalid."""


def _normalize_login(value: str) -> str:
    cleaned = value.strip().lstrip("@#").lower()
    return cleaned


def _parse_yaml(raw_text: str) -> Any:
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ConfigError(
            "PyYAML is required to load YAML config files. "
            "Install it with `pip install PyYAML` or use a `.json` config file."
        ) from exc
    try:
        return yaml.safe_load(raw_text)
    except Exception as exc:
        raise ConfigError(f"Failed to parse YAML configuration: {exc}") from exc


def _parse_json(raw_text: str) -> Any:
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Failed to parse JSON configuration: {exc}") from exc


def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"`{path}` must be a mapping/object.")
    return value


def _require_non_negative_float(value: Any, path: str, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"`{path}` must be a number.")
    result = float(value)
    if result < minimum:
        raise ConfigError(f"`{path}` must be >= {minimum}, got {result}.")
    return result


def _parse_rule(raw: Any, path: str) -> RuleConfig:
    data = _require_mapping(raw, path)

    name = str(data.get("name", "")).strip()
    if not name:
        raise ConfigError(f"`{path}.name` is required and cannot be empty.")

    trigger_type = str(data.get("trigger_type", "")).strip().lower()
    if trigger_type not in VALID_TRIGGER_TYPES:
        raise ConfigError(
            f"`{path}.trigger_type` must be one of {sorted(VALID_TRIGGER_TYPES)}, "
            f"got {trigger_type!r}."
        )

    raw_from_users = data.get("from_users")
    if raw_from_users is None:
        from_users: tuple[str, ...] = ("*",)
    elif isinstance(raw_from_users, str):
        cleaned = _normalize_login(raw_from_users)
        from_users = (cleaned,) if cleaned else ("*",)
    elif isinstance(raw_from_users, list):
        parsed_users = [_normalize_login(str(u)) for u in raw_from_users if str(u).strip()]
        from_users = tuple(parsed_users) if parsed_users else ("*",)
    else:
        raise ConfigError(f"`{path}.from_users` must be a list of usernames or '*'.")

    raw_phrases = data.get("phrases", [])
    if isinstance(raw_phrases, str):
        raw_phrases = [raw_phrases]
    if not isinstance(raw_phrases, list):
        raise ConfigError(f"`{path}.phrases` must be a list of strings.")
    phrases = tuple(str(p) for p in raw_phrases if str(p).strip())

    if trigger_type in {"phrase", "mention_or_phrase", "mention_and_phrase"} and not phrases:
        raise ConfigError(
            f"`{path}.phrases` must contain at least one phrase when "
            f"trigger_type is {trigger_type!r}."
        )

    match_mode = str(data.get("match_mode", "contains")).strip().lower()
    if match_mode not in VALID_MATCH_MODES:
        raise ConfigError(
            f"`{path}.match_mode` must be one of {sorted(VALID_MATCH_MODES)}, "
            f"got {match_mode!r}."
        )

    if match_mode == "regex":
        for idx, pattern in enumerate(phrases):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ConfigError(
                    f"`{path}.phrases[{idx}]` is not a valid regular expression: {exc}"
                ) from exc

    raw_replies = data.get("replies")
    if isinstance(raw_replies, str):
        raw_replies = [raw_replies]
    if not isinstance(raw_replies, list) or not raw_replies:
        raise ConfigError(f"`{path}.replies` must be a non-empty list of reply templates.")
    replies = tuple(str(r).strip() for r in raw_replies if str(r).strip())
    if not replies:
        raise ConfigError(f"`{path}.replies` must contain at least one non-empty reply.")

    cooldown_raw = data.get("cooldown_seconds")
    cooldown_seconds: Optional[float] = None
    if cooldown_raw is not None:
        cooldown_seconds = _require_non_negative_float(cooldown_raw, f"{path}.cooldown_seconds")

    per_user_cd = _require_non_negative_float(
        data.get("per_user_cooldown_seconds", 0.0),
        f"{path}.per_user_cooldown_seconds",
    )

    case_sensitive = bool(data.get("case_sensitive", False))
    reply_as_thread = bool(data.get("reply_as_thread", False))
    notify = bool(data.get("notify", True))
    enabled = bool(data.get("enabled", True))

    return RuleConfig(
        name=name,
        trigger_type=trigger_type,  # type: ignore[arg-type]
        replies=replies,
        from_users=from_users,
        phrases=phrases,
        match_mode=match_mode,  # type: ignore[arg-type]
        case_sensitive=case_sensitive,
        reply_as_thread=reply_as_thread,
        cooldown_seconds=cooldown_seconds,
        per_user_cooldown_seconds=per_user_cd,
        notify=notify,
        enabled=enabled,
    )


def _parse_ntfy(raw: Any, path: str = "bot.ntfy") -> NtfySettings:
    if raw is None:
        return NtfySettings()
    data = _require_mapping(raw, path)
    enabled = bool(data.get("enabled", False))
    server_url = str(data.get("server_url", "https://ntfy.sh")).strip().rstrip("/") or "https://ntfy.sh"
    if not (server_url.startswith("http://") or server_url.startswith("https://")):
        raise ConfigError(f"`{path}.server_url` must start with http:// or https://.")

    topic = str(data.get("topic", "")).strip().lstrip("/")
    if enabled and not topic and not os.getenv("NTFY_TOPIC", "").strip():
        raise ConfigError(
            f"`{path}.topic` is required when ntfy notifications are enabled (or set NTFY_TOPIC env var)."
        )

    token = str(data.get("token", "")).strip()
    priority = str(data.get("priority", "high")).strip().lower()
    if priority not in VALID_NTFY_PRIORITIES:
        raise ConfigError(
            f"`{path}.priority` must be one of {sorted(VALID_NTFY_PRIORITIES)}, got {priority!r}."
        )
    tags = str(data.get("tags", "bell,twitch")).strip()
    notify_on_dry_run = bool(data.get("notify_on_dry_run", True))

    return NtfySettings(
        enabled=enabled,
        server_url=server_url,
        topic=topic,
        token=token,
        priority=priority,  # type: ignore[arg-type]
        tags=tags,
        notify_on_dry_run=notify_on_dry_run,
    )


def _parse_telegram(raw: Any, path: str = "bot.telegram") -> TelegramSettings:
    if raw is None:
        return TelegramSettings()
    data = _require_mapping(raw, path)
    enabled = bool(data.get("enabled", False))
    bot_token = str(data.get("bot_token", "")).strip()
    chat_id = str(data.get("chat_id", "")).strip()

    if enabled:
        if not bot_token and not os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
            raise ConfigError(
                f"`{path}.bot_token` is required when Telegram notifications are enabled "
                "(or set TELEGRAM_BOT_TOKEN env var)."
            )
        if not chat_id and not os.getenv("TELEGRAM_CHAT_ID", "").strip():
            raise ConfigError(
                f"`{path}.chat_id` is required when Telegram notifications are enabled "
                "(click Auto-Detect Chat ID or set TELEGRAM_CHAT_ID env var)."
            )

    notify_on_dry_run = bool(data.get("notify_on_dry_run", True))
    disable_notification = bool(data.get("disable_notification", False))

    return TelegramSettings(
        enabled=enabled,
        bot_token=bot_token,
        chat_id=chat_id,
        notify_on_dry_run=notify_on_dry_run,
        disable_notification=disable_notification,
    )


def parse_config_dict(raw: Any, *, allow_empty_channels: bool = False) -> AppConfig:
    """Validate and convert a raw dictionary into an AppConfig."""
    root = _require_mapping(raw, "config")

    bot_raw = _require_mapping(root.get("bot", {}), "bot")
    username = _normalize_login(str(bot_raw.get("username", "")))
    poll_interval = _require_non_negative_float(
        bot_raw.get("poll_interval_seconds", 30.0),
        "bot.poll_interval_seconds",
        minimum=5.0,
    )
    delay_min = _require_non_negative_float(
        bot_raw.get("reply_delay_min_seconds", 1.0),
        "bot.reply_delay_min_seconds",
    )
    delay_max = _require_non_negative_float(
        bot_raw.get("reply_delay_max_seconds", 3.0),
        "bot.reply_delay_max_seconds",
    )
    if delay_max < delay_min:
        raise ConfigError(
            "`bot.reply_delay_max_seconds` must be >= `bot.reply_delay_min_seconds`."
        )
    default_cd = _require_non_negative_float(
        bot_raw.get("default_cooldown_seconds", 30.0),
        "bot.default_cooldown_seconds",
    )
    global_rate = _require_non_negative_float(
        bot_raw.get("global_rate_limit_seconds", 1.5),
        "bot.global_rate_limit_seconds",
    )
    dry_run = bool(bot_raw.get("dry_run", False))

    health_port_raw = bot_raw.get("health_port", 8080)
    if isinstance(health_port_raw, bool) or not isinstance(health_port_raw, int):
        raise ConfigError("`bot.health_port` must be an integer.")
    if not (0 <= health_port_raw <= 65535):
        raise ConfigError("`bot.health_port` must be between 0 and 65535.")

    ntfy_settings = _parse_ntfy(bot_raw.get("ntfy"), "bot.ntfy")
    telegram_settings = _parse_telegram(bot_raw.get("telegram"), "bot.telegram")

    bot_settings = BotSettings(
        username=username,
        poll_interval_seconds=poll_interval,
        reply_delay_min_seconds=delay_min,
        reply_delay_max_seconds=delay_max,
        default_cooldown_seconds=default_cd,
        global_rate_limit_seconds=global_rate,
        dry_run=dry_run,
        health_port=health_port_raw,
        ntfy=ntfy_settings,
        telegram=telegram_settings,
    )

    global_rules_raw = root.get("global_rules", [])
    if global_rules_raw is None:
        global_rules_raw = []
    if not isinstance(global_rules_raw, list):
        raise ConfigError("`global_rules` must be a list.")
    global_rules = tuple(
        _parse_rule(item, f"global_rules[{idx}]") for idx, item in enumerate(global_rules_raw)
    )

    channels_raw = root.get("channels", [] if allow_empty_channels else None)
    if channels_raw is None and allow_empty_channels:
        channels_raw = []
    if not isinstance(channels_raw, list):
        raise ConfigError("`channels` must be a list of watched channels.")
    if not channels_raw and not allow_empty_channels:
        raise ConfigError("`channels` must be a non-empty list of watched channels.")

    seen_channels: set[str] = set()
    channels: list[ChannelConfig] = []
    for idx, ch_raw in enumerate(channels_raw):
        ch_map = _require_mapping(ch_raw, f"channels[{idx}]")
        ch_name = _normalize_login(str(ch_map.get("name", "")))
        if not ch_name:
            raise ConfigError(f"`channels[{idx}].name` is required.")
        if ch_name in seen_channels:
            raise ConfigError(f"Duplicate channel entry for `{ch_name}`.")
        seen_channels.add(ch_name)

        ch_enabled = bool(ch_map.get("enabled", True))
        use_global_rules = bool(ch_map.get("use_global_rules", True))

        rules_raw = ch_map.get("rules", [])
        if rules_raw is None:
            rules_raw = []
        if not isinstance(rules_raw, list):
            raise ConfigError(f"`channels[{idx}].rules` must be a list.")
        ch_rules = tuple(
            _parse_rule(r, f"channels[{idx}].rules[{r_idx}]")
            for r_idx, r in enumerate(rules_raw)
        )
        if not allow_empty_channels and ch_enabled and not ch_rules and not (use_global_rules and global_rules):
            raise ConfigError(
                f"Enabled channel `{ch_name}` has no rules and no applicable global_rules."
            )

        channels.append(
            ChannelConfig(
                name=ch_name,
                enabled=ch_enabled,
                use_global_rules=use_global_rules,
                rules=ch_rules,
            )
        )

    if not allow_empty_channels and not any(ch.enabled for ch in channels):
        raise ConfigError("At least one channel must have `enabled: true`.")

    return AppConfig(
        bot=bot_settings,
        channels=tuple(channels),
        global_rules=global_rules,
    )


def default_empty_config() -> AppConfig:
    """Return a clean starter config for first-time Web UI setup."""
    return AppConfig(bot=BotSettings(), channels=(), global_rules=())


def _serialize_rule(rule: RuleConfig) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": rule.name,
        "enabled": rule.enabled,
        "trigger_type": rule.trigger_type,
        "from_users": list(rule.from_users),
        "phrases": list(rule.phrases),
        "match_mode": rule.match_mode,
        "case_sensitive": rule.case_sensitive,
        "reply_as_thread": rule.reply_as_thread,
        "cooldown_seconds": rule.cooldown_seconds,
        "per_user_cooldown_seconds": rule.per_user_cooldown_seconds,
        "notify": rule.notify,
        "replies": list(rule.replies),
    }
    return data


def serialize_config(config: AppConfig) -> dict[str, Any]:
    """Convert an AppConfig into a plain JSON/YAML-serializable dictionary."""
    return {
        "bot": {
            "username": config.bot.username,
            "poll_interval_seconds": config.bot.poll_interval_seconds,
            "reply_delay_min_seconds": config.bot.reply_delay_min_seconds,
            "reply_delay_max_seconds": config.bot.reply_delay_max_seconds,
            "default_cooldown_seconds": config.bot.default_cooldown_seconds,
            "global_rate_limit_seconds": config.bot.global_rate_limit_seconds,
            "dry_run": config.bot.dry_run,
            "health_port": config.bot.health_port,
            "ntfy": {
                "enabled": config.bot.ntfy.enabled,
                "server_url": config.bot.ntfy.server_url,
                "topic": config.bot.ntfy.topic,
                "token": config.bot.ntfy.token,
                "priority": config.bot.ntfy.priority,
                "tags": config.bot.ntfy.tags,
                "notify_on_dry_run": config.bot.ntfy.notify_on_dry_run,
            },
            "telegram": {
                "enabled": config.bot.telegram.enabled,
                "bot_token": config.bot.telegram.bot_token,
                "chat_id": config.bot.telegram.chat_id,
                "notify_on_dry_run": config.bot.telegram.notify_on_dry_run,
                "disable_notification": config.bot.telegram.disable_notification,
            },
        },
        "channels": [
            {
                "name": ch.name,
                "enabled": ch.enabled,
                "use_global_rules": ch.use_global_rules,
                "rules": [_serialize_rule(r) for r in ch.rules],
            }
            for ch in config.channels
        ],
        "global_rules": [_serialize_rule(r) for r in config.global_rules],
    }


def resolve_config_path(path: Optional[str | Path] = None) -> Path:
    """Return the path used to load and persist configuration."""
    return Path(path or os.getenv("CONFIG_PATH", "/data/config.yaml" if Path("/data").is_dir() else "config.yaml"))


def save_config(config: AppConfig, path: str | Path) -> Path:
    """Persist an AppConfig atomically to YAML or JSON based on file extension."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = serialize_config(config)
    suffix = target.suffix.lower()

    if suffix in {".yaml", ".yml"}:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ConfigError(
                "PyYAML is required to save YAML config files. Use a `.json` path or install PyYAML."
            ) from exc
        rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    else:
        rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(rendered, encoding="utf-8")
    tmp_path.replace(target)
    return target


def load_config(
    path: Optional[str | Path] = None,
    *,
    allow_empty_channels: bool = False,
    allow_missing: bool = False,
) -> AppConfig:
    """Load configuration from CONFIG_JSON / CONFIG_YAML env vars or a YAML/JSON file."""
    env_json = os.getenv("CONFIG_JSON", "").strip()
    env_yaml = os.getenv("CONFIG_YAML", "").strip()

    resolved_path = Path(path or os.getenv("CONFIG_PATH", "config.yaml"))
    if resolved_path.is_file():
        content = resolved_path.read_text(encoding="utf-8")
        suffix = resolved_path.suffix.lower()
        if suffix == ".json":
            raw = _parse_json(content)
        elif suffix in {".yaml", ".yml"}:
            raw = _parse_yaml(content)
        else:
            try:
                raw = _parse_json(content)
            except ConfigError:
                raw = _parse_yaml(content)
        return parse_config_dict(raw, allow_empty_channels=allow_empty_channels)

    if path is None and env_json:
        raw = _parse_json(env_json)
        return parse_config_dict(raw, allow_empty_channels=allow_empty_channels)

    if path is None and env_yaml:
        raw = _parse_yaml(env_yaml)
        return parse_config_dict(raw, allow_empty_channels=allow_empty_channels)

    if allow_missing:
        return default_empty_config()

    raise ConfigError(f"Configuration file not found: {resolved_path}")
