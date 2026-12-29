"""Rule evaluation engine for mentions, phrases, user filters, cooldowns, and templating."""

from __future__ import annotations

import random
import re
import time
from collections import deque
from typing import Callable, Optional

from .models import AppConfig, ChatMessage, MatchedReply, RuleConfig

_PLACEHOLDER_RE = re.compile(r"\{(chatter|chatter_login|channel|bot)\}")


class RuleEngine:
    """Evaluates incoming chat messages against configured per-channel and global rules."""

    def __init__(
        self,
        config: AppConfig,
        bot_login: str,
        bot_user_id: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: Optional[random.Random] = None,
        max_seen_messages: int = 2000,
    ) -> None:
        self._config = config
        self._bot_login = bot_login.strip().lower()
        self._bot_user_id = bot_user_id.strip()
        self._clock = clock
        self._rng = rng or random.Random()

        # Precompile mention regex for plain-text fallback detection.
        self._mention_re = (
            re.compile(
                rf"(?:^|(?<!\w))@{re.escape(self._bot_login)}(?!\w)",
                re.IGNORECASE,
            )
            if self._bot_login
            else None
        )

        # Bounded message ID deduplication for EventSub at-least-once retries.
        self._max_seen = max_seen_messages
        self._seen_order: deque[str] = deque()
        self._seen_ids: set[str] = set()

        # Cooldown tracking and anti-repeat reply history.
        self._rule_last_fired: dict[tuple[str, str], float] = {}
        self._user_last_fired: dict[tuple[str, str, str], float] = {}
        self._last_reply_index: dict[tuple[str, str], int] = {}

    def update_config(self, config: AppConfig) -> None:
        """Hot-swap the active configuration while preserving dedupe and cooldown state."""
        self._config = config

    def simulate(self, message: ChatMessage) -> Optional[MatchedReply]:
        """Dry-run evaluate a synthetic message without mutating cooldowns or dedupe history."""
        if (self._bot_user_id and message.chatter_user_id == self._bot_user_id) or (
            self._bot_login and message.chatter_user_login == self._bot_login
        ):
            return None

        channel_login = message.broadcaster_user_login.lower()
        rules = self._config.rules_for_channel(channel_login)
        if not rules:
            return None

        mentioned = self.is_bot_mentioned(message)
        for rule in rules:
            if not self._matches_sender(rule, message.chatter_user_login):
                continue
            if not self._matches_trigger(rule, message, mentioned):
                continue
            template = rule.replies[0]
            replacements = {
                "chatter": message.chatter_user_name or message.chatter_user_login,
                "chatter_login": message.chatter_user_login,
                "channel": channel_login,
                "bot": self._bot_login,
            }
            reply_text = _PLACEHOLDER_RE.sub(lambda m: replacements[m.group(1)], template)
            return MatchedReply(
                rule_name=rule.name,
                channel_login=channel_login,
                broadcaster_user_id=message.broadcaster_user_id,
                text=reply_text,
                reply_parent_message_id=message.message_id if rule.reply_as_thread else None,
                chatter_login=message.chatter_user_login,
                notify=rule.notify,
            )
        return None

    def _mark_seen(self, message_id: str) -> bool:
        """Return False if message_id was already seen, otherwise record and return True."""
        if not message_id:
            return True
        if message_id in self._seen_ids:
            return False
        self._seen_ids.add(message_id)
        self._seen_order.append(message_id)
        while len(self._seen_order) > self._max_seen:
            evicted = self._seen_order.popleft()
            self._seen_ids.discard(evicted)
        return True

    def is_bot_mentioned(self, message: ChatMessage) -> bool:
        """Return True if the bot is mentioned via Twitch mention fragments or @username text."""
        for mention in message.mentions:
            if self._bot_user_id and mention.user_id == self._bot_user_id:
                return True
            if self._bot_login and mention.user_login == self._bot_login:
                return True

        if self._mention_re is not None and self._mention_re.search(message.text):
            return True

        return False

    @staticmethod
    def matches_phrase(rule: RuleConfig, text: str) -> bool:
        """Return True if message text satisfies any phrase configured on the rule."""
        if not rule.phrases:
            return False

        if rule.match_mode == "contains":
            haystack = text if rule.case_sensitive else text.casefold()
            for phrase in rule.phrases:
                needle = phrase if rule.case_sensitive else phrase.casefold()
                if needle in haystack:
                    return True
            return False

        if rule.match_mode == "exact":
            cleaned = text.strip()
            if not rule.case_sensitive:
                cleaned = cleaned.casefold()
            for phrase in rule.phrases:
                target = phrase.strip()
                if not rule.case_sensitive:
                    target = target.casefold()
                if cleaned == target:
                    return True
            return False

        if rule.match_mode == "word":
            flags = 0 if rule.case_sensitive else re.IGNORECASE
            for phrase in rule.phrases:
                pattern = rf"(?<!\w){re.escape(phrase)}(?!\w)"
                if re.search(pattern, text, flags=flags):
                    return True
            return False

        if rule.match_mode == "regex":
            flags = 0 if rule.case_sensitive else re.IGNORECASE
            for phrase in rule.phrases:
                if re.search(phrase, text, flags=flags):
                    return True
            return False

        return False

    def _matches_sender(self, rule: RuleConfig, chatter_login: str) -> bool:
        if rule.matches_any_user:
            return True
        return chatter_login.lower() in rule.from_users

    def _matches_trigger(self, rule: RuleConfig, message: ChatMessage, mentioned: bool) -> bool:
        if rule.trigger_type == "mention":
            return mentioned
        if rule.trigger_type == "phrase":
            return self.matches_phrase(rule, message.text)
        if rule.trigger_type == "mention_or_phrase":
            return mentioned or self.matches_phrase(rule, message.text)
        if rule.trigger_type == "mention_and_phrase":
            return mentioned and self.matches_phrase(rule, message.text)
        return False

    def _is_on_cooldown(
        self,
        channel_login: str,
        rule: RuleConfig,
        chatter_login: str,
        now: float,
    ) -> bool:
        rule_cd = (
            rule.cooldown_seconds
            if rule.cooldown_seconds is not None
            else self._config.bot.default_cooldown_seconds
        )
        rule_key = (channel_login, rule.name)
        last_rule = self._rule_last_fired.get(rule_key)
        if last_rule is not None and (now - last_rule) < rule_cd:
            return True

        if rule.per_user_cooldown_seconds > 0:
            user_key = (channel_login, rule.name, chatter_login)
            last_user = self._user_last_fired.get(user_key)
            if last_user is not None and (now - last_user) < rule.per_user_cooldown_seconds:
                return True

        return False

    def _record_fired(
        self,
        channel_login: str,
        rule: RuleConfig,
        chatter_login: str,
        now: float,
    ) -> None:
        self._rule_last_fired[(channel_login, rule.name)] = now
        if rule.per_user_cooldown_seconds > 0:
            self._user_last_fired[(channel_login, rule.name, chatter_login)] = now

    def _choose_reply(self, channel_login: str, rule: RuleConfig, message: ChatMessage) -> str:
        key = (channel_login, rule.name)
        count = len(rule.replies)
        if count == 1:
            idx = 0
        else:
            prev_idx = self._last_reply_index.get(key)
            candidates = [i for i in range(count) if i != prev_idx]
            idx = self._rng.choice(candidates)
        self._last_reply_index[key] = idx

        template = rule.replies[idx]
        replacements = {
            "chatter": message.chatter_user_name or message.chatter_user_login,
            "chatter_login": message.chatter_user_login,
            "channel": channel_login,
            "bot": self._bot_login,
        }
        return _PLACEHOLDER_RE.sub(lambda m: replacements[m.group(1)], template)

    def evaluate(self, message: ChatMessage) -> Optional[MatchedReply]:
        """Evaluate an incoming chat message and return a MatchedReply if a rule triggers."""
        # Never reply to our own messages (prevents self-reply loops).
        if (self._bot_user_id and message.chatter_user_id == self._bot_user_id) or (
            self._bot_login and message.chatter_user_login == self._bot_login
        ):
            return None

        # Ignore duplicate EventSub deliveries for the same message_id.
        if not self._mark_seen(message.message_id):
            return None

        channel_login = message.broadcaster_user_login.lower()
        rules = self._config.rules_for_channel(channel_login)
        if not rules:
            return None

        mentioned = self.is_bot_mentioned(message)
        now = self._clock()

        for rule in rules:
            if not self._matches_sender(rule, message.chatter_user_login):
                continue
            if not self._matches_trigger(rule, message, mentioned):
                continue
            if self._is_on_cooldown(channel_login, rule, message.chatter_user_login, now):
                continue

            self._record_fired(channel_login, rule, message.chatter_user_login, now)
            reply_text = self._choose_reply(channel_login, rule, message)
            return MatchedReply(
                rule_name=rule.name,
                channel_login=channel_login,
                broadcaster_user_id=message.broadcaster_user_id,
                text=reply_text,
                reply_parent_message_id=message.message_id if rule.reply_as_thread else None,
                chatter_login=message.chatter_user_login,
                notify=rule.notify,
            )

        return None
