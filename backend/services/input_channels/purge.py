"""Lifecycle purge of input channels (AD-18): conversations, files, checkpoints and the channel rows.

The database cascade removes a channel's threads, links and events and (``Conversation.input_channel_id`` is
ON DELETE CASCADE) its conversation rows, but NOT their checkpoints, files, temp media or sandboxes. After an
agent change a channel's conversations belong to the previous agent, so they are collected by
``input_channel_id`` and never by the channel's current agent.

What is transactional: ONE transaction that (1) locks the channel rows ``FOR UPDATE`` (first statement; lock
order is channel first, then children, AD-8; this blocks ingestion's ``FOR KEY SHARE`` so no conversation can
be bound meanwhile, and re-checks under the lock that each channel still matches the agent/App filter),
(2) collects plain data of their conversations, (3) bulk-deletes the conversations and then the channels.
It commits once and rolls back on failure (nothing is deleted).

What is best effort and runs only AFTER the commit, on detached data (no row locks, no ORM objects): temp
media and sandbox release (it may commit and call the network), conversation files, LangGraph checkpoints.
A failure there is logged and never undoes the purge; the data is then orphaned.

Known gap (shared with scheduled tasks): a turn still running when the purge commits can write checkpoints
or files for a conversation that no longer exists; they stay orphaned until a global sweep. Not handled here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from models.conversation import Conversation
from models.input_channel import InputChannel
from services.conversation_service import ConversationService
from services.file_management_service import FileManagementService
from services.input_channels.identity import channel_storage_user_id
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

Thread = tuple[int, str]


@dataclass(frozen=True)
class _Doomed:
    """Plain data of a deleted conversation, enough for the post-commit cleanup."""

    channel_id: int
    app_id: int
    agent_id: int
    session_id: str
    conversation_id: int


def _purge_rows(db: Session, *criteria) -> tuple[int, list[_Doomed]]:
    """Delete the channels matching ``criteria`` and all their conversations in one transaction.

    Returns:
        ``(channel_count, doomed conversations)``; ``(0, [])`` (nothing locked, nothing deleted) when no
        channel matches, which also makes a repeated purge a no-op.
    """
    try:
        # First statement: lock the channels (id order) and re-check the criteria under the lock.
        locked = list(
            db.execute(
                select(InputChannel.id, InputChannel.app_id)
                .where(*criteria)
                .order_by(InputChannel.id)
                .with_for_update()
            ).all()
        )
        if not locked:
            return 0, []
        app_by_channel = {row.id: row.app_id for row in locked}
        rows = db.execute(
            select(
                Conversation.conversation_id,
                Conversation.agent_id,
                Conversation.session_id,
                Conversation.input_channel_id,
            ).where(Conversation.input_channel_id.in_(list(app_by_channel)))
        ).all()
        doomed = [
            _Doomed(
                r.input_channel_id,
                app_by_channel[r.input_channel_id],
                r.agent_id,
                r.session_id,
                r.conversation_id,
            )
            for r in rows
        ]
        if doomed:
            db.execute(
                delete(Conversation).where(
                    Conversation.conversation_id.in_(
                        [d.conversation_id for d in doomed]
                    )
                )
            )
        # Threads, links and events cascade in the database.
        db.execute(
            delete(InputChannel).where(InputChannel.id.in_(list(app_by_channel)))
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(app_by_channel), doomed


def _cleanup(db: Session, channels: int, doomed: list[_Doomed]) -> list[Thread]:
    """Post-commit best-effort cleanup of media, sandboxes and files; returns the checkpoint threads."""
    storage = FileManagementService()
    failed_files = 0
    for item in doomed:
        ConversationService.release_resources_by_ids(
            db, item.app_id, item.agent_id, item.session_id, item.conversation_id
        )
        try:
            storage.delete_conversation_storage(
                item.agent_id,
                {
                    "user_id": channel_storage_user_id(item.channel_id),
                    "app_id": item.app_id,
                },
                str(item.conversation_id),
            )
        except Exception:  # noqa: BLE001 - best effort after the commit; counted and logged below
            failed_files += 1
    threads = list(dict.fromkeys((d.agent_id, d.session_id) for d in doomed))
    logger.info(
        "Input channel purge: channels=%d conversations=%d threads=%d",
        channels,
        len(doomed),
        len(threads),
    )
    if failed_files:
        logger.warning("Input channel purge: failed file deletions=%d", failed_files)
    return threads


def purge_channel(db: Session, channel: InputChannel) -> list[Thread]:
    """Delete a channel with all its conversations (of any agent), files and event rows.

    The instance must not be reused afterwards (its row is gone and it is expired by the commit); only its
    id and App id are read, before anything is deleted. Idempotent: an already-deleted channel returns ``[]``.

    Returns:
        The distinct ``(agent_id, session_id)`` checkpointer threads, after the commit and file cleanup; the
        caller hands them to ``ConversationService.delete_thread_histories_in_background`` (or awaits
        ``delete_thread_history``).
    """
    channel_id = channel.id
    channels, doomed = _purge_rows(db, InputChannel.id == channel_id)
    return _cleanup(db, channels, doomed) if channels else []


def purge_for_agent(db: Session, agent_id: int) -> None:
    """Purge every channel currently bound to ``agent_id``, then clean files and checkpoint threads."""
    channels, doomed = _purge_rows(db, InputChannel.agent_id == agent_id)
    if channels:
        ConversationService.delete_thread_histories_in_background(
            _cleanup(db, channels, doomed)
        )


def purge_for_app(db: Session, app_id: int) -> None:
    """Purge every channel of ``app_id``, then clean files and checkpoint threads."""
    channels, doomed = _purge_rows(db, InputChannel.app_id == app_id)
    if channels:
        ConversationService.delete_thread_histories_in_background(
            _cleanup(db, channels, doomed)
        )
