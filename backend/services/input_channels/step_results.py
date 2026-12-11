"""Values the step functions of a turn return (what DBOS persists): enums, ints and codes only.

Frozen dataclasses of plain values pickle safely and never carry message text, names, references or secrets. The
workflow feeds them to ``turn_processor.final_status_for``; the finishing step does exactly what it is told.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from services.input_channels import event_states as states


class BeginAction(StrEnum):
    RUN = "run"
    NOTICE = "notice"
    STOP = "stop"


class ReplyOutcome(StrEnum):
    """What one attempt to send a part ended with. ``CANCELLED`` / ``UNKNOWN`` share the event status names."""

    ACCEPTED = "accepted"
    CANCELLED = states.CANCELLED
    UNKNOWN = states.UNKNOWN
    FAILED = "failed"


@dataclass(frozen=True)
class BeginOutcome:
    """``notice_key`` is set for a notice (the workflow needs it to end BUSY / RATE_LIMITED as ``discarded``).

    ``conversation_key`` (a turn only) is the conversation key hash the guard locks on; it is already the DBOS
    partition key, so persisting it in the step result exposes nothing new, and it replays with the step."""

    action: BeginAction
    notice_key: str | None = None
    conversation_key: str | None = None


@dataclass(frozen=True)
class AgentTurnResult:
    """Parts ready to send (0 = nothing to send) and the stable code of an agent failure, if any."""

    parts: int
    error_code: str | None = None


@dataclass(frozen=True)
class PartResult:
    """Outcome of one send attempt; ``error_code`` is set for ``FAILED`` (a terminal failure code)."""

    outcome: ReplyOutcome
    error_code: str | None = None
