"""Database and queue side effects of the webhook ingestion that are NOT the registration itself.

All functions here are synchronous (run them in the threadpool) except ``enqueue``. The best-effort writes use a
short lock timeout so a busy channel row can never stretch the platform-facing request, and never fail it.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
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
# The enqueue (a few statements on DBOS's system database) must never stretch the platform-facing request: the
# caller stops waiting after this, or after what the request deadline leaves (minus ``ENQUEUE_MARGIN_S``).
ENQUEUE_TIMEOUT_S = 5.0
ENQUEUE_MARGIN_S = 0.5
# DBOS retries connection errors of its system database without limit, so a call abandoned by the timeout can keep
# its thread for as long as the outage lasts. The enqueue therefore runs on its OWN small executor behind a
# non-blocking semaphore: when every slot is held by a stalled call the webhook answers 503 immediately and starts
# no thread. Operators can additionally bound connecting and lock waits through the system database URL, e.g.
# ``DBOS_DATABASE_URL=postgresql://...?connect_timeout=5&options=-c%20lock_timeout=2000`` (the default URL is not
# changed). Do NOT set ``statement_timeout``: DBOS retries a cancelled statement (57014) without limit.
ENQUEUE_MAX_THREADS = 6
_enqueue_slots = threading.BoundedSemaphore(ENQUEUE_MAX_THREADS)
_enqueue_executor: ThreadPoolExecutor | None = None
_enqueue_executor_lock = threading.Lock()


def _executor() -> ThreadPoolExecutor:
    global _enqueue_executor
    with _enqueue_executor_lock:
        if _enqueue_executor is None:
            _enqueue_executor = ThreadPoolExecutor(
                max_workers=ENQUEUE_MAX_THREADS, thread_name_prefix="ic-enqueue"
            )
        return _enqueue_executor


def shutdown_enqueue_executor() -> None:
    """Application shutdown: cancel queued enqueue calls and do not wait for running ones here.

    Known limit: the interpreter's exit handler still joins the executor's worker threads, so a call stalled on a
    DBOS system-database outage holds the process until the orchestrator's stop timeout (SIGKILL) ends it.
    """
    global _enqueue_executor
    with _enqueue_executor_lock:
        executor, _enqueue_executor = _enqueue_executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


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
    deadline_s: float | None = None,
) -> bool:
    """Hand the registered event to the workflow port (ids, hash and flags only); ``False`` when it failed.

    Idempotent by workflow id on the other side, so a duplicate of a non-terminal event may call it again. After
    a successful enqueue the marker (and, for new events, ``last_event_at``) are written best effort. The wait
    is bounded by ``ENQUEUE_TIMEOUT_S`` and the ``deadline_s`` seconds the request still has (the worker thread
    of a timed-out call finishes on its own; if it did enqueue, the retry of the duplicate is a no-op).
    """
    enqueuer = workflow_port.get_event_enqueuer()
    timeout = ENQUEUE_TIMEOUT_S
    if deadline_s is not None:
        timeout = min(timeout, max(deadline_s - ENQUEUE_MARGIN_S, 0.1))
    call = partial(
        enqueuer,
        event_id=event_id,
        channel_id=channel_id,
        event_key_hash=event_key_hash,
        partition_key=None if notice else partition_key,
        notice=notice,
    )

    try:
        if not _enqueue_slots.acquire(blocking=False):
            raise workflow_port.ProcessingUnavailableError
        try:
            submitted = _executor().submit(call)
        except BaseException:
            _enqueue_slots.release()
            raise
        # The slot is released exactly once, when the call finishes or when the queued job is cancelled.
        submitted.add_done_callback(lambda _f: _enqueue_slots.release())
        await asyncio.wait_for(asyncio.wrap_future(submitted), timeout)
    except Exception as exc:  # noqa: BLE001 - the row stays queued without enqueued_at
        logger.warning(
            "Input channel enqueue failed: %s",
            type(exc).__name__,
            extra={"event_id": event_id, "channel_id": channel_id},
        )
        return False
    await run_in_threadpool(
        _after_enqueue, db, event_id, channel_id, touch_last_event, now
    )
    return True
