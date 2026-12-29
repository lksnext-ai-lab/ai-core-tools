"""Port to the durable event processing (DBOS): availability, the workflow id and the event enqueuer.

No import of ``dbos`` (nor of ``scheduling`` at module level) here: availability and the real enqueuer are asked
from the scheduling module lazily, and the enqueuer is injectable so tests never need the engine.
"""

from __future__ import annotations

from typing import Protocol

from services.input_channels.runtime_errors import FixedMessageError
from utils.logger import get_logger

logger = get_logger(__name__)

WORKFLOW_ID_PREFIX = "input-channel-event"


def workflow_id_for(channel_id: int, event_key_hash: str) -> str:
    """The deterministic DBOS workflow id of an event (AD-7): the same for turns and notices, ids and hash only."""
    return f"{WORKFLOW_ID_PREFIX}-{channel_id}-{event_key_hash}"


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

        Contract: it returns or raises within a few seconds (the webhook answers the platform inside its ~15 s
        window: the caller stops waiting after the time that remains, see ``ingest_effects.enqueue``). It is called
        from a worker thread, is idempotent by workflow id and receives ids, hashes and flags only (never message
        data).
        """
        ...


_logged_unexpected = False


def is_available() -> bool:
    """True when DBOS is running in this process (the event enqueuer always exists: the DBOS one by default).

    Without DBOS every registered event would stay ``queued`` and the webhook would answer 503 forever, so the
    webhook must refuse (503, nothing registered) instead. ``False`` when the scheduling module cannot be
    imported; any other failure is logged once (class name only) and also reads as "not available".
    """
    global _logged_unexpected
    try:
        from scheduling.periodic_agent_task import dbos_running

        return bool(dbos_running())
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


def _dbos_enqueuer(**kwargs: object) -> str:
    """The default enqueuer: ``scheduling.input_channel_turns.enqueue_event`` (imported lazily)."""
    from scheduling.input_channel_turns import enqueue_event

    return enqueue_event(**kwargs)  # type: ignore[arg-type]


_enqueuer: EventEnqueuer = _dbos_enqueuer  # type: ignore[assignment]


def get_event_enqueuer() -> EventEnqueuer:
    return _enqueuer


def set_event_enqueuer(enqueuer: EventEnqueuer | None) -> None:
    """Install ``enqueuer`` (``None`` restores the default, the DBOS one)."""
    global _enqueuer
    _enqueuer = enqueuer if enqueuer is not None else _dbos_enqueuer  # type: ignore[assignment]
