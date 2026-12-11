"""Step functions of an input channel turn and notice (AD-7, AD-9), independent of DBOS.

Workflow order (step_019 wires it): ``begin_event`` -> [guard: ``run_agent_for_event`` -> ``reply_sender.send_part``
per part] -> ``finish_event`` with the status of :func:`final_status_for`.

Contract of every async function: takes ids/codes only, returns only enums/ints/str codes, opens its own session
and closes it in ``finally``, is reentrant (a recovered execution may call it again), never calls ``asyncio.run``.
Loop-bound resources (the checkpointer) are used only on the calling loop; synchronous database work runs in the
threadpool. Nothing of the message, names, tokens, ``serviceUrl`` or external ids reaches a log, a return value or
an exception. ``RuntimeBusyError`` (lock timeout / deadlock, nothing written) and ``GuardUnavailableError`` are
retryable and propagate.

Event end states: see :func:`final_status_for`. ``run_agent_for_event`` returning 0 means "nothing to send": the
event is gone, or it already ended the event itself (cancelled, or failed with ``CONFIG_INVALID``).
"""

from __future__ import annotations

import asyncio
import time

from db.database import SessionLocal
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from repositories.input_channel_runtime_repository import utcnow
from services.input_channels import (
    agent_turn,
    error_codes,
    observability,
    orphan_cleanup,
    turn_budget,
)
from services.input_channels import event_registry as registry
from services.input_channels import event_states as states
from services.input_channels.hashing import short_hash
from services.input_channels.runtime_errors import (
    RuntimeBusyError,
    TurnStorageError,
    storage_safe,
)
from services.input_channels.step_results import (
    AgentTurnResult,
    BeginAction,
    BeginOutcome,
    PartResult,
    ReplyOutcome,
)
from services.input_channels.system_messages import SystemMessageKey
from services.input_channels.turn_context import (
    ChannelConfigUnreadable,
    load_channel_runtime,
)
from services.input_channels.typing_indicator import start_typing, stop_typing
from services.input_channels.workflow_port import workflow_id_for
from starlette.concurrency import run_in_threadpool
from utils.logger import get_logger

logger = get_logger(__name__)

_STOP = BeginOutcome(BeginAction.STOP)
_GONE = AgentTurnResult(0)
_DISCARDED_NOTICES = frozenset(
    {SystemMessageKey.BUSY.value, SystemMessageKey.RATE_LIMITED.value}
)


def final_status_for(
    parts: list[PartResult],
    begin: BeginOutcome,
    turn: AgentTurnResult | None,
) -> tuple[str, str | None]:
    """Terminal status and error code of an event from the step results (pure, the one source of truth).

    ``parts`` are what ``send_part`` returned, in order; ``begin`` is what ``begin_event`` returned; ``turn`` is the
    ``run_agent_for_event`` result (``None`` for a notice). Precedence: ``cancelled`` > ``unknown`` (code
    ``TIMEOUT_AFTER_SEND``) > the first failed part (``failed`` with its code) > all accepted. When all parts were
    accepted: a notice of ``BUSY`` / ``RATE_LIMITED`` ends ``discarded``, any other notice ``replied``; a turn whose
    agent failed (the user got a system message) ends ``failed`` with that code, otherwise ``replied``. No parts:
    ``failed`` when the turn carries an error code (agent failure, or an event the step ended as refused), else
    ``cancelled`` (nothing was delivered).
    """
    agent_error_code = turn.error_code if turn is not None else None
    if not parts:
        return (
            (states.FAILED, agent_error_code)
            if agent_error_code
            else (states.CANCELLED, None)
        )
    outcomes = [result.outcome for result in parts]
    if ReplyOutcome.CANCELLED in outcomes:
        return states.CANCELLED, None
    if ReplyOutcome.UNKNOWN in outcomes:
        return states.UNKNOWN, error_codes.TIMEOUT_AFTER_SEND
    for result in parts:
        if result.outcome is not ReplyOutcome.ACCEPTED:
            return states.FAILED, result.error_code or error_codes.AGENT_ERROR
    if begin.action is BeginAction.NOTICE:
        discarded = begin.notice_key in _DISCARDED_NOTICES
        return (states.DISCARDED if discarded else states.REPLIED), None
    if agent_error_code:
        return states.FAILED, agent_error_code
    return states.REPLIED, None


# ------------------------------------------------------------------------------------------------ begin


def _run_outcome(db, event) -> BeginOutcome:
    """``RUN`` with the conversation key hash of the event's thread; ``STOP`` when the thread is gone."""
    thread = Repo.get_thread(db, event.thread_id)
    if thread is None:
        return _STOP
    return BeginOutcome(BeginAction.RUN, conversation_key=thread.conversation_key_hash)


@storage_safe
def _begin(event_id: int, workflow_id: str) -> BeginOutcome:
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        event = Repo.get_event(db, event_id)
        if event is None or event.status in states.TERMINAL:
            return _STOP
        if workflow_id != workflow_id_for(event.input_channel_id, event.event_key_hash):
            # A workflow id that is not this event's (e.g. a stale id after a downgrade and re-upgrade).
            logger.warning(
                "Input channel workflow id does not match its event: channel_id=%s",
                event.input_channel_id,
            )
            return _STOP
        try:
            channel, runtime = load_channel_runtime(db, event.input_channel_id)
        except ChannelConfigUnreadable:
            registry.finish(
                db, event_id, states.FAILED, error_codes.CONFIG_INVALID, utcnow()
            )
            return _STOP
        if channel is None:
            return _STOP
        if runtime is None:  # FR-8.2b: disabled channel or kill switch off
            registry.finish(db, event_id, states.CANCELLED, None, utcnow())
            return _STOP
        if event.action == states.ACTION_NOTICE:
            # The notice start is the CAS queued -> replying of its send step (AD-9).
            return BeginOutcome(BeginAction.NOTICE, event.notice_key)
        if event.status == states.QUEUED:
            started = Repo.transition(
                db,
                event_id,
                frozenset({states.QUEUED}),
                states.RUNNING,
                started_at=utcnow(),
            )
            if started:
                db.commit()
                return _run_outcome(db, event)
            db.rollback()
            event = Repo.get_event(
                db, event_id
            )  # raced: a recovery or a cancellation got there first
            if event is None or event.status in states.TERMINAL:
                return _STOP
        return _run_outcome(db, event)  # running / replying: a recovered execution
    finally:
        db.close()


async def begin_event(event_id: int, workflow_id: str) -> BeginOutcome:
    """Step 1 of AD-7. ``BeginAction.RUN`` (an agent turn may start), ``NOTICE`` (send its system message; the
    outcome carries ``notice_key`` for the final status) or ``STOP``.

    ``workflow_id`` (the running DBOS workflow's id) must be the deterministic id of this event, else ``STOP``
    without touching anything (a fixed warning with the channel id is logged). A ``RUN`` outcome carries the
    ``conversation_key`` the workflow's guard locks on.

    A missing or terminal event -> ``stop``. A missing/disabled channel, an unreadable configuration or the kill
    switch off ends the event (``cancelled`` / ``failed`` ``CONFIG_INVALID``) and returns ``stop``, so a message
    read just before a concurrent disable never runs the agent or replies (FR-8.2b).
    """
    return await run_in_threadpool(_begin, event_id, workflow_id)


# --------------------------------------------------------------------------------------------- run agent


async def _prepare_with_retries(event_id: int) -> agent_turn.TurnPlan | AgentTurnResult:
    """``prepare_turn`` retried on lock timeouts / deadlocks / connection blips, while the agent has not started.

    Safe because ``agent_started_at`` is written by the last statement of ``prepare_turn``: a failure before it
    means no agent ran. Bounded by ``PREPARE_RETRY_WINDOW_SECONDS`` and the three delays of the reply write.
    """
    started = time.monotonic()
    delays = iter(agent_turn.STORE_RETRY_BACKOFF_SECONDS)
    while True:
        try:
            return await run_in_threadpool(agent_turn.prepare_turn, event_id)
        except (RuntimeBusyError, TurnStorageError) as exc:
            delay = next(delays, None)
            transient = isinstance(exc, RuntimeBusyError) or exc.transient
            elapsed = time.monotonic() - started
            if (
                not transient
                or delay is None
                or elapsed + delay > turn_budget.PREPARE_RETRY_WINDOW_SECONDS
            ):
                raise
        await asyncio.sleep(delay)


async def run_agent_for_event(event_id: int) -> AgentTurnResult:
    """Step 2 of AD-7: run the agent and store the converted reply.

    Returns ``AgentTurnResult(parts, error_code)``: the parts to send (0 = nothing to send) and the code of an
    agent failure for ``final_status_for``. ``pending_reply`` already stored -> its length and stored error code,
    WITHOUT calling the agent (the no-re-execution point). An ``agent_started_at`` already set with no reply is a
    recovery: ``recovered_rerun`` is logged and the same conversation is reused. The agent runs with the current
    agent of the channel, ``ApprovalChannel.INPUT_CHANNEL`` (a HITL pause is rejected on the spot) and the
    synthetic identity of AD-10; a channel without billable user ends the event ``failed`` / ``CONFIG_INVALID``
    (0 parts, that code). Failures become fixed system messages (``error_mapping``). Only the agent run is bounded
    (``agent_turn.agent_turn_timeout()``); preparation (retried on transient database trouble, never after the
    agent started) and the reply write have their own lock/retry bounds. A turn whose channel was purged meanwhile
    removes its checkpoint and files (``orphan_cleanup``) and returns 0 parts.
    """
    plan = await _prepare_with_retries(event_id)
    if isinstance(plan, AgentTurnResult):
        return plan
    typing = start_typing(plan.runtime, plan.reply_ref)
    try:
        outcome = await agent_turn.execute_turn(plan)
    finally:
        await stop_typing(typing)
    result = await run_in_threadpool(
        agent_turn.store_reply, event_id, outcome.parts, outcome.error_code
    )
    if result.parts == 0 and await orphan_cleanup.discard_if_orphaned(plan):
        return _GONE  # nothing is sent; the purge removed the event
    return result


async def fail_unstarted_event(event_id: int, error_code: str, workflow_id: str) -> bool:
    """End the event ``failed`` only if nobody has started working on it, as ONE atomic compare-and-set.

    An event that is ``replying``, has ``agent_started_at`` or holds a stored reply belongs to another holder (a
    duplicate or recovered execution of the same event): the CAS matches nothing and ``False`` is returned. A
    ``workflow_id`` that is not the event's own also returns ``False``.
    """

    def run() -> bool:
        db = SessionLocal()
        try:
            InputChannelRepository.set_local_lock_timeout(db)
            event = Repo.get_event(db, event_id)
            if event is None or workflow_id != workflow_id_for(
                event.input_channel_id, event.event_key_hash
            ):
                return False
            db.rollback()
            return registry.finish_unstarted(db, event_id, error_code, utcnow())
        finally:
            db.close()

    return await run_in_threadpool(storage_safe(run))


# -------------------------------------------------------------------------------------------------- finish


@storage_safe
def _finish(event_id: int, status: str, error_code: str | None) -> None:
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        event = Repo.get_event(db, event_id)
        if event is None or event.status in states.TERMINAL:
            return  # idempotent
        channel = InputChannelRepository.get_by_id(db, event.input_channel_id)
        provider_key = channel.provider_key if channel is not None else None
        channel_id, event_hash = (
            event.input_channel_id,
            short_hash(event.event_key_hash),
        )
        correlation_id = event.correlation_id
        db.rollback()
        if registry.finish(db, event_id, status, error_code, utcnow()):
            observability.log_event(
                status,
                channel_id=channel_id,
                provider_key=provider_key,
                event_hash=event_hash,
                correlation_id=correlation_id,
                error_code=error_code,
            )
    finally:
        db.close()


async def finish_event(event_id: int, status: str, error_code: str | None) -> None:
    """Step 3 of AD-7: CAS the event to the terminal ``status`` and clear ``pending_text``/``pending_reply``/
    ``reply_ref`` and update the channel's ``last_*`` in ONE commit (``event_registry.finish``).

    Does exactly what it is told: the workflow computes ``(status, error_code)`` with ``final_status_for`` from
    the step results. Idempotent (a terminal or missing event is left alone); a CAS that matches nothing (the event
    moved on, e.g. cancelled meanwhile) is not an error.

    Raises:
        ValueError: ``status`` is not a terminal status.
    """
    if status not in states.TERMINAL:
        raise ValueError("finish_event needs a terminal status")
    await run_in_threadpool(_finish, event_id, status, error_code)
