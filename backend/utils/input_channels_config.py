"""Environment configuration of the input channels (AD-14).

A frozen :class:`InputChannelsConfig` plus a process-wide cached :func:`get_input_channels_config`,
read once at startup. Unlike the A2A parsers, a malformed or out-of-range value raises
:class:`InputChannelsConfigError` (naming the variable, never its value) so a typo fails startup instead
of silently changing a limit. ``INPUT_CHANNELS_PUBLIC_BASE_URL`` keeps the A2A behaviour (a malformed base
is ignored with a warning and the ``FRONTEND_URL``/request host fallback applies).

Tests that mutate env vars must call ``get_input_channels_config.cache_clear()``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import cache

from utils.public_base_url import parse_public_base_url

_PUBLIC_BASE_URL_VAR = "INPUT_CHANNELS_PUBLIC_BASE_URL"
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}

_MIN_BODY_BYTES = 1024
_MAX_BODY_BYTES = 10 * 1024 * 1024


class InputChannelsConfigError(ValueError):
    """A malformed or out-of-range ``INPUT_CHANNELS_*`` value (fails startup). The message never has the value."""


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise InputChannelsConfigError(f"{name}: expected a boolean")


def _get_int(
    name: str, default: int, *, minimum: int = 0, maximum: int | None = None
) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise InputChannelsConfigError(f"{name}: expected an integer") from None
    if value < minimum or (maximum is not None and value > maximum):
        bounds = (
            f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        )
        raise InputChannelsConfigError(f"{name}: must be {bounds}")
    return value


@dataclass(frozen=True)
class InputChannelsConfig:
    """Resolved input channels configuration (AD-14). Rate limits of 0 mean unlimited."""

    enabled: bool
    public_base_url: str | None
    max_body_bytes: int
    ip_rate_limit_per_minute: int
    channel_rate_limit_per_minute: int
    sender_rate_limit_per_minute: int
    max_queued_per_conversation: int
    max_reply_messages: int
    max_input_chars: int
    event_retention_days: int
    stuck_event_hours: int
    max_concurrent_turns: int
    reply_max_attempts: int
    reply_max_retry_delay_seconds: int
    test_rate_limit_per_minute: int
    max_channels_per_app: int


@cache
def get_input_channels_config() -> InputChannelsConfig:
    """Read, validate and cache the configuration.

    Raises:
        InputChannelsConfigError: a variable is malformed or out of range (names it, not its value).
    """
    return InputChannelsConfig(
        enabled=_get_bool("INPUT_CHANNELS_ENABLED", True),
        public_base_url=parse_public_base_url(_PUBLIC_BASE_URL_VAR),
        max_body_bytes=_get_int(
            "INPUT_CHANNELS_MAX_BODY_BYTES",
            262144,
            minimum=_MIN_BODY_BYTES,
            maximum=_MAX_BODY_BYTES,
        ),
        ip_rate_limit_per_minute=_get_int(
            "INPUT_CHANNELS_IP_RATE_LIMIT_PER_MINUTE", 600
        ),
        channel_rate_limit_per_minute=_get_int(
            "INPUT_CHANNELS_CHANNEL_RATE_LIMIT_PER_MINUTE", 60
        ),
        sender_rate_limit_per_minute=_get_int(
            "INPUT_CHANNELS_SENDER_RATE_LIMIT_PER_MINUTE", 10
        ),
        max_queued_per_conversation=_get_int(
            "INPUT_CHANNELS_MAX_QUEUED_PER_CONVERSATION", 5
        ),
        max_reply_messages=_get_int(
            "INPUT_CHANNELS_MAX_REPLY_MESSAGES", 3, minimum=1, maximum=10
        ),
        max_input_chars=_get_int(
            "INPUT_CHANNELS_MAX_INPUT_CHARS", 16000, minimum=1, maximum=65536
        ),
        event_retention_days=_get_int(
            "INPUT_CHANNELS_EVENT_RETENTION_DAYS", 7, minimum=1
        ),
        stuck_event_hours=_get_int("INPUT_CHANNELS_STUCK_EVENT_HOURS", 24, minimum=1),
        max_concurrent_turns=_get_int(
            "INPUT_CHANNELS_MAX_CONCURRENT_TURNS", 4, minimum=1, maximum=16
        ),
        reply_max_attempts=_get_int(
            "INPUT_CHANNELS_REPLY_MAX_ATTEMPTS", 3, minimum=1, maximum=10
        ),
        reply_max_retry_delay_seconds=_get_int(
            "INPUT_CHANNELS_REPLY_MAX_RETRY_DELAY_SECONDS", 30, maximum=300
        ),
        test_rate_limit_per_minute=_get_int(
            "INPUT_CHANNELS_TEST_RATE_LIMIT_PER_MINUTE", 10
        ),
        max_channels_per_app=_get_int("INPUT_CHANNELS_MAX_PER_APP", 20, minimum=1),
    )
