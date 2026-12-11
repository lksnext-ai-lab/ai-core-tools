"""Scheduled maintenance of the input channel runtime (AD-7): the sweep behind ``input_channel_maintenance``.

``scheduling.input_channel_turns.input_channel_maintenance`` runs :func:`run_maintenance` every minute (one run at a
time per process, ``worker_concurrency=1``; concurrent runs are safe, see below). Phases, in order, each with its own ``try/except`` (a failing phase logs its class
name and the others still run), every write a compare-and-set in batches of 1000, one transaction per batch:

(a) kill switch off: ``queued`` events -> ``cancelled`` (text cleared);
(b) ``queued`` events without ``enqueued_at`` for over 60 s: enqueued again (idempotent by workflow id) and marked;
(c) open events whose DBOS workflow is final -> ``failed`` / ``WORKFLOW_LOST``;
(c2) open events whose workflow is PENDING/ENQUEUED far past its deadline: the workflow is cancelled in DBOS (frees
    the conversation partition, covers workflows stranded by an ``application_version`` change) and the event is
    ``failed`` / ``WORKFLOW_LOST``; never touches a workflow within its deadline;
(d) open events received more than ``INPUT_CHANNELS_STUCK_EVENT_HOURS`` ago (never less than the longest a workflow
    may legitimately wait, see ``stuck_floor_hours``) -> their PENDING/ENQUEUED workflow is cancelled, then
    ``failed`` / ``STUCK_EVENT``, payload NULL;
(e) terminal events finished before ``INPUT_CHANNELS_EVENT_RETENTION_DAYS`` are deleted (and, after one hour, the
    ``discarded`` rows of rate-limited senders);
(f) DBOS rows of workflows of the input channels (event and maintenance ids) completed before the retention are
    deleted, once an hour (minute 0 of the scheduled time).

Concurrent runs (two replicas, a retry) never duplicate an effect: selections are ``FOR UPDATE SKIP LOCKED`` and
writes are conditional on the status they expect, so a row is handled by exactly one run and counted once. The sweep
never answers in a conversation. Only counters are reported and logged.
"""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from services.input_channels import maintenance_phases as phases
from services.input_channels import workflow_port
from services.input_channels.maintenance_common import BATCH, MAX_BATCHES
from services.input_channels.maintenance_report import MaintenanceReport
from services.input_channels.maintenance_workflows import (
    OVERDUE_MARGIN_S,
    WorkflowOps,
    fail_stuck,
    reconcile_workflows,
)
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config
from utils.logger import get_logger

logger = get_logger(__name__)

__all__ = ["MaintenanceReport", "run_maintenance", "stuck_floor_hours"]

_warned_stuck_floor = False


def _default_ops() -> WorkflowOps:
    from scheduling.input_channel_turns import default_workflow_ops

    return default_workflow_ops()


def _default_timeout_s() -> float:
    from scheduling.input_channel_turns import workflow_timeout_seconds

    return workflow_timeout_seconds()


def stuck_floor_hours(cfg: InputChannelsConfig, timeout_s: float) -> float:
    """``INPUT_CHANNELS_STUCK_EVENT_HOURS``, raised to the longest a healthy event can stay open.

    An event may wait behind ``max_queued`` earlier turns and then run, each bounded by the workflow timeout, and
    phase (c2) only judges a workflow after that plus ``OVERDUE_MARGIN_S``: a smaller stuck limit would fail (and
    cancel) healthy events. The clamp is logged once per process (only the variable's name).
    """
    global _warned_stuck_floor
    floor_s = (cfg.max_queued_per_conversation + 1) * timeout_s + OVERDUE_MARGIN_S
    if cfg.stuck_event_hours * 3600 > floor_s:
        return float(cfg.stuck_event_hours)
    if not _warned_stuck_floor:
        _warned_stuck_floor = True
        logger.warning("INPUT_CHANNELS_STUCK_EVENT_HOURS is below the longest a healthy event can wait: raised")
    return float(math.ceil(floor_s / 3600))


async def _phase(report: MaintenanceReport, name: str, work: Callable[[], Awaitable[None]]) -> None:
    try:
        await work()
    except Exception as exc:  # noqa: BLE001 - one failing phase never stops the others; class name only
        report.failed_phases.append(name)
        logger.warning("Input channel maintenance phase %s failed: %s", name, type(exc).__name__)


async def run_maintenance(
    now: datetime,
    *,
    cfg: InputChannelsConfig | None = None,
    enqueuer: workflow_port.EventEnqueuer | None = None,
    workflow_ops: WorkflowOps | None = None,
    workflow_timeout_s: float | None = None,
) -> MaintenanceReport:
    """Run one maintenance pass at ``now`` and return its counters.

    Args:
        now: Timezone-aware scheduled instant the cutoffs are computed from (rows are written with the real clock
            when it is later).
        cfg: Configuration (default: the process-wide one).
        enqueuer: Event enqueuer of phase (b) (default: ``workflow_port.get_event_enqueuer()``).
        workflow_ops: DBOS lookup / cancel / retention (default: the DBOS implementation of
            ``scheduling.input_channel_turns``, resolved by each phase that needs it so that a missing DBOS only
            fails those phases). Phase (d) works without it.
        workflow_timeout_s: DBOS timeout of one event workflow (default: ``workflow_timeout_seconds()``).
    """
    started = time.monotonic()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    cfg = cfg or get_input_channels_config()
    report = MaintenanceReport()

    def resolve_ops() -> WorkflowOps:
        return workflow_ops or _default_ops()  # lazily, per phase that needs it

    timeout_s = workflow_timeout_s if workflow_timeout_s is not None else _default_timeout_s()

    async def kill_switch() -> None:
        if not cfg.enabled:
            await phases.cancel_queued(now, report)

    async def reenqueue() -> None:
        await phases.reenqueue_unenqueued(now, enqueuer or workflow_port.get_event_enqueuer(), report)

    async def reconcile() -> None:
        await reconcile_workflows(
            now, resolve_ops(), timeout_s=timeout_s, max_queued=cfg.max_queued_per_conversation, report=report
        )

    async def stuck() -> None:
        try:
            ops: WorkflowOps | None = resolve_ops()
        except Exception:  # noqa: BLE001 - no DBOS: the events are still failed and their text removed
            ops = None
        await fail_stuck(now, stuck_floor_hours(cfg, timeout_s), ops, report)

    async def purge() -> None:
        await phases.purge_finished(now, cfg.event_retention_days, report)

    async def dbos_retention() -> None:
        if now.minute != 0:  # hourly: listing DBOS rows by prefix is the most expensive query of the sweep
            return
        cutoff = now - timedelta(days=cfg.event_retention_days)
        ops = resolve_ops()
        for _ in range(MAX_BATCHES):
            deleted = await ops.retention(cutoff, BATCH)
            report.dbos_workflows_deleted += deleted
            if deleted < BATCH:
                return
        report.truncate("dbos_retention")

    await _phase(report, "kill_switch", kill_switch)
    await _phase(report, "reenqueue", reenqueue)
    await _phase(report, "workflows", reconcile)
    await _phase(report, "stuck", stuck)
    await _phase(report, "retention", purge)
    await _phase(report, "dbos_retention", dbos_retention)

    report.duration_ms = round((time.monotonic() - started) * 1000, 1)
    fields = report.as_fields()
    message = "input_channel.maintenance " + " ".join(f"{k}={v}" for k, v in fields.items())
    (logger.warning if report.needs_attention else logger.info)(message, extra=fields)
    return report
