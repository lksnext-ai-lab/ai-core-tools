"""Send one part of a reply (a turn's answer or a system notice) to the channel's conversation (AD-9).

``send_part`` is what the workflow step ``ic_send_reply_part_step`` runs, once per attempt. Contract: async,
independent of DBOS, takes ids, returns a :class:`PartResult` (enum + code), opens its own session and closes it in
``finally``, reentrant. Provider-neutral (only the generic inbound contract).

Before EVERY attempt it re-checks that the event exists and is not terminal, and that the channel exists, is
enabled and the kill switch is on; otherwise it returns ``CANCELLED`` without any network call (FR-12). The
first attempt moves the event to ``replying`` (compare-and-set); ``reply_attempts`` counts every attempt.

Outcomes: ``ACCEPTED``; ``CANCELLED``; ``UNKNOWN`` (it may have been delivered: never retried; only the provider's
own UNKNOWN status or a timeout raised after the request may have gone out); ``FAILED`` with a stable error code
(``CREDENTIALS_REJECTED``, ``CONVERSATION_NOT_FOUND``, ...; an unexpected exception from the provider call is a
terminal ``INTERNAL_ERROR``, since nothing proves it was sent). A retryable outcome RAISES
:class:`RetryableReplyError` so the workflow's step retry policy applies.

A part that was in flight when the process died is sent again on recovery (at-least-once, accepted risk D-5).
Nothing of the text, names, tokens, ``serviceUrl`` or external ids reaches a log, a return value or an exception;
database errors leave as fixed-message exceptions (``storage_safe``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from connectors.core.inbound_types import (
    InboundErrorCode,
    ReplyResult,
    ReplyStatus,
)
from db.database import SessionLocal
from models.input_channel_runtime import InputChannelEvent
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import error_codes, system_messages
from services.input_channels import event_states as states
from services.input_channels.runtime_errors import storage_safe
from services.input_channels.step_results import PartResult, ReplyOutcome
from services.input_channels.turn_context import (
    ChannelConfigUnreadable,
    ChannelRuntime,
    load_runtime,
)
from starlette.concurrency import run_in_threadpool
from utils.input_channels_config import get_input_channels_config
from utils.logger import get_logger

logger = get_logger(__name__)

_HTTP_TOO_MANY_REQUESTS = 429
# Injectable so tests (and step_019) never patch ``asyncio.sleep`` process-wide.
_sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep
_CANCELLED = PartResult(ReplyOutcome.CANCELLED)


def _failed(code: str) -> PartResult:
    return PartResult(ReplyOutcome.FAILED, code)


class RetryableReplyError(Exception):
    """A transient provider failure (429 / 5xx / not reached): the step is retried. Fixed message, no data."""

    def __init__(self, error_code: str, retry_after: float | None = None) -> None:
        super().__init__("input channel reply is retryable")
        self.error_code = error_code
        self.retry_after = retry_after

    def __reduce__(self):  # DBOS unpickles step exceptions on replay
        return (type(self), (self.error_code, self.retry_after))


def exhausted_error_code(error_code: str | None) -> str:
    """Consumed by step_019. Code of an event whose retries ran out: ``PROVIDER_THROTTLED`` for a throttled provider, else unavailable."""
    if error_code == error_codes.PROVIDER_THROTTLED:
        return error_codes.PROVIDER_THROTTLED
    return error_codes.PROVIDER_UNAVAILABLE


@dataclass(frozen=True)
class _Attempt:
    """What the network call needs, read under one short transaction (never persisted)."""

    runtime: ChannelRuntime = field(repr=False)
    reply_ref: dict[str, str] = field(repr=False)
    text: str = field(repr=False)


def _text_of(event: InputChannelEvent, part_index: int, language: str) -> str | None:
    if event.action == states.ACTION_NOTICE:
        if part_index != 0 or not event.notice_key:
            return None
        try:
            key = system_messages.SystemMessageKey(event.notice_key)
        except ValueError:
            return None  # an unknown key is a terminal failure, never a retryable ValueError
        return system_messages.render(
            key, language, correlation_id=event.correlation_id
        )
    parts = event.pending_reply
    if not isinstance(parts, list) or not 0 <= part_index < len(parts):
        return None
    text = parts[part_index]
    return text if isinstance(text, str) and text else None


def _claim(db, event: InputChannelEvent) -> bool:
    """Move the event to ``replying`` (or confirm it already is) and count the attempt; False = stop.

    A turn comes from ``running``, a notice from ``queued`` (AD-9); both may already be ``replying`` (a retried
    attempt or a recovery).
    """
    start = states.QUEUED if event.action == states.ACTION_NOTICE else states.RUNNING
    return Repo.transition(
        db,
        event.id,
        frozenset({start, states.REPLYING}),
        states.REPLYING,
        reply_attempts=InputChannelEvent.reply_attempts + 1,
    )


@storage_safe
def _prepare(event_id: int, part_index: int) -> _Attempt | PartResult:
    """Sync part: pre-checks, claim and text. Returns the attempt, or the result to answer without any request."""
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        event = Repo.get_event(db, event_id)
        if event is None or event.status in states.TERMINAL:
            return _CANCELLED
        try:
            runtime = load_runtime(db, event.input_channel_id)
        except ChannelConfigUnreadable:
            return _failed(error_codes.CONFIG_INVALID)
        if runtime is None:
            return _CANCELLED
        text = _text_of(event, part_index, runtime.reply_language)
        ref = event.reply_ref
        if text is None or not isinstance(ref, dict):
            return _failed(error_codes.AGENT_ERROR)
        if not _claim(db, event):
            db.rollback()
            return _CANCELLED
        db.commit()
        return _Attempt(runtime, dict(ref), text)
    finally:
        db.close()


def _wait_seconds(retry_after: float | None) -> float:
    cap = get_input_channels_config().reply_max_retry_delay_seconds
    return min(float(retry_after), float(cap)) if retry_after else 0.0


async def _deliver(attempt: _Attempt) -> ReplyResult:
    runtime = attempt.runtime
    try:
        ref = runtime.provider.restore_reply_reference(runtime.scope, attempt.reply_ref)
    except Exception as exc:  # noqa: BLE001 - a stored reference the provider no longer accepts
        logger.warning("Input channel reply reference rejected: %s", type(exc).__name__)
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_ENDPOINT_REJECTED)
    try:
        return await runtime.provider.send_reply(
            runtime.settings, runtime.scope, ref, attempt.text
        )
    except TimeoutError:
        # A timeout that escaped the provider after the request may have gone out: it may have been delivered.
        logger.warning("Input channel reply call timed out")
        return ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
    except Exception as exc:  # noqa: BLE001 - contract violation before anything was sent (the base class turns
        # in-flight failures into UNKNOWN itself): terminal, not "maybe delivered"
        logger.warning("Input channel reply call failed: %s", type(exc).__name__)
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.INTERNAL_ERROR)


def _throttled(result: ReplyResult) -> bool:
    return (
        result.http_status == _HTTP_TOO_MANY_REQUESTS
        or result.error_code is InboundErrorCode.PROVIDER_THROTTLED
    )


async def send_part(event_id: int, part_index: int, wait: bool = True) -> PartResult:
    """Send part ``part_index`` once and classify the outcome (see the module docstring).

    Args:
        wait: Sleep ``min(Retry-After, cap)`` before raising a retryable error. Step_019 passes ``False`` on the
            last attempt (nothing will retry after the wait).

    Raises:
        RetryableReplyError: 429 / 5xx / provider not reached.
        RuntimeBusyError / TurnStorageError: database trouble, nothing was sent (fixed messages).
    """
    prepared = await run_in_threadpool(_prepare, event_id, part_index)
    if isinstance(prepared, PartResult):
        return prepared
    result = await _deliver(prepared)
    if result.status is ReplyStatus.ACCEPTED:
        return PartResult(ReplyOutcome.ACCEPTED)
    if result.status is ReplyStatus.RETRYABLE:
        code = (
            error_codes.PROVIDER_THROTTLED
            if _throttled(result)
            else (result.error_code or InboundErrorCode.PROVIDER_UNAVAILABLE).value
        )
        delay = _wait_seconds(result.retry_after)
        if wait and delay:
            await _sleeper(delay)
        raise RetryableReplyError(code, result.retry_after)
    if result.status is ReplyStatus.UNKNOWN:
        return PartResult(ReplyOutcome.UNKNOWN)
    return _failed((result.error_code or InboundErrorCode.PROVIDER_REJECTED).value)


__all__ = ["RetryableReplyError", "exhausted_error_code", "send_part"]
