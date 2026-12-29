"""Maintenance phases that look at the DBOS workflow of an event: (c) lost, (c2) overdue and (d) stuck (AD-7).

No DBOS import: the DBOS side is injected (:class:`WorkflowOps`), the default implementation lives in
``scheduling.input_channel_turns`` (``default_workflow_ops``). Only ids, statuses and counters are handled here:
never message data, never a workflow input or output.

Why the DBOS calls run DETACHED (``maintenance_common.call_detached``): the maintenance runs inside a DBOS
workflow, and a DBOS call made in a workflow's context is recorded as a step of THAT workflow (an enqueue would
create a child). The sweep's calls are not deterministic, so a replay would find a different sequence of steps. An
empty ``contextvars`` context makes them plain calls.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from repositories.input_channel_maintenance_repository import (
    InputChannelMaintenanceRepository as MaintRepo,
)
from repositories.input_channel_maintenance_repository import OpenEventRef
from services.input_channels import error_codes
from services.input_channels.maintenance_common import (
    BATCH,
    MAX_BATCHES,
    transaction,
    write_time,
)
from services.input_channels.maintenance_report import MaintenanceReport
from services.input_channels.workflow_port import workflow_id_for
from starlette.concurrency import run_in_threadpool
from utils.logger import get_logger

logger = get_logger(__name__)

# Final DBOS states: the workflow will never run again (a recovered one is PENDING again, never one of these).
FINAL_STATUSES = frozenset({"SUCCESS", "ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"})
PENDING, ENQUEUED = "PENDING", "ENQUEUED"
LIVE_STATUSES = frozenset({PENDING, ENQUEUED})
# A workflow is only called overdue this long after its deadline: DBOS enforces the deadline itself while it runs the
# workflow, so only a workflow nobody runs gets this far, and a slow-but-live one is never touched.
OVERDUE_MARGIN_S = 600.0


@dataclass(frozen=True)
class WorkflowState:
    """What the sweep needs of a DBOS workflow row (no input, no output)."""

    status: str
    deadline_epoch_ms: int | None = None
    created_at_ms: int | None = None
    app_version: str | None = None  # informational: the version of a workflow never changes how overdue it is


WorkflowStatusLookup = Callable[[Sequence[str]], Awaitable[Mapping[str, WorkflowState]]]
WorkflowCanceller = Callable[[str], Awaitable[None]]
WorkflowRetention = Callable[[datetime, int], Awaitable[int]]


@dataclass(frozen=True)
class WorkflowOps:
    """The DBOS operations of the sweep. ``lookup(ids)`` returns the states of the workflows that exist,
    ``cancel(id)`` cancels one (idempotent), ``retention(before, limit)`` deletes up to ``limit`` finished
    workflows of the input channels completed before ``before`` and returns how many."""

    lookup: WorkflowStatusLookup
    cancel: WorkflowCanceller
    retention: WorkflowRetention


def workflow_overdue(
    state: WorkflowState,
    *,
    received_at: datetime,
    started_at: datetime | None,
    now: datetime,
    timeout_s: float,
    max_queued: int,
    margin_s: float = OVERDUE_MARGIN_S,
) -> bool:
    """True only when a live (PENDING / ENQUEUED) workflow is far past the time it may legitimately take.

    Every clock starts at the workflow's own DBOS ``created_at`` (``received_at`` when DBOS gave none), so a
    workflow the sweep just re-enqueued is never judged by the age of its event.

    * ``PENDING``: DBOS's own deadline when it has one (it is set at dequeue time, so a turn may legitimately
      run until created + queue wait + timeout), else ``(started_at or created) + timeout_s``.
    * ``ENQUEUED``: it may wait behind up to ``max_queued`` earlier turns of its conversation, each ending (or
      being cancelled by DBOS) within ``timeout_s``: ``created + (max_queued + 1) * timeout_s``.
    * any other status: never.

    The ``app_version`` of the workflow is deliberately ignored: during a rolling, canary or blue/green deploy the
    pods of the older version keep running their own turns, and an ENQUEUED row of another version does not count
    against the partition concurrency, so it blocks nothing.

    Always plus ``margin_s``. A workflow within its deadline is never overdue.
    """
    if state.status not in LIVE_STATUSES:
        return False
    created = datetime.fromtimestamp(state.created_at_ms / 1000, UTC) if state.created_at_ms else received_at
    if state.status == PENDING:
        if state.deadline_epoch_ms:
            deadline = datetime.fromtimestamp(state.deadline_epoch_ms / 1000, UTC)
        else:
            deadline = (started_at or created) + timedelta(seconds=timeout_s)
    else:
        deadline = created + timedelta(seconds=(max_queued + 1) * timeout_s)
    return now > deadline + timedelta(seconds=margin_s)


def _open_page(after_id: int) -> list[OpenEventRef]:
    return transaction(lambda db: MaintRepo.open_event_refs(db, BATCH, after_id))


def _fail(ids: list[int], code: str, now: datetime) -> int:
    return transaction(lambda db: MaintRepo.fail_open_events(db, ids, code, write_time(now)))


# Where the next run of (c)/(c2) starts: a run that fills its whole budget resumes after the last page it did, so a
# backlog larger than one run is covered over several runs; a short page wraps it back to 0.
_cursor = 0


def reset_cursor() -> None:
    global _cursor
    _cursor = 0



async def reconcile_workflows(
    now: datetime,
    ops: WorkflowOps,
    *,
    timeout_s: float,
    max_queued: int,
    report: MaintenanceReport,
) -> None:
    """Phases (c) and (c2) over the open events, a page at a time (keyset by id, resuming at the cursor).

    (c) final workflow + open event -> ``failed`` / ``WORKFLOW_LOST`` (also a SUCCESS workflow whose finish step
    ran out of retries). (c2) live workflow far past its deadline -> cancel it in DBOS (this frees its conversation
    partition) and THEN fail the
    event. Right before cancelling, the workflow is looked up again: if it moved on (or is no longer overdue) it is
    left alone. A failed cancel is only counted (the summary line reports it) and leaves the event as it is. A
    workflow DBOS does not know, or one within its deadline, is never touched. Each page's writes are one CAS
    transaction.
    """
    global _cursor
    after_id = _cursor
    for _ in range(MAX_BATCHES):
        refs = await run_in_threadpool(_open_page, after_id)
        if not refs:
            _cursor = 0
            return
        wids = {ref.id: workflow_id_for(ref.input_channel_id, ref.event_key_hash) for ref in refs}
        states = await ops.lookup(list(wids.values()))
        lost: list[int] = []
        overdue: list[int] = []
        for ref in refs:
            state = states.get(wids[ref.id])
            if state is None:
                continue
            if state.status in FINAL_STATUSES:
                lost.append(ref.id)
            elif _is_overdue(state, ref, now, ops, timeout_s, max_queued) and await _cancel_if_still_overdue(
                ops, wids[ref.id], ref, state, now, timeout_s, max_queued, report
            ):
                overdue.append(ref.id)
        if lost:
            report.workflow_lost += await run_in_threadpool(_fail, lost, error_codes.WORKFLOW_LOST, now)
        if overdue:
            report.workflow_overdue_cancelled += await run_in_threadpool(
                _fail, overdue, error_codes.WORKFLOW_LOST, now
            )
        after_id = _cursor = refs[-1].id
        if len(refs) < BATCH:
            _cursor = 0
            return
    report.truncate("workflows")


def _is_overdue(
    state: WorkflowState, ref: OpenEventRef, now: datetime, ops: WorkflowOps, timeout_s: float, max_queued: int
) -> bool:
    return workflow_overdue(
        state,
        received_at=ref.received_at,
        started_at=ref.started_at,
        now=now,
        timeout_s=timeout_s,
        max_queued=max_queued,
    )


async def _cancel_if_still_overdue(
    ops: WorkflowOps,
    workflow_id: str,
    ref: OpenEventRef,
    seen: WorkflowState,
    now: datetime,
    timeout_s: float,
    max_queued: int,
    report: MaintenanceReport,
) -> bool:
    """Re-read the workflow, and cancel it only if it is still in the state that was judged overdue."""
    try:
        fresh = (await ops.lookup([workflow_id])).get(workflow_id)
        if fresh is None or fresh.status != seen.status or not _is_overdue(
            fresh, ref, now, ops, timeout_s, max_queued
        ):
            return False
        await ops.cancel(workflow_id)
    except Exception as exc:  # noqa: BLE001 - class name only, in the run's summary
        report.workflow_cancel_failed += 1
        logger.debug("Input channel maintenance cancel failed: %s", type(exc).__name__)
        return False
    return True


async def _cancel_live(ops: WorkflowOps, refs: list[OpenEventRef], report: MaintenanceReport) -> None:
    """Cancel the PENDING / ENQUEUED workflows of ``refs`` (a stuck event must not keep its partition blocked).
    A DBOS outage only counts a failure: the privacy purge of the event never waits for DBOS."""
    wids = [workflow_id_for(ref.input_channel_id, ref.event_key_hash) for ref in refs]
    try:
        states = await ops.lookup(wids)
    except Exception as exc:  # noqa: BLE001
        report.workflow_cancel_failed += 1
        logger.debug("Input channel maintenance lookup failed: %s", type(exc).__name__)
        return
    for workflow_id, state in states.items():
        if state.status not in LIVE_STATUSES:
            continue
        try:
            await ops.cancel(workflow_id)
        except Exception as exc:  # noqa: BLE001
            report.workflow_cancel_failed += 1
            logger.debug("Input channel maintenance cancel failed: %s", type(exc).__name__)


async def fail_stuck(
    now: datetime, stuck_hours: float, ops: WorkflowOps | None, report: MaintenanceReport
) -> None:
    """(d) Open events received more than ``stuck_hours`` ago become ``failed`` / ``STUCK_EVENT`` (payload NULL).

    Their DBOS workflows are cancelled first when still PENDING / ENQUEUED (``ops`` is ``None`` when DBOS is not
    available: the events are failed all the same, AC-47)."""
    older_than = now - timedelta(hours=stuck_hours)
    for _ in range(MAX_BATCHES):
        refs = await run_in_threadpool(transaction, lambda db: MaintRepo.stuck_refs(db, older_than, BATCH))
        if not refs:
            return
        if ops is not None:
            await _cancel_live(ops, refs, report)
        failed = await run_in_threadpool(_fail, [r.id for r in refs], error_codes.STUCK_EVENT, now)
        report.stuck_failed += failed
        if len(refs) < BATCH or failed == 0:
            return
    report.truncate("stuck")
