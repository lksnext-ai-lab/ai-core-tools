"""Data access for ``a2a_connection_context`` (remote context ids per conversation and connection).

Every method only flushes; the caller commits. ``upsert`` is meant for the short dedicated session of the
continuity store (step_012): it runs in a savepoint so a vanished parent never poisons that session.
"""

from __future__ import annotations

from models.a2a_connection import A2AConnection, A2AConnectionContext
from models.agent import Agent
from models.conversation import Conversation
from sqlalchemy import String, delete, exists, func, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from utils.db_errors import is_foreign_key_violation
from utils.logger import get_logger

logger = get_logger(__name__)


class A2AConnectionContextRepository:
    @staticmethod
    def get(
        db: Session, conversation_id: int, connection_id: int
    ) -> A2AConnectionContext | None:
        return db.get(A2AConnectionContext, (conversation_id, connection_id))

    @staticmethod
    def get_for_agent(
        db: Session, conversation_id: int, connection_id: int, agent_id: int
    ) -> A2AConnectionContext | None:
        """The row, only when ``conversation_id`` belongs to ``agent_id`` and ``connection_id`` is a
        connection of that agent's App (another agent's conversation or another App's connection: ``None``)."""
        stmt = (
            select(A2AConnectionContext)
            .join(
                Conversation,
                Conversation.conversation_id == A2AConnectionContext.conversation_id,
            )
            .join(Agent, Agent.agent_id == Conversation.agent_id)
            .join(
                A2AConnection,
                (A2AConnection.id == A2AConnectionContext.connection_id)
                & (A2AConnection.app_id == Agent.app_id),
            )
            .where(
                A2AConnectionContext.conversation_id == conversation_id,
                A2AConnectionContext.connection_id == connection_id,
                Conversation.agent_id == agent_id,
            )
        )
        return db.execute(stmt).scalars().first()

    @staticmethod
    def upsert(
        db: Session,
        agent_id: int,
        conversation_id: int,
        connection_id: int,
        remote_context_id: str,
        pending_task_id: str | None = None,
        expected_session_id: str | None = None,
    ) -> bool:
        """Insert or replace the row (last writer wins), tenant-scoped like :meth:`get_for_agent`.

        Best effort: returns ``False`` (and logs ``outcome=parent_gone``) when the conversation is not
        ``agent_id``'s, the connection is not in the agent's App, or either parent was deleted meanwhile.
        When ``expected_session_id`` is given the conversation's current ``session_id`` must equal it (App Chat
        rotates it on reset: a stale turn then writes nothing and ``outcome=stale`` is logged).
        ``updated_at`` is set explicitly: the ORM ``onupdate`` is not applied to a Core upsert. Flush only.
        """
        source = (
            select(
                Conversation.conversation_id,
                A2AConnection.id,
                literal(remote_context_id, String(255)),
                literal(pending_task_id, String(255)),
            )
            .join(Agent, Agent.agent_id == Conversation.agent_id)
            .join(A2AConnection, A2AConnection.app_id == Agent.app_id)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.agent_id == agent_id,
                A2AConnection.id == connection_id,
            )
        )
        if expected_session_id is not None:
            source = source.where(Conversation.session_id == expected_session_id)
        stmt = pg_insert(A2AConnectionContext).from_select(
            [
                "conversation_id",
                "connection_id",
                "remote_context_id",
                "pending_task_id",
            ],
            source,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[
                A2AConnectionContext.conversation_id,
                A2AConnectionContext.connection_id,
            ],
            set_={
                "remote_context_id": stmt.excluded.remote_context_id,
                "pending_task_id": stmt.excluded.pending_task_id,
                "updated_at": func.now(),
            },
        )
        try:
            with (
                db.begin_nested()
            ):  # a failed write must not undo the caller's pending work
                written = db.execute(stmt).rowcount
        except IntegrityError as exc:
            if not is_foreign_key_violation(exc):
                raise
            written = 0
        if not written:
            stale = False
            if expected_session_id is not None:
                current = db.execute(
                    select(Conversation.session_id).where(
                        Conversation.conversation_id == conversation_id,
                        Conversation.agent_id == agent_id,
                    )
                ).scalar_one_or_none()
                stale = current is not None and current != expected_session_id
            logger.info(
                "a2a.client.context outcome=%s", "stale" if stale else "parent_gone"
            )
            return False
        return True

    @staticmethod
    def delete(db: Session, conversation_id: int, connection_id: int) -> None:
        db.execute(
            delete(A2AConnectionContext).where(
                A2AConnectionContext.conversation_id == conversation_id,
                A2AConnectionContext.connection_id == connection_id,
            )
        )
        db.flush()

    @staticmethod
    def delete_for_conversation(db: Session, conversation_id: int) -> int:
        """Drop every row of a conversation (reset). Returns the number of rows deleted."""
        result = db.execute(
            delete(A2AConnectionContext).where(
                A2AConnectionContext.conversation_id == conversation_id
            )
        )
        db.flush()
        return result.rowcount or 0

    @staticmethod
    def delete_for_agent(
        db: Session, agent_id: int, conversation_id: int, connection_id: int
    ) -> int:
        """Delete one row, tenant-scoped like :meth:`get_for_agent` (conversation of the agent, connection of
        its App). Flush only. Returns the number of rows deleted."""
        scoped = (
            select(1)
            .select_from(Conversation)
            .join(Agent, Agent.agent_id == Conversation.agent_id)
            .join(A2AConnection, A2AConnection.app_id == Agent.app_id)
            .where(
                Conversation.conversation_id == conversation_id,
                Conversation.agent_id == agent_id,
                A2AConnection.id == connection_id,
            )
        )
        result = db.execute(
            delete(A2AConnectionContext).where(
                A2AConnectionContext.conversation_id == conversation_id,
                A2AConnectionContext.connection_id == connection_id,
                exists(scoped),
            )
        )
        db.flush()
        return result.rowcount or 0
