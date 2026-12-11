"""Port to the durable event processing (DBOS). This step only defines it; step_019 plugs the real enqueuer.

No import of ``dbos`` here: availability is asked from the scheduling module lazily, and the enqueuer is
injectable so tests (and the API when DBOS is down) never need the engine.
"""

from __future__ import annotations

from typing import Protocol

from services.input_channels.runtime_errors import FixedMessageError
from utils.logger import get_logger

logger = get_logger(__name__)


class ProcessingUnavailableError(FixedMessageError):
    """Event processing is not running in this process. The message is fixed."""

    def __init__(self) -> None:
        super().__init__("input channel event processing is not available")


class EventEnqueuer(Protocol):
    def __call__(
        self,
        *,
        event_id: int,
        channel_id: int,
        event_key_hash: str,
        partition_key: str | None,
        notice: bool,
    ) -> str:
        """Queue the processing of one registered event and return its workflow id.

        Contract for the real implementation (step_019): it MUST return or raise within a few seconds (the
        webhook answers the platform inside its ~15 s window), so it bounds the DBOS system-database connect and
        statement time itself; it never blocks indefinitely. It is called from a worker thread, is idempotent by
        workflow id and receives ids, hashes and flags only (never message data).
        """
        ...


_logged_unexpected = False


def is_available() -> bool:
    """True when DBOS is running in this process AND a real enqueuer is installed.

    Without an enqueuer every registered event would stay ``queued`` and the webhook would answer 503 forever, so
    the webhook must refuse (503, nothing registered) instead. ``False`` when the scheduling module cannot be
    imported; any other failure is logged once (class name only) and also reads as "not available".
    """
    global _logged_unexpected
    try:
        from scheduling.periodic_agent_task import dbos_running

        return bool(dbos_running()) and _enqueuer is not _unavailable_enqueuer
    except ImportError:
        return False
    except Exception as exc:  # noqa: BLE001 - an availability probe must never break a listing
        if not _logged_unexpected:
            _logged_unexpected = True
            logger.warning(
                "Input channel processing availability check failed: %s",
                type(exc).__name__,
            )
        return False


def _unavailable_enqueuer(**_kwargs: object) -> str:
    raise ProcessingUnavailableError


_enqueuer: EventEnqueuer = _unavailable_enqueuer  # type: ignore[assignment]


def get_event_enqueuer() -> EventEnqueuer:
    return _enqueuer


def set_event_enqueuer(enqueuer: EventEnqueuer | None) -> None:
    """Install ``enqueuer`` (``None`` restores the default, which raises ``ProcessingUnavailableError``)."""
    global _enqueuer
    _enqueuer = enqueuer if enqueuer is not None else _unavailable_enqueuer  # type: ignore[assignment]
