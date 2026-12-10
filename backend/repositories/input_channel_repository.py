"""Data access for input channels. Every app-facing query is scoped by ``app_id``.

Commit style (as ``A2AConnectionRepository``): ``create``/``save``/``delete`` only flush; the caller commits,
and rolls back on ``IntegrityError``. ``credentials`` are never set here: the channel service assigns the
attribute before ``create``/``save``.
"""

from __future__ import annotations

from typing import Any

from models.input_channel import InputChannel
from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload

# The only columns ``touch_status`` may write (runtime status, never configuration or secrets).
STATUS_FIELDS = frozenset(
    {
        "last_event_at",
        "last_reply_at",
        "last_error_code",
        "last_error_at",
        "warning_code",
        "updated_at",
    }
)


class InputChannelRepository:
    @staticmethod
    def get_for_app(db: Session, app_id: int, channel_id: int) -> InputChannel | None:
        """The channel, or ``None`` when it does not exist in ``app_id`` (another App's id too)."""
        stmt = select(InputChannel).where(
            InputChannel.id == channel_id, InputChannel.app_id == app_id
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def get_by_public_id(db: Session, public_id: str) -> InputChannel | None:
        """The channel addressed by its public (webhook) id, with its agent and App eager-loaded."""
        stmt = (
            select(InputChannel)
            .options(joinedload(InputChannel.agent), joinedload(InputChannel.app))
            .where(InputChannel.public_id == public_id)
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def list_for_app(db: Session, app_id: int) -> list[InputChannel]:
        stmt = (
            select(InputChannel)
            .where(InputChannel.app_id == app_id)
            .order_by(InputChannel.name, InputChannel.id)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def list_ids_for_agent(db: Session, agent_id: int) -> list[int]:
        stmt = (
            select(InputChannel.id)
            .where(InputChannel.agent_id == agent_id)
            .order_by(InputChannel.id)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def list_ids_for_app(db: Session, app_id: int) -> list[int]:
        stmt = (
            select(InputChannel.id)
            .where(InputChannel.app_id == app_id)
            .order_by(InputChannel.id)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def create(db: Session, channel: InputChannel) -> InputChannel:
        """Insert and flush (assigns the id); the caller commits."""
        db.add(channel)
        db.flush()
        return channel

    @staticmethod
    def save(db: Session, channel: InputChannel) -> InputChannel:
        """Flush pending changes of a loaded channel; the caller commits."""
        db.add(channel)
        db.flush()
        return channel

    @staticmethod
    def delete(db: Session, channel: InputChannel) -> None:
        """Delete the channel (threads, links and events cascade in the database); the caller commits."""
        db.delete(channel)
        db.flush()

    @staticmethod
    def touch_status(db: Session, channel_id: int, **fields: Any) -> bool:
        """Partial UPDATE of runtime status columns (``STATUS_FIELDS``); flush only, no commit.

        Returns:
            True when the channel still exists.

        Raises:
            ValueError: a field is not in ``STATUS_FIELDS``.
        """
        unknown = set(fields) - STATUS_FIELDS
        if unknown:
            raise ValueError(f"unsupported channel fields: {sorted(unknown)}")
        if not fields:
            return True
        result = db.execute(
            update(InputChannel).where(InputChannel.id == channel_id).values(**fields)
        )
        return bool(result.rowcount)
