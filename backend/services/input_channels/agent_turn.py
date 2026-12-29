"""The agent half of a channel turn: prepare (sync DB), execute (async), store the reply (sync DB).

Used by ``turn_processor.run_agent_for_event``. What the workflow persists is an ``AgentTurnResult`` (an int and a
code); the message text lives in the plan only for the duration of the call and in ``input_channel_event`` rows
until the event is terminal. Database errors leave the synchronous parts as fixed-message exceptions
(``storage_safe``): SQLAlchemy errors carry the SQL parameters, i.e. the reply text. Provider-neutral.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from db.database import SessionLocal
from models.hitl_approval import ApprovalChannel
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from repositories.input_channel_runtime_repository import utcnow
from services.agent_execution_service import AgentExecutionService
from services.input_channels import error_codes, observability, reply_builder
from services.input_channels import event_registry as registry
from services.input_channels import event_states as states
from services.input_channels.conversation_binding import bind_conversation
from services.input_channels.error_mapping import MappedFailure, map_agent_failure
from services.input_channels.hashing import short_hash
from services.input_channels.identity import (
    BillingUserUnavailableError,
    channel_user_context,
)
from services.input_channels.runtime_errors import (
    ConversationBindCancelled,
    RuntimeBusyError,
    TurnStorageError,
    storage_safe,
)
from services.input_channels.step_results import AgentTurnResult
from services.input_channels.system_messages import SystemMessageKey
from services.input_channels.turn_context import (
    ChannelConfigUnreadable,
    ChannelRuntime,
    load_channel_runtime,
)
from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS
from utils.input_channels_config import get_input_channels_config
from utils.logger import get_logger

logger = get_logger(__name__)

# The agent route bounds the graph run with AGENT_RUN_TIMEOUT_SECONDS itself, and a HITL pause that a channel
# cannot answer is rejected in place with ANOTHER AGENT_RUN_TIMEOUT_SECONDS budget (``_reject_in_place``). The outer
# net must cover both plus what runs around them (turn preparation, finalisation), so a hung call can never pin
# the conversation guard. Step_019 sizes the guard wait with ``turn_budget.turn_holder_budget``.
OUTER_TIMEOUT_MARGIN_SECONDS = 60

STORE_RETRY_BACKOFF_SECONDS = (
    0.5,
    1.0,
    2.0,
)  # three retries of the idempotent reply write
_sleep = time.sleep  # injectable for tests


def agent_turn_timeout() -> float:
    """The outer budget of one agent call, the only definition (read at call time so tests can shrink it)."""
    return 2 * AGENT_RUN_TIMEOUT_SECONDS + OUTER_TIMEOUT_MARGIN_SECONDS


@dataclass(frozen=True)
class TurnPlan:
    """Everything the agent call needs. Holds the message text and the reply reference: never logged or persisted."""

    event_id: int
    runtime: ChannelRuntime = field(repr=False)
    user_context: dict[str, Any] = field(repr=False)
    conversation_id: int
    message: str = field(repr=False)
    reply_ref: dict[str, str] = field(repr=False)
    correlation_id: str
    event_hash: str
    attachments_ignored: bool
    session_id: str = field(default="", repr=False)  # thread of the conversation (orphan cleanup, step_019)


@dataclass(frozen=True)
class TurnOutcome:
    parts: list[str] = field(repr=False)
    error_code: str | None


def _terminate(db, event_id: int, status: str, code: str | None) -> AgentTurnResult:
    """End the event ourselves (nothing to send): 0 parts, and the failure code for the workflow's final status."""
    registry.finish(db, event_id, status, code, utcnow())
    return AgentTurnResult(0, code if status == states.FAILED else None)


_GONE = AgentTurnResult(0)


@storage_safe
def prepare_turn(event_id: int) -> TurnPlan | AgentTurnResult:
    """Sync part of ``run_agent_for_event``: validate, resolve identity and conversation, mark the agent start.

    Returns a :class:`TurnPlan`, or an ``AgentTurnResult``: the parts already stored with the stored error code
    (``pending_reply`` exists: the agent is NOT called again) or 0 parts (the event is gone/terminal/cancelled, or
    this function already ended it; then ``error_code`` is the failure it ended the event with).
    """
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        event = Repo.get_event(db, event_id)
        if (
            event is None
            or event.status not in (states.RUNNING, states.REPLYING)
            or event.action != states.ACTION_RUN_AGENT
        ):
            return _GONE
        if event.pending_reply is not None:  # the no-re-execution point
            return AgentTurnResult(len(event.pending_reply), event.error_code)
        recovered = event.agent_started_at is not None
        try:
            channel, runtime = load_channel_runtime(db, event.input_channel_id)
        except ChannelConfigUnreadable:
            return _terminate(db, event_id, states.FAILED, error_codes.CONFIG_INVALID)
        if channel is None:
            return _GONE
        if runtime is None:  # disabled or kill switch off
            return _terminate(db, event_id, states.CANCELLED, None)
        message, reply_ref = event.pending_text, event.reply_ref
        if message is None or not isinstance(reply_ref, dict):
            return _terminate(db, event_id, states.FAILED, error_codes.AGENT_ERROR)
        thread = Repo.get_thread(db, event.thread_id)
        if thread is None:
            return _GONE
        key_hash, warning = thread.conversation_key_hash, channel.warning_code
        snapshot = (event.correlation_id, short_hash(event.event_key_hash))
        attachments_ignored = bool(event.attachments_ignored)
        try:
            context, new_warning = channel_user_context(db, channel)
        except BillingUserUnavailableError:
            return _terminate(db, event_id, states.FAILED, error_codes.CONFIG_INVALID)
        if context.get("billing_user_id") is None:
            # Never bill (or skip billing of) the synthetic user: refuse the turn.
            return _terminate(db, event_id, states.FAILED, error_codes.CONFIG_INVALID)
        try:
            conversation_id = bind_conversation(
                db,
                channel=channel,
                conversation_key_hash=key_hash,
                user_context=context,
            )
        except ConversationBindCancelled:
            return _terminate(db, event_id, states.CANCELLED, None)
        if new_warning != warning:
            _store_warning(db, runtime.channel_id, new_warning)
        session_id = Repo.get_conversation_session_id(db, conversation_id)
        if session_id is None:  # purged between the bind and now
            return _GONE
        now = utcnow()
        # ``bind_conversation`` / ``_store_warning`` committed: the SET LOCAL of this transaction lapsed.
        InputChannelRepository.set_local_lock_timeout(db)
        if not Repo.update_fields(
            db,
            event_id,
            frozenset({states.RUNNING, states.REPLYING}),
            agent_started_at=now,
        ):
            db.rollback()
            return _GONE
        db.commit()
        if recovered:
            observability.log_event(
                "recovered_rerun",
                channel_id=runtime.channel_id,
                provider_key=runtime.provider_key,
                event_hash=snapshot[1],
                correlation_id=snapshot[0],
            )
        return TurnPlan(
            event_id=event_id,
            runtime=runtime,
            user_context=context,
            conversation_id=conversation_id,
            message=message,
            reply_ref=dict(reply_ref),
            correlation_id=snapshot[0],
            event_hash=snapshot[1],
            attachments_ignored=attachments_ignored,
            session_id=session_id,
        )
    finally:
        db.close()


def _store_warning(db, channel_id: int, warning: str | None) -> None:
    """Persist the billing warning of the channel (best effort: it must not fail the turn)."""
    try:
        InputChannelRepository.set_local_lock_timeout(db, "500ms")
        InputChannelRepository.touch_status(db, channel_id, warning_code=warning)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("Input channel warning update failed: %s", type(exc).__name__)


async def execute_turn(plan: TurnPlan) -> TurnOutcome:
    """Run the agent for the plan (async, on the calling loop) and build the parts to send.

    Any failure of the run becomes a fixed system message and a stable code (``error_mapping``); ``CancelledError``
    is never swallowed. Only class names are logged.
    """
    cfg = get_input_channels_config()
    runtime = plan.runtime
    language = runtime.reply_language
    started = time.monotonic()
    failure: MappedFailure | None = None
    result: Any = None
    db = SessionLocal()
    try:
        try:
            async with asyncio.timeout(agent_turn_timeout()):
                result = (
                    await AgentExecutionService().execute_agent_chat_with_file_refs(
                        agent_id=runtime.agent_id,
                        message=plan.message,
                        user_context=plan.user_context,
                        conversation_id=plan.conversation_id,
                        db=db,
                        channel=ApprovalChannel.INPUT_CHANNEL,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - mapped to a fixed message; CancelledError passes through
            failure = map_agent_failure(exc)
            logger.warning(
                "Input channel agent turn failed: %s (%s)",
                type(exc).__name__,
                failure.error_code,
            )
    finally:
        db.close()
    parts: list[str] | None = None
    if failure is None:
        try:
            parts = reply_builder.build_reply_parts(
                result,
                language=language,
                correlation_id=plan.correlation_id,
                max_chars=runtime.caps.max_reply_chars,
                max_messages=cfg.max_reply_messages,
                attachments_ignored=plan.attachments_ignored,
            )
        except Exception as exc:  # noqa: BLE001 - a conversion bug must not lose a billed answer silently
            logger.warning(
                "Input channel reply conversion failed: %s", type(exc).__name__
            )
            failure = MappedFailure(
                SystemMessageKey.AGENT_ERROR, error_codes.AGENT_ERROR
            )
    if failure is not None or parts is None:
        # Built outside every ``except`` block: nothing here can chain the original exception as ``__context__``.
        failure = failure or MappedFailure(
            SystemMessageKey.AGENT_ERROR, error_codes.AGENT_ERROR
        )
        observability.log_event(
            "agent_failed",
            channel_id=runtime.channel_id,
            provider_key=runtime.provider_key,
            event_hash=plan.event_hash,
            correlation_id=plan.correlation_id,
            duration_ms=(time.monotonic() - started) * 1000,
            error_code=failure.error_code,
        )
        return TurnOutcome(
            reply_builder.system_part(
                failure.message_key, language, plan.correlation_id
            ),
            failure.error_code,
        )
    observability.log_event(
        "executed",
        channel_id=runtime.channel_id,
        provider_key=runtime.provider_key,
        event_hash=plan.event_hash,
        correlation_id=plan.correlation_id,
        duration_ms=(time.monotonic() - started) * 1000,
    )
    return TurnOutcome(parts, None)


@storage_safe
def _store_once(
    event_id: int, parts: list[str], error_code: str | None
) -> AgentTurnResult:
    """One attempt of the reply write (own session). The CAS requires ``pending_reply IS NULL``: when it matches
    nothing the event is re-read and what is stored wins (never two replies mixed, never a lost one)."""
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        if Repo.store_pending_reply(
            db,
            event_id,
            frozenset({states.RUNNING, states.REPLYING}),
            parts,
            error_code,
        ):
            db.commit()
            return AgentTurnResult(len(parts), error_code)
        db.rollback()
        event = Repo.get_event(db, event_id)
        if (
            event is None
            or event.status not in (states.RUNNING, states.REPLYING)
            or event.pending_reply is None
        ):
            return _GONE
        return AgentTurnResult(len(event.pending_reply), event.error_code)
    finally:
        db.close()


def store_reply(
    event_id: int, parts: list[str], error_code: str | None
) -> AgentTurnResult:
    """Persist the converted reply (and the agent's error code) on the open event.

    The agent step is not retried by the workflow (a retry would run, and bill, the agent again), so this write
    retries itself: up to three more attempts, with a fresh session and 0.5 / 1 / 2 s of backoff, on a lock timeout
    or a connection-level database error. Idempotent: if a previous attempt did commit, the stored reply is
    returned. ``AgentTurnResult(0)`` = the event is gone or terminal.

    Raises:
        RuntimeBusyError / TurnStorageError: still failing after the retries (fixed messages).
    """
    for delay in (*STORE_RETRY_BACKOFF_SECONDS, None):
        try:
            return _store_once(event_id, parts, error_code)
        except RuntimeBusyError:
            if delay is None:
                raise
        except TurnStorageError as exc:
            if delay is None or not exc.transient:
                raise
        _sleep(delay)
    raise TurnStorageError  # unreachable


__all__ = [
    "TurnOutcome",
    "TurnPlan",
    "agent_turn_timeout",
    "execute_turn",
    "prepare_turn",
    "store_reply",
]
