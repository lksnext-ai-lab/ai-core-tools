"""Data access for input channels. Every app-facing query is scoped by ``app_id``.

Commit style (as ``A2AConnectionRepository``): ``create``/``save``/``delete`` only flush; the caller commits,
and rolls back on ``IntegrityError``. ``credentials`` are never set here: the channel service assigns the
attribute before ``create``/``save``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from models.agent import Agent
from models.app import App
from models.input_channel import InputChannel
from models.ocr_agent import OCRAgent
from repositories.agent_repository import AgentRepository
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, joinedload, selectinload

# Longest a request waits for a row lock taken by the channel code (purge, App lock of a creation, re-read before a
# write). Fixed on purpose: a contended lock fails fast as a retryable 409 instead of queueing behind another writer.
LOCK_TIMEOUT = "5s"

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
    def get_for_app(
        db: Session, app_id: int, channel_id: int, *, for_update: bool = False
    ) -> InputChannel | None:
        """The channel, or ``None`` when it does not exist in ``app_id`` (another App's id too).

        ``for_update`` takes ``FOR NO KEY UPDATE`` (re-read before a write that follows a network wait).
        """
        stmt = select(InputChannel).where(
            InputChannel.id == channel_id, InputChannel.app_id == app_id
        )
        if for_update:
            InputChannelRepository.set_local_lock_timeout(db)
            stmt = stmt.with_for_update(key_share=True).execution_options(
                populate_existing=True
            )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def get_by_public_id(
        db: Session, public_id: str, *, with_relations: bool = True
    ) -> InputChannel | None:
        """The channel addressed by its public (webhook) id; its agent and App are eager-loaded unless
        ``with_relations`` is False (the webhook re-queries the agent through the eligibility clause anyway)."""
        stmt = select(InputChannel).where(InputChannel.public_id == public_id)
        if with_relations:
            stmt = stmt.options(
                joinedload(InputChannel.agent), joinedload(InputChannel.app)
            )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def get_by_id(db: Session, channel_id: int) -> InputChannel | None:
        """The channel by primary key, fresh from the database (no relations, no lock)."""
        stmt = select(InputChannel).where(InputChannel.id == channel_id)
        return db.execute(
            stmt.execution_options(populate_existing=True)
        ).scalar_one_or_none()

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

    @staticmethod
    def touch_last_event_if_stale(
        db: Session, channel_id: int, now: datetime, min_interval: timedelta
    ) -> bool:
        """Set ``last_event_at`` only when it is NULL or older than ``min_interval`` (one atomic conditional UPDATE).

        Flush only, no commit. Bounds the writes (and row-lock traffic) the webhook causes to one per channel and
        interval instead of one per message.

        Returns:
            True when the row was written.
        """
        stmt = (
            update(InputChannel)
            .where(
                InputChannel.id == channel_id,
                or_(
                    InputChannel.last_event_at.is_(None),
                    InputChannel.last_event_at < now - min_interval,
                ),
            )
            .values(last_event_at=now)
        )
        return bool(db.execute(stmt).rowcount)

    @staticmethod
    def set_local_lock_timeout(db: Session, value: str | None = None) -> None:
        """Bound row-lock waits for the rest of the current transaction (one round trip).

        ``set_config(..., true)`` is ``SET LOCAL`` without raw SQL: it lapses at commit/rollback. A caller that
        keeps using the transaction afterwards and needs the previous value uses :meth:`swap_local_lock_timeout`.
        """
        db.execute(select(func.set_config("lock_timeout", value or LOCK_TIMEOUT, True)))

    @staticmethod
    def swap_local_lock_timeout(db: Session, value: str | None = None) -> str:
        """Like :meth:`set_local_lock_timeout` but returns the previous setting, for
        :meth:`restore_lock_timeout`."""
        previous = db.execute(select(func.current_setting("lock_timeout"))).scalar_one()
        InputChannelRepository.set_local_lock_timeout(db, value)
        return str(previous)

    @staticmethod
    def restore_lock_timeout(db: Session, previous: str) -> None:
        db.execute(select(func.set_config("lock_timeout", previous, True)))

    @staticmethod
    def lock_agent_row(db: Session, agent_id: int) -> bool:
        """``FOR UPDATE`` on the Agent row: serialises against channel inserts/updates (FK ``KEY SHARE``)."""
        stmt = select(Agent.agent_id).where(Agent.agent_id == agent_id).with_for_update()
        return db.execute(stmt).scalar_one_or_none() is not None

    @staticmethod
    def lock_app_and_count(db: Session, app_id: int) -> int | None:
        """Lock the App row (``FOR NO KEY UPDATE``) and return its channel count; ``None`` if the App is gone.

        The lock serialises concurrent creations in the same App until the caller commits, so the cap check
        that follows cannot be raced. It does not block the foreign-key checks of other writers (``KEY SHARE``).
        """
        InputChannelRepository.set_local_lock_timeout(db)
        locked = db.execute(
            select(App.app_id).where(App.app_id == app_id).with_for_update(key_share=True)
        ).scalar_one_or_none()
        if locked is None:
            return None
        return InputChannelRepository.count_for_app(db, app_id)

    @staticmethod
    def count_for_app(db: Session, app_id: int) -> int:
        stmt = select(func.count(InputChannel.id)).where(InputChannel.app_id == app_id)
        return int(db.execute(stmt).scalar_one())

    @staticmethod
    def name_exists(
        db: Session, app_id: int, name: str, *, exclude_id: int | None = None
    ) -> bool:
        stmt = select(InputChannel.id).where(
            InputChannel.app_id == app_id, InputChannel.name == name
        )
        if exclude_id is not None:
            stmt = stmt.where(InputChannel.id != exclude_id)
        return db.execute(stmt.limit(1)).first() is not None

    @staticmethod
    def _eligible_agents_clause(app_id: int) -> tuple:
        """THE eligibility rule for a channel's agent: of ``app_id``, visible (not the hidden App Chat agent), not OCR.

        Every lookup and listing of eligible agents goes through this clause.
        """
        return (
            Agent.app_id == app_id,
            AgentRepository.visible_agents_clause(),
            Agent.type != OCRAgent.__mapper__.polymorphic_identity,
        )

    @staticmethod
    def get_eligible_agent(db: Session, app_id: int, agent_id: int) -> Agent | None:
        """The agent when a channel of ``app_id`` may be bound to it, else ``None``."""
        stmt = select(Agent).where(
            Agent.agent_id == agent_id, *InputChannelRepository._eligible_agents_clause(app_id)
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def list_eligible_agents(db: Session, app_id: int) -> list[Agent]:
        """Eligible agents with the associations that tell which tools they use (no N+1)."""
        stmt = (
            select(Agent)
            .options(
                selectinload(Agent.mcp_associations),
                selectinload(Agent.a2a_associations),
                selectinload(Agent.tool_associations),
            )
            .where(*InputChannelRepository._eligible_agents_clause(app_id))
            .order_by(Agent.name, Agent.agent_id)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def agent_names(db: Session, agent_ids: set[int]) -> dict[int, str]:
        """``{agent_id: name}`` for the given ids (empty input, no query)."""
        if not agent_ids:
            return {}
        rows = db.execute(
            select(Agent.agent_id, Agent.name).where(Agent.agent_id.in_(agent_ids))
        ).all()
        return {row.agent_id: row.name for row in rows}
