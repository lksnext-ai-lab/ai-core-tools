"""Data access of the scheduled maintenance sweep of input channel events (AD-7 (a)-(e)).

Static methods, no commits (the service owns the one-transaction-per-batch rule). Every writer is a compare-and-set
on the open statuses; selections that precede a write lock their rows ``FOR UPDATE SKIP LOCKED`` so two concurrent
sweeps (or a sweep and a turn) never wait for, nor repeat, each other's rows. Terminal writers clear the payload
columns and set ``finished_at`` in the same statement (the privacy CHECK of ``input_channel_event``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

from models.input_channel_runtime import (
    EVENT_OPEN_STATUSES,
    STATUS_CANCELLED,
    STATUS_DISCARDED,
    STATUS_FAILED,
    STATUS_QUEUED,
    InputChannelEvent,
)
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

OPEN = tuple(EVENT_OPEN_STATUSES)
_NO_PAYLOAD: dict[str, Any] = {"pending_text": None, "pending_reply": None, "reply_ref": None}


class OpenEventRef(NamedTuple):
    """What the workflow reconciliation needs of an open event (plain values, detached from the session)."""

    id: int
    input_channel_id: int
    event_key_hash: str
    received_at: datetime
    started_at: datetime | None


class InputChannelMaintenanceRepository:
    @staticmethod
    def cancel_queued_batch(db: Session, now: datetime, limit: int) -> int:
        """``queued -> cancelled`` for up to ``limit`` queued events of any channel (payload cleared)."""
        ids = (
            select(InputChannelEvent.id)
            .where(InputChannelEvent.status == STATUS_QUEUED)
            .order_by(InputChannelEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        stmt = (
            update(InputChannelEvent)
            .where(InputChannelEvent.id.in_(ids), InputChannelEvent.status == STATUS_QUEUED)
            .values(status=STATUS_CANCELLED, finished_at=now, **_NO_PAYLOAD)
        )
        return int(db.execute(stmt).rowcount)

    @staticmethod
    def open_event_refs(db: Session, limit: int, after_id: int) -> list[OpenEventRef]:
        """Open events after ``after_id`` (keyset pagination), oldest id first."""
        stmt = (
            select(
                InputChannelEvent.id,
                InputChannelEvent.input_channel_id,
                InputChannelEvent.event_key_hash,
                InputChannelEvent.received_at,
                InputChannelEvent.started_at,
            )
            .where(InputChannelEvent.status.in_(OPEN), InputChannelEvent.id > after_id)
            .order_by(InputChannelEvent.id)
            .limit(limit)
        )
        return [OpenEventRef(*row) for row in db.execute(stmt).all()]

    @staticmethod
    def stuck_refs(db: Session, older_than: datetime, limit: int) -> list[OpenEventRef]:
        """Open events received before ``older_than``, oldest first (no locks: the writer locks what it changes)."""
        stmt = (
            select(
                InputChannelEvent.id,
                InputChannelEvent.input_channel_id,
                InputChannelEvent.event_key_hash,
                InputChannelEvent.received_at,
                InputChannelEvent.started_at,
            )
            .where(InputChannelEvent.status.in_(OPEN), InputChannelEvent.received_at < older_than)
            .order_by(InputChannelEvent.received_at, InputChannelEvent.id)
            .limit(limit)
        )
        return [OpenEventRef(*row) for row in db.execute(stmt).all()]

    @staticmethod
    def fail_open_events(db: Session, ids: list[int], error_code: str, now: datetime) -> int:
        """CAS ``open -> failed`` with ``error_code`` for the given ids (payload cleared, ``finished_at`` set);
        events that moved on meanwhile, or that another transaction holds, are untouched. Returns how many this
        call failed. Rows are locked in id order (``SKIP LOCKED``) before the update, so two sweepers cannot
        deadlock (40P01)."""
        if not ids:
            return 0
        locked = list(
            db.execute(
                select(InputChannelEvent.id)
                .where(InputChannelEvent.id.in_(ids), InputChannelEvent.status.in_(OPEN))
                .order_by(InputChannelEvent.id)
                .with_for_update(skip_locked=True)
            ).scalars()
        )
        if not locked:
            return 0
        stmt = (
            update(InputChannelEvent)
            .where(InputChannelEvent.id.in_(locked), InputChannelEvent.status.in_(OPEN))
            .values(status=STATUS_FAILED, error_code=error_code, finished_at=now, **_NO_PAYLOAD)
        )
        return int(db.execute(stmt).rowcount)

    @staticmethod
    def mark_enqueued_batch(db: Session, ids: list[int], now: datetime) -> int:
        """CAS ``enqueued_at IS NULL -> now`` for the given ids in ONE statement per call (rows locked in id order,
        ``SKIP LOCKED``, like ``fail_open_events``); rows already marked or held elsewhere are untouched. Returns
        how many this call marked."""
        if not ids:
            return 0
        locked = list(
            db.execute(
                select(InputChannelEvent.id)
                .where(InputChannelEvent.id.in_(ids), InputChannelEvent.enqueued_at.is_(None))
                .order_by(InputChannelEvent.id)
                .with_for_update(skip_locked=True)
            ).scalars()
        )
        if not locked:
            return 0
        stmt = (
            update(InputChannelEvent)
            .where(InputChannelEvent.id.in_(locked), InputChannelEvent.enqueued_at.is_(None))
            .values(enqueued_at=now)
        )
        return int(db.execute(stmt).rowcount)

    @staticmethod
    def delete_discarded_notices_before(
        db: Session, notice_key: str, before: datetime, limit: int
    ) -> int:
        """Delete up to ``limit`` ``discarded`` events of ``notice_key`` finished before ``before``."""
        ids = (
            select(InputChannelEvent.id)
            .where(
                InputChannelEvent.status == STATUS_DISCARDED,
                InputChannelEvent.notice_key == notice_key,
                InputChannelEvent.finished_at < before,
            )
            .order_by(InputChannelEvent.finished_at, InputChannelEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return int(db.execute(delete(InputChannelEvent).where(InputChannelEvent.id.in_(ids))).rowcount)
