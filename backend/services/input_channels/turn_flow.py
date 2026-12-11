"""The body of the turn and notice workflows (AD-7, AD-8, AD-9), independent of DBOS.

``scheduling.input_channel_turns`` registers the DBOS workflows and steps and hands the step callables in as
:class:`TurnSteps`; the orchestration lives here so it can be tested with plain doubles and so ``services`` never
imports ``dbos``.

Determinism (DBOS replays a workflow body on recovery): the steps are called in the same order every time
(``begin`` -> [guard: ``run_agent`` -> ``send`` per part -> ``finish``]); the guard wait is a plain
``asyncio.sleep`` poll inside ``conversation_guard`` (never a DBOS sleep, never an extra step); the conversation key
comes back from the ``begin`` step, so it replays with it.

The turn finishes the event INSIDE the guard: a duplicate execution of the same turn (DBOS recovers every pending
workflow of the ``local`` executor, also one another live worker is running) that acquires the lock afterwards
then finds a terminal event and neither runs the agent nor sends.

Failure handling (the rule: never fail an event for a reason that a recovery would not share):

* an exception inside the guard (we hold the conversation) ends the event ``failed`` / ``AGENT_ERROR``;
* only TYPED failures before the guard (a fixed-message exception of ``begin``, a guard wait that ran out ->
  ``CONVERSATION_BUSY_TIMEOUT``, a guard pool that stayed exhausted) end it, and only through ``fail_unstarted``
  (an atomic compare-and-set that leaves an event another holder started alone);
* unknown exceptions propagate (the workflow ends in error and the maintenance sweep settles the event);
* when processing is no longer running in this process (``is_running`` false: the application is shutting down,
  DBOS destroyed) nothing is failed, and ``CancelledError`` takes no failure path at all: the rows stay
  ``PENDING`` and DBOS recovers the workflow after the restart. ``cancel_running_workflows`` is how the lifespan
  cancels the workflows running on its loop before it destroys DBOS;
* only class names are logged; step exceptions are fixed-message exceptions (nothing of the message).

Accepted behaviours: a ``finish`` that exhausts its retries leaves the event non-terminal until the step_020 sweep;
a recovered notice workflow can send its notice twice (cosmetic); ``max_recovery_attempts=3`` with every uvicorn
worker recovering all ``local`` workflows can end in ``MAX_RECOVERY_ATTEMPTS_EXCEEDED``, which the step_020 sweep
turns into ``failed`` / ``WORKFLOW_LOST``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

from services.input_channels import error_codes, turn_processor, workflow_port
from services.input_channels import event_states as states
from services.input_channels.conversation_guard import (
    ConversationBusyTimeout,
    conversation_guard,
)
from services.input_channels.reply_sender import RetryableReplyError
from services.input_channels.runtime_errors import (
    FixedMessageError,
    GuardUnavailableError,
    RuntimeBusyError,
    TurnStorageError,
)
from services.input_channels.step_results import (
    AgentTurnResult,
    BeginAction,
    BeginOutcome,
    PartResult,
    ReplyOutcome,
)
from utils.logger import get_logger

logger = get_logger(__name__)

GUARD_RETRY_SECONDS = 1.0  # pause before asking the guard's exhausted pool again

_running: set[tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = set()
_draining = False  # set while the lifespan cancels the workflows: a workflow that starts now must not run


def reset_draining() -> None:
    """Startup: workflows may run again (after a previous lifespan drained)."""
    global _draining
    _draining = False


def retry_storage(exc: BaseException) -> bool:
    """DBOS ``should_retry`` of the begin and finish steps: transient database trouble only (nothing was written)."""
    return isinstance(exc, RuntimeBusyError) or (
        isinstance(exc, TurnStorageError) and exc.transient
    )


def retry_send(exc: BaseException) -> bool:
    """DBOS ``should_retry`` of the send step: a retryable provider outcome (429 / 5xx / not reached) or transient
    database trouble before anything was sent. Every other exception ends the step at once."""
    return isinstance(exc, RetryableReplyError) or retry_storage(exc)


@contextmanager
def _tracked() -> Iterator[None]:
    """Register the running workflow task so the lifespan can cancel it before DBOS is destroyed."""
    if _draining:
        raise asyncio.CancelledError  # the workflow stays PENDING and is recovered after the restart
    task = asyncio.current_task()
    entry = (asyncio.get_running_loop(), task) if task is not None else None
    if entry:
        _running.add(entry)
    try:
        yield
    finally:
        if entry:
            _running.discard(entry)


async def cancel_running_workflows(timeout: float = 10.0) -> int:
    """Cancel the turn/notice workflow tasks of this process (any loop) and wait up to ``timeout`` seconds.

    ``CancelledError`` takes no failure path in the bodies, so their DBOS rows stay ``PENDING`` and are recovered
    after the restart. Returns how many were still running when the wait ended.
    """
    global _draining
    _draining = True
    here = asyncio.get_running_loop()
    cancelled: set[tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]]] = set()
    deadline = time.monotonic() + timeout
    while True:
        for entry in list(_running - cancelled):
            loop, task = entry
            if loop is here:
                task.cancel()
            else:
                try:
                    loop.call_soon_threadsafe(task.cancel)
                except RuntimeError:  # that loop is closed: its task is gone
                    _running.discard(entry)
            cancelled.add(entry)
        if not _running or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)
    return len(_running)


@dataclass(frozen=True)
class TurnSteps:
    """What the workflow body calls. The DBOS-decorated steps for the first four; plain functions for the rest."""

    begin: Callable[[int], Awaitable[BeginOutcome]]
    run_agent: Callable[[int], Awaitable[AgentTurnResult]]
    send: Callable[[int, int], Awaitable[PartResult]]
    finish: Callable[[int, str, str | None], Awaitable[None]]
    fail_unstarted: Callable[[int, str], Awaitable[bool]]
    guard: Callable[..., Any] = field(default=conversation_guard)
    is_running: Callable[[], bool] = field(default=workflow_port.is_available)


def _log_extra(event_id: int, workflow_id: str | None) -> dict[str, Any]:
    return {"event_id": event_id, "workflow_id": workflow_id}


@asynccontextmanager
async def held_guard(
    steps: TurnSteps, conversation_key_hash: str, wait_s: float
) -> AsyncIterator[None]:
    """The conversation guard for ``wait_s`` seconds in total, asking again while its pool is exhausted.

    Raises:
        ConversationBusyTimeout: the lock was not obtained in time.
        GuardUnavailableError: the guard's pool stayed exhausted for the whole wait.
    """
    deadline = time.monotonic() + wait_s
    async with AsyncExitStack() as stack:
        while True:
            remaining = max(deadline - time.monotonic(), 0.0)
            try:
                await stack.enter_async_context(
                    steps.guard(conversation_key_hash, wait_s=remaining)
                )
                break
            except GuardUnavailableError:
                if (
                    time.monotonic() + GUARD_RETRY_SECONDS >= deadline
                    or not steps.is_running()
                ):
                    raise
            await asyncio.sleep(GUARD_RETRY_SECONDS)
        yield


async def _send_parts(steps: TurnSteps, event_id: int, count: int) -> list[PartResult]:
    """Send the parts in order; stop at the first one that was not accepted (the rest would be out of order)."""
    results: list[PartResult] = []
    for index in range(count):
        results.append(await steps.send(event_id, index))
        if results[-1].outcome is not ReplyOutcome.ACCEPTED:
            break
    return results


async def _release_unowned(
    steps: TurnSteps, event_id: int, code: str, workflow_id: str | None
) -> None:
    """End the event only if nobody started it, and only while processing runs; a secondary failure is logged and
    leaves the event to the maintenance sweep."""
    if not steps.is_running():
        logger.info(
            "Input channel processing stopped: event left for recovery",
            extra=_log_extra(event_id, workflow_id),
        )
        return
    try:
        ended = await steps.fail_unstarted(event_id, code)
    except Exception as exc:  # noqa: BLE001 - class name only
        logger.warning(
            "Input channel event could not be ended: %s",
            type(exc).__name__,
            extra=_log_extra(event_id, workflow_id),
        )
        return
    if not ended:
        logger.info(
            "Input channel event left to its holder: code=%s",
            code,
            extra=_log_extra(event_id, workflow_id),
        )


async def _turn_inside_guard(
    steps: TurnSteps, event_id: int, begin: BeginOutcome, workflow_id: str | None
) -> None:
    status: str
    error_code: str | None
    try:
        turn = await steps.run_agent(event_id)
        results = await _send_parts(steps, event_id, turn.parts)
        status, error_code = turn_processor.final_status_for(results, begin, turn)
    except Exception as exc:
        if not steps.is_running():
            raise  # shutting down: a recovery will run it again, do not end it
        logger.warning(
            "Input channel turn failed: %s",
            type(exc).__name__,
            extra=_log_extra(event_id, workflow_id),
        )
        status, error_code = states.FAILED, error_codes.AGENT_ERROR
    await steps.finish(event_id, status, error_code)


async def run_turn(
    event_id: int, steps: TurnSteps, *, wait_s: float, workflow_id: str
) -> None:
    """Workflow body of an agent turn. ``wait_s`` = how long to wait for the conversation (``turn_holder_budget``)."""
    typed_failure = False
    with _tracked():
        try:
            begin = await steps.begin(event_id)
            if begin.action is BeginAction.STOP or begin.conversation_key is None:
                return
            try:
                async with held_guard(steps, begin.conversation_key, wait_s):
                    await _turn_inside_guard(steps, event_id, begin, workflow_id)
            except ConversationBusyTimeout:
                await _release_unowned(
                    steps, event_id, error_codes.CONVERSATION_BUSY_TIMEOUT, workflow_id
                )
            except GuardUnavailableError:
                await _release_unowned(
                    steps, event_id, error_codes.AGENT_ERROR, workflow_id
                )
        except (
            FixedMessageError
        ) as exc:  # a typed failure (begin/finish storage, step error): ours to settle
            logger.warning(
                "Input channel workflow failed: %s",
                type(exc).__name__,
                extra=_log_extra(event_id, workflow_id),
            )
            typed_failure = True
        # Anything else (an unknown exception, DBOS shutting down) propagates; CancelledError is not an Exception.
        if typed_failure:
            await _release_unowned(
                steps, event_id, error_codes.AGENT_ERROR, workflow_id
            )


async def run_notice(
    event_id: int, steps: TurnSteps, *, workflow_id: str
) -> None:
    """Workflow body of a system notice: begin -> send its one part -> finish. No agent, no conversation guard."""
    typed_failure = False
    with _tracked():
        try:
            begin = await steps.begin(event_id)
            if begin.action is not BeginAction.NOTICE:
                return
            try:
                result = await steps.send(event_id, 0)
                status, error_code = turn_processor.final_status_for(
                    [result], begin, None
                )
            except Exception as exc:
                if not steps.is_running():
                    raise
                logger.warning(
                    "Input channel notice failed: %s",
                    type(exc).__name__,
                    extra=_log_extra(event_id, workflow_id),
                )
                status, error_code = states.FAILED, error_codes.AGENT_ERROR
            await steps.finish(event_id, status, error_code)
        except FixedMessageError as exc:
            logger.warning(
                "Input channel notice workflow failed: %s",
                type(exc).__name__,
                extra=_log_extra(event_id, workflow_id),
            )
            typed_failure = True
        if typed_failure:
            await _release_unowned(
                steps, event_id, error_codes.AGENT_ERROR, workflow_id
            )
