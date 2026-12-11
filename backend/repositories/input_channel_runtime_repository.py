"""Data access for the runtime tables of input channels: threads, events and conversation links.

Static methods, no commits (the service controls the transaction), as ``OutputDeliveryRepository``. Writers of
terminal states always clear the payload columns and set ``finished_at`` in the same statement (privacy CHECK).
Lock order (global): Agent -> ``input_channel`` -> children (thread, event, conversation).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from models.agent import Agent
from models.conversation import Conversation
from models.input_channel import InputChannel
from models.input_channel_runtime import (
    ACTION_RUN_AGENT,
    EVENT_OPEN_STATUSES,
    EVENT_TERMINAL_STATUSES,
    EVENT_TRANSITIONS,
    STATUS_CANCELLED,
    STATUS_QUEUED,
    InputChannelConversationLink,
    InputChannelEvent,
    InputChannelThread,
)
from sqlalchemy import Row, delete, func, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

TERMINAL = tuple(EVENT_TERMINAL_STATUSES)
OPEN = tuple(EVENT_OPEN_STATUSES)
_NO_PAYLOAD: dict[str, Any] = {
    "pending_text": None,
    "pending_reply": None,
    "reply_ref": None,
}


def utcnow() -> datetime:
    return datetime.now(UTC)


class InputChannelRuntimeRepository:
    # ------------------------------------------------------------------ locks

    @staticmethod
    def lock_agent_share(db: Session, agent_id: int) -> bool:
        """``SELECT 1 FROM "Agent" ... FOR KEY SHARE``: first lock of a transaction that may insert a Conversation."""
        stmt = (
            select(Agent.agent_id)
            .where(Agent.agent_id == agent_id)
            .with_for_update(read=True, key_share=True)
        )
        return db.execute(stmt).scalar_one_or_none() is not None

    @staticmethod
    def get_channel_agent_id(db: Session, channel_id: int) -> int | None:
        """Plain read of the channel's current agent id (no lock; the caller locks the Agent first, then re-checks)."""
        stmt = select(InputChannel.agent_id).where(InputChannel.id == channel_id)
        return db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def lock_channel_share(db: Session, channel_id: int) -> int | None:
        """``FOR KEY SHARE`` on the channel (blocks only its deletion); returns the channel's agent id or ``None``."""
        stmt = (
            select(InputChannel.agent_id)
            .where(InputChannel.id == channel_id)
            .with_for_update(read=True, key_share=True)
        )
        return db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def lock_channel_no_key_update(db: Session, channel_id: int) -> bool:
        """``FOR NO KEY UPDATE`` on the channel (status writers): does not block ``KEY SHARE`` holders."""
        stmt = (
            select(InputChannel.id)
            .where(InputChannel.id == channel_id)
            .with_for_update(key_share=True)
        )
        return db.execute(stmt).scalar_one_or_none() is not None

    @staticmethod
    def get_or_lock_thread(
        db: Session, channel_id: int, key_hash: str
    ) -> InputChannelThread:
        """Return the thread of an external conversation ``FOR UPDATE``, creating it if needed.

        SELECT first: an ``INSERT ... ON CONFLICT DO NOTHING`` consumes a sequence value even when the row exists,
        so it only runs when the thread is missing (then the thread is re-selected under the lock).
        """
        stmt = (
            select(InputChannelThread)
            .where(
                InputChannelThread.input_channel_id == channel_id,
                InputChannelThread.conversation_key_hash == key_hash,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        thread = db.execute(stmt).scalar_one_or_none()
        if thread is not None:
            return thread
        db.execute(
            postgresql.insert(InputChannelThread)
            .values(input_channel_id=channel_id, conversation_key_hash=key_hash)
            .on_conflict_do_nothing(constraint="uq_input_channel_thread_key")
        )
        return db.execute(stmt).scalar_one()

    @staticmethod
    def get_thread(db: Session, thread_id: int) -> InputChannelThread | None:
        """The thread by id, without a lock (its ``conversation_key_hash`` is immutable)."""
        stmt = select(InputChannelThread).where(InputChannelThread.id == thread_id)
        return db.execute(
            stmt.execution_options(populate_existing=True)
        ).scalar_one_or_none()

    @staticmethod
    def set_thread_notice(db: Session, thread_id: int, now: datetime) -> None:
        """Record that the conversation just got a "too many messages" notice (caller holds the thread lock)."""
        db.execute(
            update(InputChannelThread)
            .where(InputChannelThread.id == thread_id)
            .values(last_notice_at=now)
        )

    # ----------------------------------------------------------------- events

    @staticmethod
    def insert_event_if_absent(db: Session, **fields: Any) -> int | None:
        """Insert an event; ``None`` when ``(input_channel_id, event_key_hash)`` already exists (a duplicate)."""
        stmt = (
            postgresql.insert(InputChannelEvent)
            .values(**fields)
            .on_conflict_do_nothing(constraint="uq_input_channel_event_key")
            .returning(InputChannelEvent.id)
        )
        return db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def get_event(
        db: Session, event_id: int, *, for_update: bool = False
    ) -> InputChannelEvent | None:
        stmt = select(InputChannelEvent).where(InputChannelEvent.id == event_id)
        if for_update:
            stmt = stmt.with_for_update()
        return db.execute(
            stmt.execution_options(populate_existing=True)
        ).scalar_one_or_none()

    @staticmethod
    def get_event_by_key(
        db: Session, channel_id: int, event_key_hash: str
    ) -> InputChannelEvent | None:
        stmt = select(InputChannelEvent).where(
            InputChannelEvent.input_channel_id == channel_id,
            InputChannelEvent.event_key_hash == event_key_hash,
        )
        return db.execute(
            stmt.execution_options(populate_existing=True)
        ).scalar_one_or_none()

    @staticmethod
    def count_waiting_run_events(db: Session, thread_id: int) -> int:
        """Agent turns still ``queued`` in the thread (the running/replying one does not count)."""
        stmt = select(func.count(InputChannelEvent.id)).where(
            InputChannelEvent.thread_id == thread_id,
            InputChannelEvent.action == ACTION_RUN_AGENT,
            InputChannelEvent.status == STATUS_QUEUED,
        )
        return int(db.execute(stmt).scalar_one())

    @staticmethod
    def transition(
        db: Session,
        event_id: int,
        expected: frozenset[str],
        new: str,
        *,
        now: datetime | None = None,
        **fields: Any,
    ) -> bool:
        """CAS ``UPDATE ... WHERE id AND status IN expected``; ``False`` when it matched nothing (stop).

        A terminal ``new`` clears ``pending_text``/``pending_reply``/``reply_ref`` and sets ``finished_at`` in the
        same statement (the database refuses a terminal row that still carries them).
        """
        if not expected or any(
            new not in EVENT_TRANSITIONS.get(old, frozenset()) for old in expected
        ):
            raise ValueError("invalid input channel event transition")
        values: dict[str, Any] = dict(fields)
        if new in TERMINAL:
            values = {**values, **_NO_PAYLOAD, "finished_at": now or utcnow()}
        values["status"] = new
        stmt = (
            update(InputChannelEvent)
            .where(
                InputChannelEvent.id == event_id,
                InputChannelEvent.status.in_(sorted(expected)),
            )
            .values(**values)
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def fail_unstarted(db: Session, event_id: int, error_code: str, now: datetime) -> bool:
        """One CAS to ``failed``: only while nobody started the event (``queued``/``running``, no
        ``agent_started_at``, no stored reply). Clears the payload and sets ``finished_at`` like any terminal write.
        """
        stmt = (
            update(InputChannelEvent)
            .where(
                InputChannelEvent.id == event_id,
                InputChannelEvent.status.in_(["queued", "running"]),
                InputChannelEvent.agent_started_at.is_(None),
                InputChannelEvent.pending_reply.is_(None),
            )
            .values(status="failed", error_code=error_code, finished_at=now, **_NO_PAYLOAD)
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def get_conversation_session_id(db: Session, conversation_id: int) -> str | None:
        """``Conversation.session_id`` (the checkpoint thread), or ``None`` when the conversation is gone."""
        stmt = select(Conversation.session_id).where(Conversation.conversation_id == conversation_id)
        return db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def conversation_exists(db: Session, conversation_id: int) -> bool:
        stmt = select(Conversation.conversation_id).where(Conversation.conversation_id == conversation_id)
        return db.execute(stmt).first() is not None

    @staticmethod
    def update_fields(
        db: Session, event_id: int, expected: frozenset[str], **fields: Any
    ) -> bool:
        """CAS update of non-state columns (``pending_reply``, ``reply_ref``, counters) of a non-terminal event."""
        stmt = (
            update(InputChannelEvent)
            .where(
                InputChannelEvent.id == event_id,
                InputChannelEvent.status.in_(sorted(expected)),
            )
            .values(**fields)
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def store_pending_reply(
        db: Session,
        event_id: int,
        expected: frozenset[str],
        parts: list[str],
        error_code: str | None,
    ) -> bool:
        """Write the converted reply once: only while ``pending_reply IS NULL`` (never overwrite a stored reply).

        ``False`` when nothing matched: the event moved on, or a reply is already stored (the caller re-reads).
        """
        values: dict[str, Any] = {"pending_reply": list(parts)}
        if error_code:
            values["error_code"] = error_code
        stmt = (
            update(InputChannelEvent)
            .where(
                InputChannelEvent.id == event_id,
                InputChannelEvent.status.in_(sorted(expected)),
                InputChannelEvent.pending_reply.is_(None),
            )
            .values(**values)
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def mark_enqueued(db: Session, event_id: int, now: datetime) -> bool:
        stmt = (
            update(InputChannelEvent)
            .where(
                InputChannelEvent.id == event_id,
                InputChannelEvent.enqueued_at.is_(None),
            )
            .values(enqueued_at=now)
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def cancel_queued_for_channel(db: Session, channel_id: int, now: datetime) -> int:
        """``queued -> cancelled`` for every queued event of the channel (payload cleared); returns the count."""
        stmt = (
            update(InputChannelEvent)
            .where(
                InputChannelEvent.input_channel_id == channel_id,
                InputChannelEvent.status == STATUS_QUEUED,
            )
            .values(status=STATUS_CANCELLED, finished_at=now, **_NO_PAYLOAD)
        )
        return int(db.execute(stmt).rowcount)

    # ------------------------------------------------------------ maintenance

    @staticmethod
    def queued_without_enqueue(
        db: Session, older_than: datetime, limit: int
    ) -> list[Row]:
        """Queued events never confirmed as enqueued: ``(id, input_channel_id, event_key_hash, action, partition_key)``."""
        stmt = (
            select(
                InputChannelEvent.id,
                InputChannelEvent.input_channel_id,
                InputChannelEvent.event_key_hash,
                InputChannelEvent.action,
                InputChannelThread.conversation_key_hash.label("partition_key"),
            )
            .join(
                InputChannelThread, InputChannelThread.id == InputChannelEvent.thread_id
            )
            .where(
                InputChannelEvent.status == STATUS_QUEUED,
                InputChannelEvent.enqueued_at.is_(None),
                InputChannelEvent.received_at < older_than,
            )
            .order_by(InputChannelEvent.received_at, InputChannelEvent.id)
            .limit(limit)
        )
        return list(db.execute(stmt).all())

    @staticmethod
    def non_terminal_events(db: Session, limit: int, after_id: int = 0) -> list[Row]:
        """Open events after ``after_id`` (keyset pagination): ``(id, input_channel_id, event_key_hash)``."""
        stmt = (
            select(
                InputChannelEvent.id,
                InputChannelEvent.input_channel_id,
                InputChannelEvent.event_key_hash,
            )
            .where(
                InputChannelEvent.status.in_(OPEN),
                InputChannelEvent.id > after_id,
            )
            .order_by(InputChannelEvent.id)
            .limit(limit)
        )
        return list(db.execute(stmt).all())

    @staticmethod
    def stuck_events(db: Session, older_than: datetime, limit: int) -> list[int]:
        """Ids of open events received before ``older_than`` (served by the partial index on open events)."""
        stmt = (
            select(InputChannelEvent.id)
            .where(
                InputChannelEvent.status.in_(OPEN),
                InputChannelEvent.received_at < older_than,
            )
            .order_by(InputChannelEvent.received_at, InputChannelEvent.id)
            .limit(limit)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def delete_terminal_before(db: Session, before: datetime, limit: int) -> int:
        """Delete up to ``limit`` terminal events finished before ``before``; returns the count."""
        ids = (
            select(InputChannelEvent.id)
            .where(
                InputChannelEvent.finished_at.is_not(None),
                InputChannelEvent.finished_at < before,
            )
            # Index order (partial index on finished_at), id as tiebreak = a stable lock order between sweepers;
            # SKIP LOCKED: a row another transaction holds is left for the next sweep instead of waited for.
            .order_by(InputChannelEvent.finished_at, InputChannelEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return int(
            db.execute(
                delete(InputChannelEvent).where(InputChannelEvent.id.in_(ids))
            ).rowcount
        )

    # ------------------------------------------------------------------ links

    @staticmethod
    def get_link(
        db: Session, channel_id: int, agent_id: int, key_hash: str
    ) -> InputChannelConversationLink | None:
        stmt = select(InputChannelConversationLink).where(
            InputChannelConversationLink.input_channel_id == channel_id,
            InputChannelConversationLink.agent_id == agent_id,
            InputChannelConversationLink.conversation_key_hash == key_hash,
        )
        return db.execute(
            stmt.execution_options(populate_existing=True)
        ).scalar_one_or_none()

    @staticmethod
    def insert_link_if_absent(
        db: Session,
        *,
        channel_id: int,
        agent_id: int,
        key_hash: str,
        conversation_id: int,
    ) -> int | None:
        stmt = (
            postgresql.insert(InputChannelConversationLink)
            .values(
                input_channel_id=channel_id,
                agent_id=agent_id,
                conversation_key_hash=key_hash,
                conversation_id=conversation_id,
            )
            .on_conflict_do_nothing(constraint="uq_input_channel_link_key")
            .returning(InputChannelConversationLink.id)
        )
        return db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def touch_link(db: Session, link_id: int, expected_conversation_id: int) -> bool:
        """Refresh ``last_used_at`` only while the link still points at the conversation that was read."""
        stmt = (
            update(InputChannelConversationLink)
            .where(
                InputChannelConversationLink.id == link_id,
                InputChannelConversationLink.conversation_id
                == expected_conversation_id,
            )
            .values(last_used_at=func.now())
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def delete_link(db: Session, link_id: int) -> bool:
        return bool(
            db.execute(
                delete(InputChannelConversationLink).where(
                    InputChannelConversationLink.id == link_id
                )
            ).rowcount
        )
