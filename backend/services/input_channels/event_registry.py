"""Event registry of input channels (AD-7/8/9): dedupe, capacity decision, terminal writes. Database only.

``register`` is ONE short transaction. Lock order (global, never inverted): Agent -> ``input_channel`` -> children.
Registering inserts no Conversation, so it needs no Agent lock; it takes the channel ``FOR KEY SHARE`` (blocks only
the channel's purge, not other ingestions or status writers) and then the thread ``FOR UPDATE``, which serialises
the capacity decision of one external conversation. ``finish`` takes the channel ``FOR NO KEY UPDATE`` BEFORE the
event CAS. Lock waits are bounded (``SET LOCAL lock_timeout``) and map to :class:`RuntimeBusyError`.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from connectors.core.inbound_types import ConversationKind
from models.input_channel_runtime import InputChannelEvent, InputChannelThread
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from repositories.input_channel_runtime_repository import utcnow
from services.input_channels import event_states as states
from services.input_channels.attribution import AgentInput
from services.input_channels.hashing import conversation_key_hash, event_key_hash
from services.input_channels.runtime_errors import RuntimeBusyError, raise_if_busy
from services.input_channels.system_messages import SystemMessageKey
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from utils.db_errors import is_foreign_key_violation


@dataclass(frozen=True)
class RegisterFlags:
    """``attachments_ignored``: text plus attachments. ``notice_key``: a message that must not run the agent
    (``EMPTY_MESSAGE`` / ``ATTACHMENTS_ONLY``); it becomes a notice event."""

    attachments_ignored: bool = False
    notice_key: SystemMessageKey | None = None


@dataclass(frozen=True)
class RegistrableMessage:
    """What registration reads of an inbound message: ids, kind and reply data. Never text, names or tenants."""

    event_id: str
    external_conversation_id: str
    conversation_kind: ConversationKind
    reply_data: Mapping[str, str]


@dataclass(frozen=True)
class Duplicate:
    event_id: int
    terminal: bool
    notice: bool
    partition_key: str
    event_key_hash: str
    rate_limited: bool = False  # always False: a duplicate never spends budget (lets callers read it uniformly)


@dataclass(frozen=True)
class Registered:
    event_id: int
    notice: bool
    partition_key: str
    event_key_hash: str
    rate_limited: bool = False


@dataclass(frozen=True)
class Silent:
    """Rate limited without a notice (row recorded ``discarded``), or the channel vanished: nothing to enqueue."""

    rate_limited: bool = False


RegisterOutcome = Duplicate | Registered | Silent


def _decide(
    db: Session,
    thread: InputChannelThread,
    *,
    agent_input: AgentInput | None,
    flags: RegisterFlags,
    rate_limited: bool,
    notice_window_s: int,
    max_waiting: int,
    now: datetime,
) -> dict[str, Any]:
    """Columns of the new event: turn, notice (RATE_LIMITED / EMPTY / ATTACHMENTS_ONLY / BUSY) or silent discard.

    Runs under the thread ``FOR UPDATE``, so the "at most one rate-limit notice per window per conversation"
    decision (``thread.last_notice_at``) and the capacity count cannot be raced.
    """
    base: dict[str, Any] = {
        "status": states.QUEUED,
        "attachments_ignored": flags.attachments_ignored,
    }
    notice = {**base, "action": states.ACTION_NOTICE}
    if rate_limited:
        last = thread.last_notice_at
        if last is not None and now - last < timedelta(seconds=notice_window_s):
            return {
                **notice,
                "notice_key": SystemMessageKey.RATE_LIMITED.value,
                "status": states.DISCARDED,
                "finished_at": now,
            }
        Repo.set_thread_notice(db, thread.id, now)
        return {**notice, "notice_key": SystemMessageKey.RATE_LIMITED.value}
    if flags.notice_key is not None or agent_input is None:
        key = flags.notice_key or SystemMessageKey.EMPTY_MESSAGE
        return {**notice, "notice_key": key.value}
    if Repo.count_waiting_run_events(db, thread.id) >= max_waiting:
        return {**notice, "notice_key": SystemMessageKey.BUSY.value}
    return {
        **base,
        "action": states.ACTION_RUN_AGENT,
        "pending_text": agent_input.text,
        "input_truncated": agent_input.truncated,
    }


def register(
    db: Session,
    *,
    channel_id: int,
    message: RegistrableMessage,
    agent_input: AgentInput | None,
    flags: RegisterFlags,
    consume_rate_budget: Callable[[], bool] | None = None,
    notice_window_s: int = 60,
    lock_timeout: str | None = None,
    max_waiting: int,
    now: datetime,
) -> RegisterOutcome:
    """Register one inbound message in a single transaction and commit.

    Args:
        db: Dedicated session (committed here).
        channel_id: The channel's id.
        message: The registrable fields of a parsed ``MESSAGE``.
        agent_input: Text for the agent; ``None`` for messages that only produce a notice.
        flags: See :class:`RegisterFlags`.
        consume_rate_budget: Called at most once, under the thread lock and only AFTER the duplicate check (a
            platform retry never spends budget); returns True when the message is rate limited. Whether a limited
            message gets the "too many messages" notice or is recorded silently is decided here (one per window).
        notice_window_s: The window of that notice per conversation.
        lock_timeout: Row-lock wait for this transaction (default: the repository's 5 s); the webhook passes what
            its request deadline allows.
        max_waiting: ``INPUT_CHANNELS_MAX_QUEUED_PER_CONVERSATION``.
        now: Receive time.

    Returns:
        ``Registered`` (enqueue it), ``Duplicate`` (re-enqueue when not terminal), ``Silent`` (nothing to do).

    Raises:
        RuntimeBusyError: a lock wait timed out or a deadlock was resolved against us; nothing was written.
    """
    external_id, activity_id = message.external_conversation_id, message.event_id
    key_hash = conversation_key_hash(channel_id, external_id)
    ev_hash = event_key_hash(external_id, activity_id)
    rate_limited = False
    try:
        InputChannelRepository.set_local_lock_timeout(db, lock_timeout)
        if Repo.lock_channel_share(db, channel_id) is None:
            db.rollback()
            return Silent()
        thread = Repo.get_or_lock_thread(db, channel_id, key_hash)
        # Under the thread lock a duplicate is known before deciding anything (no wasted notice window).
        existing = Repo.get_event_by_key(db, channel_id, ev_hash)
        if existing is not None:
            outcome: RegisterOutcome = _duplicate(existing, key_hash, ev_hash)
            db.commit()
            return outcome
        rate_limited = bool(consume_rate_budget()) if consume_rate_budget else False
        fields = _decide(
            db,
            thread,
            agent_input=agent_input,
            flags=flags,
            rate_limited=rate_limited,
            notice_window_s=notice_window_s,
            max_waiting=max_waiting,
            now=now,
        )
        silent = fields["status"] == states.DISCARDED
        kind = message.conversation_kind.value
        reply_ref = None if silent else dict(message.reply_data)
        event_id = Repo.insert_event_if_absent(
            db,
            input_channel_id=channel_id,
            thread_id=thread.id,
            event_key_hash=ev_hash,
            conversation_kind=kind,
            correlation_id=secrets.token_hex(8),
            reply_ref=reply_ref,
            received_at=now,
            **fields,
        )
        if event_id is None:
            # Unreachable under the thread lock; kept as a safety net for the unique key.
            existing = Repo.get_event_by_key(db, channel_id, ev_hash)
            outcome = (
                Silent()
                if existing is None
                else _duplicate(existing, key_hash, ev_hash)
            )
        elif silent:
            outcome = Silent(rate_limited=True)
        else:
            is_notice = fields["action"] == states.ACTION_NOTICE
            outcome = Registered(event_id, is_notice, key_hash, ev_hash, rate_limited)
        db.commit()
        return outcome
    except IntegrityError as exc:
        db.rollback()
        if is_foreign_key_violation(exc):
            # The channel was deleted between the lock and the insert.
            return Silent()
        raise_if_busy(exc)
        raise
    except DBAPIError as exc:
        db.rollback()
        raise_if_busy(exc)
        raise
    except Exception:
        db.rollback()
        raise


def _duplicate(
    existing: InputChannelEvent, partition_key: str, ev_hash: str
) -> Duplicate:
    return Duplicate(
        existing.id,
        existing.status in states.TERMINAL,
        existing.action == states.ACTION_NOTICE,
        partition_key,
        ev_hash,
    )


def finish(
    db: Session, event_id: int, status: str, error_code: str | None, now: datetime
) -> bool:
    """CAS the event to a terminal ``status`` and update the channel's last reply/error, in ONE commit.

    The channel is locked ``FOR NO KEY UPDATE`` before the event CAS (global lock order), and the CAS clears
    ``pending_text``/``pending_reply``/``reply_ref``. ``replied`` sets ``last_reply_at``; ``failed``/``unknown``
    with a code set ``last_error_code``/``last_error_at``.

    Source states each terminal status accepts (``event_states.sources_for``): ``replied`` and ``discarded`` only
    from ``replying``; ``unknown`` from ``running`` or ``replying`` (NOT from ``queued``); ``failed`` and
    ``cancelled`` from any open state. Anything else returns ``False`` without writing: a sweep that ends an event
    still ``queued`` must therefore use ``failed`` (or ``cancelled``), never ``unknown``.

    Returns:
        ``True`` when this call moved the event; ``False`` when the event or channel is gone or the event had
        already left the states that may reach ``status`` (the caller stops: rowcount 0 = cancelled).

    Raises:
        ValueError: ``status`` is not terminal.
        RuntimeBusyError: lock timeout or deadlock; nothing was written.
    """
    if status not in states.TERMINAL:
        raise ValueError("finish needs a terminal status")
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        event = Repo.get_event(db, event_id)
        if event is None or not Repo.lock_channel_no_key_update(
            db, event.input_channel_id
        ):
            db.rollback()
            return False
        channel_id = event.input_channel_id
        if not Repo.transition(
            db,
            event_id,
            states.sources_for(status),
            status,
            now=now,
            error_code=error_code,
        ):
            db.rollback()
            return False
        if status == states.REPLIED:
            InputChannelRepository.touch_status(db, channel_id, last_reply_at=now)
        elif error_code and status in (states.FAILED, states.UNKNOWN):
            InputChannelRepository.touch_status(
                db, channel_id, last_error_code=error_code, last_error_at=now
            )
        db.commit()
        return True
    except DBAPIError as exc:
        db.rollback()
        raise_if_busy(exc)
        raise
    except Exception:
        db.rollback()
        raise


def finish_unstarted(
    db: Session, event_id: int, error_code: str, now: datetime
) -> bool:
    """Atomically end an event ``failed`` only if nobody started it (see ``Repo.fail_unstarted``).

    Same locking and channel bookkeeping as :func:`finish`; ``False`` when the event is gone, terminal or already
    started by some holder (it then belongs to that holder and is left alone).
    """
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        event = Repo.get_event(db, event_id)
        if event is None or not Repo.lock_channel_no_key_update(
            db, event.input_channel_id
        ):
            db.rollback()
            return False
        channel_id = event.input_channel_id
        if not Repo.fail_unstarted(db, event_id, error_code, now):
            db.rollback()
            return False
        InputChannelRepository.touch_status(
            db, channel_id, last_error_code=error_code, last_error_at=now
        )
        db.commit()
        return True
    except DBAPIError as exc:
        db.rollback()
        raise_if_busy(exc)
        raise
    except Exception:
        db.rollback()
        raise


def cancel_queued_for_channel(
    db: Session, channel_id: int, now: datetime | None = None
) -> int:
    """``queued -> cancelled`` for the channel's queued events (text cleared). Flushes only: the CALLER commits.

    It runs inside the transaction that disables the channel (FR-12), after the channel row was updated, so the
    lock order channel -> events holds. Events already running or replying are cancelled by their own steps.
    """
    InputChannelRepository.set_local_lock_timeout(db)
    return Repo.cancel_queued_for_channel(db, channel_id, now or utcnow())


__all__ = [
    "Duplicate",
    "RegisterFlags",
    "RegisterOutcome",
    "Registered",
    "RegistrableMessage",
    "RuntimeBusyError",
    "Silent",
    "cancel_queued_for_channel",
    "finish",
    "register",
]
