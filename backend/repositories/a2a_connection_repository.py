"""Data access for A2A connections and their agent links. Every query is scoped by ``app_id``.

Commit style: every write method only flushes; the calling service owns the transaction and commits.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from models.a2a_connection import A2AConnection, AgentA2AConnection
from models.agent import AGENT_KIND_INTERNAL_CHAT, Agent
from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from utils.db_errors import is_foreign_key_violation
from utils.logger import get_logger

logger = get_logger(__name__)


class A2AConnectionRepository:
    @staticmethod
    def links_with_connections_for_agent(db: Session, agent_id: int) -> list[A2AConnection]:
        """The connections linked to ``agent_id`` in ONE query (join); the caller orders."""
        stmt = (
            select(A2AConnection)
            .join(AgentA2AConnection, AgentA2AConnection.connection_id == A2AConnection.id)
            .where(AgentA2AConnection.agent_id == agent_id)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def list_by_app(db: Session, app_id: int) -> list[A2AConnection]:
        stmt = (
            select(A2AConnection)
            .where(A2AConnection.app_id == app_id)
            .order_by(A2AConnection.name)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def get(db: Session, app_id: int, connection_id: int) -> A2AConnection | None:
        """The connection, or ``None`` when it does not exist in ``app_id`` (another App's id too)."""
        stmt = select(A2AConnection).where(
            A2AConnection.id == connection_id, A2AConnection.app_id == app_id
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def get_by_name(db: Session, app_id: int, name: str) -> A2AConnection | None:
        stmt = select(A2AConnection).where(
            A2AConnection.app_id == app_id, A2AConnection.name == name
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def get_by_tool_name(
        db: Session, app_id: int, tool_name: str
    ) -> A2AConnection | None:
        stmt = select(A2AConnection).where(
            A2AConnection.app_id == app_id, A2AConnection.tool_name == tool_name
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def find_name_conflict(
        db: Session,
        app_id: int,
        name: str,
        tool_name: str,
        exclude_id: int | None = None,
    ) -> A2AConnection | None:
        """The connection of ``app_id`` that already holds ``name`` or ``tool_name`` (ignoring ``exclude_id``)."""
        stmt = select(A2AConnection).where(
            A2AConnection.app_id == app_id,
            or_(A2AConnection.name == name, A2AConnection.tool_name == tool_name),
        )
        if exclude_id is not None:
            stmt = stmt.where(A2AConnection.id != exclude_id)
        # A same-name row wins over a mere tool-name collision (what an override must target).
        stmt = stmt.order_by((A2AConnection.name == name).desc(), A2AConnection.id)
        return db.execute(stmt).scalars().first()

    @staticmethod
    def create(db: Session, connection: A2AConnection) -> A2AConnection:
        """Add and flush (assigns the id); the caller commits."""
        db.add(connection)
        db.flush()
        return connection

    @staticmethod
    def update_if_unchanged(
        db: Session,
        app_id: int,
        connection_id: int,
        expected_update_date: datetime | None,
        values: dict[str, Any],
    ) -> int:
        """Compare-and-set ``UPDATE``: applies ``values`` only while ``update_date`` still equals
        ``expected_update_date``. Returns the matched row count (0 = changed or gone). Flush only.

        ``update_date`` is set to ``clock_timestamp()`` so every write gets a distinct value, also inside
        one transaction. The statement runs in a savepoint: an ``IntegrityError`` leaves the session usable.
        """
        current = (
            A2AConnection.update_date.is_(None)
            if expected_update_date is None
            else A2AConnection.update_date == expected_update_date
        )
        stmt = (
            update(A2AConnection)
            .where(
                A2AConnection.id == connection_id,
                A2AConnection.app_id == app_id,
                current,
            )
            .values(**values, update_date=func.clock_timestamp())
        )
        with db.begin_nested():
            return db.execute(stmt).rowcount

    @staticmethod
    def delete(db: Session, connection: A2AConnection) -> None:
        """Delete the row (links and context rows go by FK cascade); the caller commits."""
        db.delete(connection)
        db.flush()

    @staticmethod
    def valid_ids_for_app(db: Session, ids: Iterable[int], app_id: int) -> set[int]:
        """The subset of ``ids`` that are connections of ``app_id`` (foreign / unknown ids dropped)."""
        wanted = set(ids)
        if not wanted:
            return set()
        stmt = select(A2AConnection.id).where(
            A2AConnection.id.in_(wanted), A2AConnection.app_id == app_id
        )
        return set(db.execute(stmt).scalars())

    @staticmethod
    def used_by(db: Session, app_id: int, connection_id: int) -> list[tuple[int, str]]:
        """``(agent_id, name)`` of the agents linked to the connection (internal chat agents excluded)."""
        stmt = (
            select(Agent.agent_id, Agent.name)
            .join(AgentA2AConnection, AgentA2AConnection.agent_id == Agent.agent_id)
            .join(A2AConnection, A2AConnection.id == AgentA2AConnection.connection_id)
            .where(
                A2AConnection.id == connection_id,
                A2AConnection.app_id == app_id,
                Agent.app_id == app_id,
                Agent.kind != AGENT_KIND_INTERNAL_CHAT,
            )
            .order_by(Agent.name, Agent.agent_id)
        )
        return [(row[0], row[1]) for row in db.execute(stmt)]

    @staticmethod
    def usage_count(db: Session, app_id: int, connection_id: int) -> int:
        """Number of agents linked to one connection (internal chat agents excluded)."""
        return len(A2AConnectionRepository.used_by(db, app_id, connection_id))

    @staticmethod
    def usage_counts(db: Session, app_id: int) -> dict[int, int]:
        """``{connection_id: number of linked agents}`` for the App (internal chat agents excluded)."""
        stmt = (
            select(
                AgentA2AConnection.connection_id,
                func.count(AgentA2AConnection.agent_id),
            )
            .join(A2AConnection, A2AConnection.id == AgentA2AConnection.connection_id)
            .join(Agent, Agent.agent_id == AgentA2AConnection.agent_id)
            .where(
                A2AConnection.app_id == app_id,
                Agent.app_id == app_id,
                Agent.kind != AGENT_KIND_INTERNAL_CHAT,
            )
            .group_by(AgentA2AConnection.connection_id)
        )
        return {row[0]: row[1] for row in db.execute(stmt)}

    @staticmethod
    def links_for_agent(db: Session, agent_id: int) -> list[int]:
        stmt = (
            select(AgentA2AConnection.connection_id)
            .where(AgentA2AConnection.agent_id == agent_id)
            .order_by(AgentA2AConnection.connection_id)
        )
        return list(db.execute(stmt).scalars())

    @staticmethod
    def agent_app_id(db: Session, agent_id: int) -> int | None:
        """The App of an agent (``None`` when the agent does not exist)."""
        return db.execute(
            select(Agent.app_id).where(Agent.agent_id == agent_id)
        ).scalar_one_or_none()

    @staticmethod
    def replace_links_for_agent(db: Session, agent_id: int, ids: Iterable[int]) -> bool:
        """Make ``ids`` the agent's links. Pure data access: no ownership validation, flush only.

        ``A2AConnectionService.link_to_agent`` owns the rule that every id is a connection of the agent's
        own App, and commits. The agent row is locked (``FOR UPDATE``) so concurrent replaces for the same
        agent serialise. Pending caller changes are flushed first, so a failure here is never theirs.

        Returns:
            ``True`` when written; ``False`` when the agent or a connection no longer exists (FK violation,
            nothing written, the caller's other work intact).

        Raises:
            IntegrityError: any other integrity failure (e.g. a unique violation, which the lock should
                make impossible); the service maps it to a conflict.
        """
        wanted = sorted(set(ids))
        locked = db.execute(
            select(Agent.agent_id).where(Agent.agent_id == agent_id).with_for_update()
        ).first()
        if locked is None:
            return False
        db.flush()
        try:
            with db.begin_nested():
                if wanted:
                    # Lock the target rows in id order (KEY SHARE: blocks their deletion, not other
                    # linkers) so concurrent replaces cannot deadlock on the FK checks.
                    locked_ids = (
                        db.execute(
                            select(A2AConnection.id)
                            .where(A2AConnection.id.in_(wanted))
                            .order_by(A2AConnection.id)
                            .with_for_update(key_share=True)
                        )
                        .scalars()
                        .all()
                    )
                    if len(locked_ids) != len(wanted):
                        return False
                db.execute(
                    delete(AgentA2AConnection).where(
                        AgentA2AConnection.agent_id == agent_id
                    )
                )
                if wanted:
                    db.execute(
                        insert(AgentA2AConnection),
                        [
                            {"agent_id": agent_id, "connection_id": cid}
                            for cid in wanted
                        ],
                    )
        except IntegrityError as exc:
            if not is_foreign_key_violation(exc):
                raise
            logger.info("a2a.client.links outcome=parent_gone")
            return False
        return True
