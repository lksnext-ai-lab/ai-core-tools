"""Shared pieces of the maintenance phases: batch limits, one-transaction-per-batch helper, detached DBOS calls.

No DBOS import. See ``maintenance_workflows`` for why the DBOS calls of the sweep run detached.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

from db.database import SessionLocal
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import utcnow
from services.input_channels.maintenance_report import MaintenanceReport
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

T = TypeVar("T")

BATCH = 1000
MAX_BATCHES = 20  # per phase and run: a backlog drains over several runs, one run never lasts for ever
LOCK_TIMEOUT = "2s"


def write_time(now: datetime) -> datetime:
    """Timestamp of a write: never earlier than the real clock (``now`` is the SCHEDULED time of the run, which a
    delayed run can leave behind the moment the rows are really changed)."""
    return max(now, utcnow())


def transaction(work: Callable[[Session], T]) -> T:
    """Run ``work`` in ONE transaction on its own session (bounded lock waits); commit, or roll back and re-raise."""
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db, LOCK_TIMEOUT)
        value = work(db)
        db.commit()
        return value
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


async def drain(batch: Callable[[Session], int], report: MaintenanceReport, phase: str) -> int:
    """Run ``batch`` (one transaction each) until one returns less than a full batch; the rows handled. A phase
    that used all ``MAX_BATCHES`` is recorded in ``report.truncated_phases`` (the backlog continues next run)."""
    total = 0
    for _ in range(MAX_BATCHES):
        done = await run_in_threadpool(transaction, batch)
        total += done
        if done < BATCH:
            return total
    report.truncate(phase)
    return total


def call_detached(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Call ``fn`` in an empty ``contextvars`` context (outside any DBOS workflow/step context)."""
    return contextvars.Context().run(lambda: fn(*args, **kwargs))


async def run_detached(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """:func:`call_detached` on a worker thread (the sync DBOS API refuses to run on a running event loop)."""
    return await run_in_threadpool(call_detached, fn, *args, **kwargs)
