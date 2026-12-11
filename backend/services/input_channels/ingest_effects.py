"""Database and queue side effects of the webhook ingestion that are NOT the registration itself.

All functions here are synchronous (run them in the threadpool) except ``enqueue``. The best-effort writes use a
short lock timeout so a busy channel row can never stretch the platform-facing request, and never fail it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial

from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import rate_limits, workflow_port
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from utils.logger import get_logger

logger = get_logger(__name__)

# Lock wait of the best-effort writes (error status, enqueue marker, ``last_event_at``).
BEST_EFFORT_LOCK_TIMEOUT = "200ms"
# ``last_event_at`` is a dashboard "last activity" value: minute granularity is plenty and caps the UPDATEs (each one
# takes the channel row lock) at one per channel per minute instead of one per message.
LAST_EVENT_MIN_INTERVAL = timedelta(seconds=60)


def _warn(channel_id: int, what: str, exc: Exception) -> None:
    """Class-name-only warning of a failed best-effort write, at most once a minute per channel (a busy channel
    row would otherwise log on every message)."""
    if rate_limits.allow_error_write(channel_id, "best_effort_warning"):
        logger.warning("Input channel %s failed: %s", what, type(exc).__name__)


def _write_error(db: Session, channel_id: int, code: str, now: datetime) -> None:
    try:
        InputChannelRepository.set_local_lock_timeout(db, BEST_EFFORT_LOCK_TIMEOUT)
        InputChannelRepository.touch_status(
            db, channel_id, last_error_code=code, last_error_at=now
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001 - best effort: never changes the HTTP answer
        db.rollback()
        _warn(channel_id, "status write", exc)


async def note_error(db: Session, channel_id: int, code: str, now: datetime) -> None:
    """Record ``code`` on the channel at most once a minute per (channel, code) (no write amplification)."""
    if rate_limits.allow_error_write(channel_id, code):
        await run_in_threadpool(_write_error, db, channel_id, code, now)


def _after_enqueue(
    db: Session, event_id: int, channel_id: int, touch: bool, now: datetime
) -> None:
    """Mark the event enqueued, then (dashboard only) refresh ``last_event_at`` when stale. Best effort."""
    try:
        InputChannelRepository.set_local_lock_timeout(db, BEST_EFFORT_LOCK_TIMEOUT)
        Repo.mark_enqueued(db, event_id, now)
        db.commit()  # the workflow exists; a missed marker is repaired by maintenance
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _warn(channel_id, "enqueue marker", exc)
    if not touch:
        return
    try:
        InputChannelRepository.set_local_lock_timeout(db, BEST_EFFORT_LOCK_TIMEOUT)
        if InputChannelRepository.touch_last_event_if_stale(
            db, channel_id, now, LAST_EVENT_MIN_INTERVAL
        ):
            db.commit()
        else:
            db.rollback()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _warn(channel_id, "last_event update", exc)


async def enqueue(
    db: Session,
    *,
    event_id: int,
    channel_id: int,
    event_key_hash: str,
    partition_key: str,
    notice: bool,
    touch_last_event: bool,
    now: datetime,
) -> bool:
    """Hand the registered event to the workflow port (ids, hash and flags only); ``False`` when it failed.

    Idempotent by workflow id on the other side, so a duplicate of a non-terminal event may call it again. After
    a successful enqueue the marker (and, for new events, ``last_event_at``) are written best effort.
    """
    enqueuer = workflow_port.get_event_enqueuer()
    try:
        await run_in_threadpool(
            partial(
                enqueuer,
                event_id=event_id,
                channel_id=channel_id,
                event_key_hash=event_key_hash,
                partition_key=None if notice else partition_key,
                notice=notice,
            )
        )
    except Exception as exc:  # noqa: BLE001 - the row stays queued without enqueued_at
        logger.warning("Input channel enqueue failed: %s", type(exc).__name__)
        return False
    await run_in_threadpool(
        _after_enqueue, db, event_id, channel_id, touch_last_event, now
    )
    return True
