"""Database-side phases of the maintenance sweep (AD-7): (a) kill switch, (b) re-enqueue, (e) retention.

Every batch is ONE short transaction on its own session, a compare-and-set (conditional ``UPDATE``/``DELETE``,
``SKIP LOCKED`` selection where rows are locked at all), at most ``BATCH`` rows, at most ``MAX_BATCHES`` batches per
phase and run. Counters only: nothing of an event is read into a log.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from functools import partial

from models.input_channel_runtime import ACTION_NOTICE
from repositories.input_channel_maintenance_repository import (
    InputChannelMaintenanceRepository as MaintRepo,
)
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import ingest_effects
from services.input_channels.maintenance_common import (
    BATCH,
    MAX_BATCHES,
    drain,
    transaction,
    write_time,
)
from services.input_channels.maintenance_report import MaintenanceReport
from services.input_channels.system_messages import SystemMessageKey
from services.input_channels.workflow_port import EventEnqueuer
from starlette.concurrency import run_in_threadpool
from utils.logger import get_logger

logger = get_logger(__name__)

# (b) An event registered but not yet marked enqueued is left alone this long: the webhook is still enqueueing it.
UNENQUEUED_GRACE = timedelta(seconds=60)
# (b) Marks are written in small chunks, each one a short CAS transaction (never held across an enqueue).
MARK_CHUNK = 50
# (b) Wall-clock budget of the whole phase: each enqueue may take up to ENQUEUE_TIMEOUT_S, so a large backlog must
# not keep the sweep (and its partition-less DBOS slot) busy for minutes. Left over rows wait for the next run.
REENQUEUE_BUDGET_S = 40.0
# (e) Events discarded because their sender was rate limited carry no value once the platform's retry window has
# passed. That window is the lifetime of the platform's bearer token plus clock skew (Entra tokens live 60-90 min,
# plus the 300 s leeway of the verifier), because a retried delivery of the same activity must still hit its dedupe
# row: the purge therefore waits 2 hours. Deleting a row also forgets its dedupe key, harmless after that window.
RATE_LIMITED_RETENTION = timedelta(hours=2)


# ---------------------------------------------------------------------------------------------------- (a)


async def cancel_queued(now: datetime, report: MaintenanceReport) -> None:
    """(a) The kill switch is off: every queued event becomes ``cancelled`` (text cleared, nothing is answered)."""
    report.cancelled_kill_switch = await drain(
        lambda db: MaintRepo.cancel_queued_batch(db, write_time(now), BATCH), report, "kill_switch"
    )


# ---------------------------------------------------------------------------------------------------- (b)


def _unenqueued(now: datetime) -> list:
    """Candidates, read WITHOUT row locks: nothing is held while DBOS is called."""
    return transaction(lambda db: Repo.queued_without_enqueue(db, now - UNENQUEUED_GRACE, BATCH))


def _mark(ids: list[int], now: datetime) -> int:
    """One CAS statement (``enqueued_at IS NULL``, SKIP LOCKED); counts the ones this run marked."""
    stamp = write_time(now)
    return transaction(lambda db: MaintRepo.mark_enqueued_batch(db, ids, stamp))


async def reenqueue_unenqueued(now: datetime, enqueuer: EventEnqueuer, report: MaintenanceReport) -> None:
    """(b) Queued events never marked enqueued for over 60 s are enqueued again, then marked.

    No lock is held while enqueueing: a re-enqueued turn can be dequeued and started at once. Each enqueue goes
    through the webhook's bounded path (own daemon thread, slot semaphore, ``ENQUEUE_TIMEOUT_S``), is idempotent by
    workflow id (a concurrent sweep doing the same is harmless: only the CAS that sets ``enqueued_at`` counts) and
    the FIRST failure or timeout stops the phase (DBOS is probably down or stalled). Rows already enqueued keep
    their marker. The phase also stops after ``REENQUEUE_BUDGET_S`` of wall clock (recorded as truncated).
    """
    deadline = time.monotonic() + REENQUEUE_BUDGET_S
    for _ in range(MAX_BATCHES):
        rows = await run_in_threadpool(_unenqueued, now)
        if not rows:
            return
        done: list[int] = []
        stopped = False
        out_of_time = False
        for row in rows:
            if time.monotonic() >= deadline:
                out_of_time = True
                break
            is_notice = row.action == ACTION_NOTICE
            call = partial(
                enqueuer,
                event_id=row.id,
                channel_id=row.input_channel_id,
                event_key_hash=row.event_key_hash,
                partition_key=None if is_notice else row.partition_key,
                notice=is_notice,
            )
            try:
                await ingest_effects.run_bounded(call, ingest_effects.ENQUEUE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - class name only
                report.reenqueue_failed += 1
                logger.warning("Input channel maintenance enqueue failed: %s", type(exc).__name__)
                stopped = True
                break
            done.append(row.id)
            if len(done) >= MARK_CHUNK:
                report.reenqueued += await run_in_threadpool(_mark, done, now)
                done = []
        if done:
            report.reenqueued += await run_in_threadpool(_mark, done, now)
        if out_of_time:
            break
        if stopped or len(rows) < BATCH:
            return
    report.truncate("reenqueue")


# ---------------------------------------------------------------------------------------------------- (e)


async def purge_finished(now: datetime, retention_days: int, report: MaintenanceReport) -> None:
    """(e) Delete terminal events finished before the retention, and the ``discarded`` rows of rate-limited
    senders after ``RATE_LIMITED_RETENTION``."""
    cutoff = now - timedelta(days=retention_days)
    quick = now - RATE_LIMITED_RETENTION
    report.events_deleted = await drain(
        lambda db: Repo.delete_terminal_before(db, cutoff, BATCH), report, "retention"
    )
    report.rate_limited_deleted = await drain(
        lambda db: MaintRepo.delete_discarded_notices_before(db, SystemMessageKey.RATE_LIMITED.value, quick, BATCH),
        report,
        "retention",
    )


