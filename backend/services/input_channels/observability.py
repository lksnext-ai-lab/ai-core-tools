"""One structured log line per webhook or processing event (AD-15).

``input_channel.event key=value ...`` plus the same fields in ``extra=`` (pattern ``A2ARequestLog.emit``). Only
fixed vocabulary and hashes are logged: never message text, replies, tokens, secrets, headers, ``serviceUrl``,
external user/tenant ids or display names. Values are reduced to a safe charset so nothing can forge a log line.
"""

from __future__ import annotations

import re

from utils.logger import get_logger

logger = get_logger(__name__)

OUTCOMES = frozenset(
    {
        "accepted",
        "duplicate",
        "ignored",
        "rejected_auth",
        "rejected_access",
        "rejected_config",
        "rejected_body",
        "rejected_payload",
        "unavailable",
        "error",
        "enqueue_failed",
        "rate_limited",
        "busy",
        "executed",
        "agent_failed",
        "recovered_rerun",
        "replied",
        "failed",
        "unknown",
        "discarded",
        "cancelled",
    }
)
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")
_MAX_VALUE = 64


def _safe(value: object) -> str:
    return _SAFE_RE.sub("", str(value))[:_MAX_VALUE] or "-"


def log_event(
    outcome: str,
    *,
    channel_id: int | None,
    provider_key: str | None,
    event_hash: str | None = None,
    correlation_id: str | None = None,
    duration_ms: float | None = None,
    error_code: str | None = None,
) -> None:
    """Log one event line.

    Args:
        outcome: One of :data:`OUTCOMES`.
        channel_id: The channel, when it is known.
        provider_key: Registry key of the channel's provider.
        event_hash: First 12 hex of ``event_key_hash`` (``hashing.short_hash``).
        correlation_id: Opaque id of the event row.
        duration_ms: Elapsed milliseconds of the step.
        error_code: A stable code of ``error_codes`` (never provider text).

    Raises:
        ValueError: ``outcome`` is not in the closed vocabulary (a programming error).
    """
    if outcome not in OUTCOMES:
        raise ValueError("unknown input channel outcome")
    fields: dict[str, object] = {
        "outcome": outcome,
        "channel_id": channel_id if channel_id is not None else "-",
        "provider_key": _safe(provider_key) if provider_key else "-",
        "event_hash": _safe(event_hash) if event_hash else "-",
        "correlation_id": _safe(correlation_id) if correlation_id else "-",
        "duration_ms": round(duration_ms, 1) if duration_ms is not None else "-",
        "error_code": _safe(error_code) if error_code else "-",
    }
    logger.info(
        "input_channel.event " + " ".join(f"{k}={v}" for k, v in fields.items()),
        extra=fields,
    )
