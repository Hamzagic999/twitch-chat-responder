"""Data models for configuration, Twitch users/streams, and chat messages."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

TriggerType = Literal["mention", "phrase", "mention_or_phrase", "mention_and_phrase"]
MatchMode = Literal["contains", "word", "exact", "regex"]
NtfyPriority = Literal["min", "low", "default", "high", "urgent"]


@dataclass(frozen=True)
class NtfySettings:
    """Configuration for instant phone push notifications via ntfy."""

    enabled: bool = False
    server_url: str = "https://ntfy.sh"
    topic: str = ""
    token: str = ""
    priority: NtfyPriority = "high"
    tags: str = "bell,twitch"
    notify_on_dry_run: bool = True


@dataclass(frozen=True)
class TelegramSettings:
    """Configuration for instant phone push notifications via a Telegram Bot."""

    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""
    notify_on_dry_run: bool = True
    disable_notification: bool = False


@dataclass(frozen=True)
class RuleConfig:
    """A single trigger-and-reply rule."""

    name: str
    trigger_type: TriggerType
    replies: tuple[str, ...]
    from_users: tuple[str, ...] = ("*",)
    phrases: tuple[str, ...] = ()
    match_mode: MatchMode = "contains"
    case_sensitive: bool = False
    reply_as_thread: bool = False
    cooldown_seconds: Optional[float] = None
    per_user_cooldown_seconds: float = 0.0
    notify: bool = True
    enabled: bool = True

    @property
    def matches_any_user(self) -> bool:
        return not self.from_users or "*" in self.from_users


@dataclass(frozen=True)
class ChannelConfig:
    """A watched Twitch channel and its channel-specific rules."""

    name: str
    enabled: bool = True
    use_global_rules: bool = True
    rules: tuple[RuleConfig, ...] = ()


@dataclass(frozen=True)
class BotSettings:
    """Global runtime settings for the responder."""

    username: str = ""
    poll_interval_seconds: float = 30.0
    reply_delay_min_seconds: float = 1.0
    reply_delay_max_seconds: float = 3.0
    default_cooldown_seconds: float = 30.0
    global_rate_limit_seconds: float = 1.5
    dry_run: bool = False
    health_port: int = 8080
    ntfy: NtfySettings = field(default_factory=NtfySettings)
    telegram: TelegramSettings = field(default_factory=TelegramSettings)


@dataclass(frozen=True)
class AppConfig:
    """Complete validated application configuration."""

    bot: BotSettings
    channels: tuple[ChannelConfig, ...]
    global_rules: tuple[RuleConfig, ...] = ()

    def enabled_channels(self) -> list[ChannelConfig]:
        return [ch for ch in self.channels if ch.enabled]

    def rules_for_channel(self, channel_login: str) -> list[RuleConfig]:
        login = channel_login.lower()
        for ch in self.channels:
            if ch.name == login and ch.enabled:
                combined: list[RuleConfig] = [r for r in ch.rules if r.enabled]
                if ch.use_global_rules:
                    combined.extend(r for r in self.global_rules if r.enabled)
                return combined
        return []


@dataclass(frozen=True)
class TwitchUser:
    """Resolved Twitch user identity."""

    user_id: str
    login: str
    display_name: str


@dataclass(frozen=True)
class StreamInfo:
    """Active live stream info from Twitch Helix /streams."""

    stream_id: str
    user_id: str
    user_login: str
    user_name: str
    title: str
    game_name: str
    started_at: str


@dataclass(frozen=True)
class ChatMention:
    """Structured mention fragment from EventSub channel.chat.message."""

    user_id: str
    user_login: str
    user_name: str


@dataclass(frozen=True)
class ChatMessage:
    """Normalized incoming chat message from EventSub channel.chat.message."""

    message_id: str
    broadcaster_user_id: str
    broadcaster_user_login: str
    chatter_user_id: str
    chatter_user_login: str
    chatter_user_name: str
    text: str
    mentions: tuple[ChatMention, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class MatchedReply:
    """A concrete reply action produced by the rule engine."""

    rule_name: str
    channel_login: str
    broadcaster_user_id: str
    text: str
    reply_parent_message_id: Optional[str] = None
    chatter_login: str = ""
    notify: bool = True
