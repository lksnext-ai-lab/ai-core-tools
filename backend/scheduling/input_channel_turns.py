"""DBOS queues, steps and workflows of the input channels (AD-7, AD-8, AD-9).

Stable names (DBOS persists them; renaming any of them breaks the recovery of in-flight events after a deploy,
pinned by ``tests/unit/scheduling/test_input_channel_turns_dbos_contract.py``):

========================= ===================================================================================
Turn queue                ``input-channel-turns`` (partitioned by conversation, ``partition_concurrency=1``)
Notice queue              ``input-channel-notices``
Maintenance queue/schedule ``input-channel-maintenance`` (cron ``* * * * *`` UTC)
Workflows                 ``input_channel_turn_workflow(event_id)``, ``input_channel_notice_workflow(event_id)``,
                          ``input_channel_maintenance(scheduled_time, context)``
Steps                     ``ic_begin_event_step``, ``ic_run_agent_step``, ``ic_send_reply_part_step``,
                          ``ic_finish_event_step``
Workflow id               ``input-channel-event-{channel_id}-{event_key_hash}``
========================= ===================================================================================

The workflow body lives in ``services.input_channels.turn_flow`` (no DBOS there); this module only registers it.
Arguments and results are ids, ints, enums and codes: never message text, names, tokens, ``serviceUrl`` or external
ids (AC-44). The module must be imported BEFORE ``DBOS.launch()`` so a recovered workflow finds its functions.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from services.input_channels import turn_budget, turn_flow
from services.input_channels.maintenance import run_maintenance
from services.input_channels.maintenance_common import run_detached
from services.input_channels.maintenance_workflows import (
    FINAL_STATUSES,
    WorkflowOps,
    WorkflowState,
)
from services.input_channels.reply_sender import (
    RetryableReplyError,
    exhausted_error_code,
    send_part,
)
from services.input_channels.runtime_errors import (
    FixedMessageError,
    TurnStepError,
    TurnStorageError,
    step_safe,
)
from services.input_channels.step_results import (
    AgentTurnResult,
    BeginOutcome,
    PartResult,
    ReplyOutcome,
)
from services.input_channels.turn_flow import TurnSteps
from services.input_channels.turn_processor import (
    begin_event,
    fail_unstarted_event,
    finish_event,
    run_agent_for_event,
)
from services.input_channels.workflow_port import WORKFLOW_ID_PREFIX, workflow_id_for
from utils.input_channels_config import get_input_channels_config
from utils.logger import get_logger

logger = get_logger(__name__)

try:
    from dbos import DBOS, SetEnqueueOptions, SetWorkflowID, SetWorkflowTimeout
    from dbos import error as dbos_error

    DBOSMaxStepRetriesExceeded = dbos_error.DBOSMaxStepRetriesExceeded
except (
    ImportError
):  # Keeps unit tests and local tooling usable before dependencies are installed.
    DBOS = None
    SetEnqueueOptions = None
    SetWorkflowID = None
    SetWorkflowTimeout = None
    DBOSMaxStepRetriesExceeded = None

# The id format lives in services (``workflow_port``, used by ``turn_processor``); re-exported here for the contract.
__all__ = [
    "MAINTENANCE_QUEUE",
    "MAINTENANCE_SCHEDULE",
    "NOTICE_QUEUE",
    "TURN_QUEUE",
    "WORKFLOW_ID_PREFIX",
    "default_workflow_ops",
    "enqueue_event",
    "ic_begin_event_step",
    "ic_finish_event_step",
    "ic_run_agent_step",
    "ic_send_reply_part_step",
    "input_channel_maintenance",
    "input_channel_notice_workflow",
    "input_channel_turn_workflow",
    "register_input_channel_queues",
    "workflow_id_for",
]

TURN_QUEUE = "input-channel-turns"
NOTICE_QUEUE = "input-channel-notices"
MAINTENANCE_QUEUE = "input-channel-maintenance"
MAINTENANCE_SCHEDULE = "input-channel-maintenance"
# Dequeue latency of a turn is up to one polling interval (DBOS default 1 s); notices poll every 2 s (cosmetic, not latency-sensitive).
TURN_POLLING_INTERVAL_SECONDS = 0.5
NOTICE_POLLING_INTERVAL_SECONDS = 2.0
MAINTENANCE_POLLING_INTERVAL_SECONDS = 5.0
# Attempts of the begin and finish steps on transient database trouble (nothing was written).
STORAGE_STEP_MAX_ATTEMPTS = 3
# Time the workflow may take beyond waiting for and holding the conversation (begin, finish, DBOS bookkeeping).
WORKFLOW_TIMEOUT_MARGIN_SECONDS = 60.0


def _current_workflow_id() -> str:
    """The running workflow's id; a missing one is a fixed-message error (never a default)."""
    workflow_id = DBOS.workflow_id
    if not workflow_id:
        raise TurnStepError("WORKFLOW_ID_MISSING")
    return workflow_id


def workflow_timeout_seconds() -> float:
    """DBOS timeout of one event workflow: wait for the conversation + hold it (each at most ``turn_holder_budget``)."""
    return (
        2 * turn_budget.turn_holder_budget(get_input_channels_config())
        + WORKFLOW_TIMEOUT_MARGIN_SECONDS
    )


# DBOS retention (maintenance phase f): the workflow ids this feature creates (events; the schedule's runs). No queue
# filter: DBOS clears ``queue_name`` when it cancels or dead-letters a workflow, so those rows would never be deleted.
RETENTION_ID_PREFIXES = [f"{WORKFLOW_ID_PREFIX}-", f"sched-{MAINTENANCE_SCHEDULE}-"]


def _lookup_states(workflow_ids: list[str]) -> dict[str, WorkflowState]:
    """DBOS status, deadline, creation time and version of each workflow that exists (no inputs, no outputs are
    loaded; every application version is visible). Sync, public API."""
    rows = DBOS.list_workflows(workflow_ids=workflow_ids, load_input=False, load_output=False)
    return {
        r.workflow_id: WorkflowState(r.status, r.workflow_deadline_epoch_ms, r.created_at, r.app_version) for r in rows
    }


def _delete_finished_before(before: datetime, limit: int) -> int:
    """Delete up to ``limit`` input channel workflows (and, by cascade, their steps) finished before ``before``, in
    any final status: ``DBOS.list_workflows`` (id prefixes, final statuses, ``completed_before``) +
    ``DBOS.delete_workflows``."""
    rows = DBOS.list_workflows(
        workflow_id_prefix=RETENTION_ID_PREFIXES,
        status=sorted(FINAL_STATUSES),
        completed_before=before.isoformat(),
        limit=limit,
        load_input=False,
        load_output=False,
    )
    ids = [r.workflow_id for r in rows]
    if ids:
        DBOS.delete_workflows(ids)
    return len(ids)


def default_workflow_ops() -> WorkflowOps:
    """The DBOS operations of the maintenance sweep. Every call runs detached from the sweep's own workflow
    context (see ``maintenance_workflows``), on a worker thread (the sync DBOS API refuses a running loop)."""
    if DBOS is None:
        raise RuntimeError("DBOS input channel processing is not available")

    async def lookup(workflow_ids):
        return await run_detached(_lookup_states, list(workflow_ids))

    async def cancel(workflow_id: str) -> None:
        await run_detached(DBOS.cancel_workflow, workflow_id)

    async def retention(before: datetime, limit: int) -> int:
        return await run_detached(_delete_finished_before, before, limit)

    return WorkflowOps(lookup, cancel, retention)


def enqueue_event(
    *,
    event_id: int,
    channel_id: int,
    event_key_hash: str,
    partition_key: str | None,
    notice: bool,
) -> str:
    """Queue the workflow of one registered event and return its workflow id (idempotent by that id).

    DBOS returns the existing workflow, in any state, when the id exists, so a duplicate delivery or a retried
    enqueue never creates a second execution. A turn needs the conversation's ``partition_key`` (a hash); a notice
    goes to its own unpartitioned queue.

    Raises:
        RuntimeError: DBOS is not installed, or a turn without partition key (fixed messages).
    """
    if DBOS is None:
        raise RuntimeError("DBOS input channel processing is not available")
    workflow_id = workflow_id_for(channel_id, event_key_hash)
    with SetWorkflowID(workflow_id), SetWorkflowTimeout(workflow_timeout_seconds()):
        if notice:
            DBOS.enqueue_workflow(NOTICE_QUEUE, input_channel_notice_workflow, event_id)
        else:
            if not partition_key:
                raise RuntimeError("input channel turn needs a partition key")
            with SetEnqueueOptions(queue_partition_key=partition_key):
                DBOS.enqueue_workflow(TURN_QUEUE, input_channel_turn_workflow, event_id)
    return workflow_id


async def register_input_channel_queues() -> None:
    """Register the three queues (``worker_concurrency`` = ``INPUT_CHANNELS_MAX_CONCURRENT_TURNS``, per process,
    which is also the size of the conversation guard's pool) and apply/resume the maintenance schedule.

    DBOS persists the queue configuration: changing ``INPUT_CHANNELS_MAX_CONCURRENT_TURNS`` needs a restart.
    """
    # DBOS persists the queue configuration: INPUT_CHANNELS_MAX_CONCURRENT_TURNS must be the same on every replica
    # (and a change needs a restart).
    cfg = get_input_channels_config()
    await DBOS.register_queue_async(
        TURN_QUEUE,
        partition_concurrency=1,
        worker_concurrency=cfg.max_concurrent_turns,
        polling_interval_sec=TURN_POLLING_INTERVAL_SECONDS,
    )
    await DBOS.register_queue_async(
        NOTICE_QUEUE,
        worker_concurrency=cfg.max_concurrent_turns,
        polling_interval_sec=NOTICE_POLLING_INTERVAL_SECONDS,
    )
    await DBOS.register_queue_async(
        MAINTENANCE_QUEUE,
        # NOT global_concurrency: DBOS counts the PENDING rows of EVERY application_version against it, so one run
        # stranded by a crash or a version change would block all maintenance for ever. Concurrent sweeps (two
        # replicas) are safe by construction (SKIP LOCKED + CAS writes), so one per process is enough.
        worker_concurrency=1,
        polling_interval_sec=MAINTENANCE_POLLING_INTERVAL_SECONDS,
    )
    await DBOS.apply_schedules_async(
        [
            {
                "schedule_name": MAINTENANCE_SCHEDULE,
                "workflow_fn": input_channel_maintenance,
                "schedule": "* * * * *",
                "cron_timezone": "UTC",
                "context": None,
                "queue_name": MAINTENANCE_QUEUE,
            }
        ]
    )
    await asyncio.to_thread(DBOS.resume_schedule, MAINTENANCE_SCHEDULE)


async def _send_part(event_id: int, part_index: int) -> PartResult:
    """The send step; when DBOS runs out of attempts, the retryable error becomes a ``failed`` part result."""
    try:
        return await ic_send_reply_part_step(event_id, part_index)
    except DBOSMaxStepRetriesExceeded as exc:
        last = exc.errors[-1] if exc.errors else None
        if isinstance(last, RetryableReplyError):
            return PartResult(
                ReplyOutcome.FAILED, exhausted_error_code(last.error_code)
            )
        raise TurnStorageError from None  # database trouble that outlasted the attempts: no provider code


def _exhausted_as_typed(exc: Exception) -> FixedMessageError:
    """The typed error behind ``DBOSMaxStepRetriesExceeded`` (begin/finish): the last fixed-message error, else a
    plain ``TurnStorageError`` (never a message of the original)."""
    last = exc.errors[-1] if getattr(exc, "errors", None) else None
    return last if isinstance(last, FixedMessageError) else TurnStorageError()


async def _begin_step(event_id: int) -> BeginOutcome:
    try:
        return await ic_begin_event_step(event_id)
    except DBOSMaxStepRetriesExceeded as exc:
        error = _exhausted_as_typed(exc)
    raise error


async def _finish_step(event_id: int, status: str, error_code: str | None) -> None:
    try:
        await ic_finish_event_step(event_id, status, error_code)
    except DBOSMaxStepRetriesExceeded as exc:
        error = _exhausted_as_typed(exc)
    else:
        return
    raise error


async def _fail_unstarted(event_id: int, error_code: str) -> bool:
    return await fail_unstarted_event(event_id, error_code, _current_workflow_id())


def _is_last_attempt() -> bool:
    status = DBOS.step_status
    if status is None or status.current_attempt is None or status.max_attempts is None:
        return False
    return status.current_attempt >= status.max_attempts - 1


if DBOS is not None:

    @DBOS.step(
        retries_allowed=True,
        max_attempts=STORAGE_STEP_MAX_ATTEMPTS,
        interval_seconds=turn_budget.STEP_RETRY_INTERVAL_SECONDS,
        backoff_rate=turn_budget.STEP_RETRY_BACKOFF_RATE,
        should_retry=turn_flow.retry_storage,
    )
    @step_safe
    async def ic_begin_event_step(event_id: int) -> BeginOutcome:
        return await begin_event(event_id, _current_workflow_id())

    @DBOS.step(retries_allowed=False)
    @step_safe
    async def ic_run_agent_step(event_id: int) -> AgentTurnResult:
        # Never retried: a retry would run (and bill) the agent again. Preparation retries itself before the agent.
        return await run_agent_for_event(event_id)

    @DBOS.step(
        retries_allowed=True,
        # Read at import and persisted by DBOS with the step: changing INPUT_CHANNELS_REPLY_MAX_ATTEMPTS needs a restart.
        max_attempts=get_input_channels_config().reply_max_attempts,
        interval_seconds=turn_budget.STEP_RETRY_INTERVAL_SECONDS,
        backoff_rate=turn_budget.STEP_RETRY_BACKOFF_RATE,
        should_retry=turn_flow.retry_send,
    )
    @step_safe
    async def ic_send_reply_part_step(event_id: int, part_index: int) -> PartResult:
        # On the last attempt nothing will retry after a Retry-After wait, so it is skipped.
        return await send_part(event_id, part_index, wait=not _is_last_attempt())

    @DBOS.step(
        retries_allowed=True,
        max_attempts=STORAGE_STEP_MAX_ATTEMPTS,
        interval_seconds=turn_budget.STEP_RETRY_INTERVAL_SECONDS,
        backoff_rate=turn_budget.STEP_RETRY_BACKOFF_RATE,
        should_retry=turn_flow.retry_storage,
    )
    @step_safe
    async def ic_finish_event_step(
        event_id: int, status: str, error_code: str | None
    ) -> None:
        await finish_event(event_id, status, error_code)

    @DBOS.workflow(max_recovery_attempts=3)
    async def input_channel_turn_workflow(event_id: int) -> None:
        wait_s = turn_budget.turn_holder_budget(get_input_channels_config())
        await turn_flow.run_turn(
            event_id, _steps(), wait_s=wait_s, workflow_id=_current_workflow_id()
        )

    @DBOS.workflow(max_recovery_attempts=3)
    async def input_channel_notice_workflow(event_id: int) -> None:
        await turn_flow.run_notice(event_id, _steps(), workflow_id=_current_workflow_id())

    @DBOS.workflow(max_recovery_attempts=1)
    async def input_channel_maintenance(
        scheduled_time: datetime, context: Any = None
    ) -> None:
        await run_maintenance(scheduled_time)

else:

    async def ic_begin_event_step(event_id: int) -> BeginOutcome:
        raise RuntimeError("DBOS is not installed")

    async def ic_run_agent_step(event_id: int) -> AgentTurnResult:
        raise RuntimeError("DBOS is not installed")

    async def ic_send_reply_part_step(event_id: int, part_index: int) -> PartResult:
        raise RuntimeError("DBOS is not installed")

    async def ic_finish_event_step(
        event_id: int, status: str, error_code: str | None
    ) -> None:
        raise RuntimeError("DBOS is not installed")

    async def input_channel_turn_workflow(event_id: int) -> None:
        raise RuntimeError("DBOS is not installed")

    async def input_channel_notice_workflow(event_id: int) -> None:
        raise RuntimeError("DBOS is not installed")

    async def input_channel_maintenance(
        scheduled_time: datetime, context: Any = None
    ) -> None:
        raise RuntimeError("DBOS is not installed")


def _steps() -> TurnSteps:
    return TurnSteps(
        begin=_begin_step,
        run_agent=ic_run_agent_step,
        send=_send_part,
        finish=_finish_step,
        fail_unstarted=_fail_unstarted,
    )
