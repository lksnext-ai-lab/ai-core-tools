"""Lifecycle purge of input channels (AD-18): conversations, files, checkpoints and the channel rows.

The database cascade removes a channel's threads, links and events and (``Conversation.input_channel_id`` is
ON DELETE CASCADE) its conversation rows, but NOT their checkpoints, files, temp media or sandboxes. After an
agent change a channel's conversations belong to the previous agent, so they are collected by
``input_channel_id`` and never by the channel's current agent.

What is transactional: ONE transaction that (1) locks the channel rows ``FOR UPDATE`` (right after ``SET LOCAL lock_timeout``; lock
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
from collections.abc import Callable
from dataclasses import dataclass

from models.conversation import Conversation
from models.input_channel import InputChannel
from repositories.input_channel_repository import LOCK_TIMEOUT, InputChannelRepository
from services.conversation_service import ConversationService
from services.file_management_service import FileManagementService
from services.input_channels.identity import channel_storage_user_id
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from utils.db_errors import is_lock_timeout

logger = logging.getLogger(__name__)

Thread = tuple[int, str]

# ``LOCK_TIMEOUT`` (imported above) is the longest a purge waits for a row lock: a purge that cannot get its locks
# fails fast and is retryable (it is idempotent) instead of queueing behind a running ingestion step.


class ChannelPurgeBusyError(RuntimeError):
    """The channel rows could not be locked in time; nothing was deleted and the purge can be retried.

    The message is fixed: callers map it to a retryable error (409 on the internal API; agent and App deletion
    fail closed, as for any other purge failure).
    """

    def __init__(self) -> None:
        super().__init__("input channel is busy")


@dataclass(frozen=True)
class _Doomed:
    """Plain data of a deleted conversation, enough for the post-commit cleanup."""

    channel_id: int
    app_id: int
    agent_id: int
    session_id: str
    conversation_id: int


def _purge_rows(db: Session, *criteria, commit: bool = True) -> tuple[int, list[_Doomed]]:
    """Delete the channels matching ``criteria`` and all their conversations in one transaction.

    The lock timeout is local to the transaction. When nothing matched the previous value is put back, so it never
    leaks into the caller's work. With ``commit=False`` and matches, the caller commits (or rolls back), the rows
    stay locked and the timeout stays in force until then.

    Returns:
        ``(channel_count, doomed conversations)``; ``(0, [])`` (nothing locked, nothing deleted) when no
        channel matches, which also makes a repeated purge a no-op.
    """
    try:
        # SET LOCAL lasts until the end of this transaction (it also bounds the deletes below). It must precede
        # the FOR UPDATE, which is why the lock is the second statement.
        previous = InputChannelRepository.swap_local_lock_timeout(db, LOCK_TIMEOUT)
        # Lock the channels (id order) and re-check the criteria under the lock.
        locked = list(
            db.execute(
                select(InputChannel.id, InputChannel.app_id)
                .where(*criteria)
                .order_by(InputChannel.id)
                .with_for_update()
            ).all()
        )
        if not locked:
            InputChannelRepository.restore_lock_timeout(db, previous)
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
        if commit:
            db.commit()
        # commit=False: the timeout stays in force until the caller commits (its follow-up deletes are bounded too).
    except DBAPIError as exc:
        db.rollback()
        if is_lock_timeout(exc):
            raise ChannelPurgeBusyError from None
        raise
    except Exception:
        db.rollback()
        raise
    return len(app_by_channel), doomed


def cleanup_conversation_artifacts(
    db: Session,
    *,
    channel_id: int,
    app_id: int,
    agent_id: int,
    session_id: str,
    conversation_id: int,
    storage: FileManagementService | None = None,
) -> bool:
    """Best-effort removal of the temp media, sandbox and files of ONE deleted conversation (shared by the purge
    and by a turn that outlived its channel, ``orphan_cleanup``). Returns ``False`` when the file deletion failed."""
    try:
        ConversationService.release_resources_by_ids(db, app_id, agent_id, session_id, conversation_id)
        (storage or FileManagementService()).delete_conversation_storage(
            agent_id,
            {"user_id": channel_storage_user_id(channel_id), "app_id": app_id},
            str(conversation_id),
        )
    except Exception as exc:  # noqa: BLE001 - best effort after the commit; the caller counts it
        logger.warning("Input channel artifact cleanup failed: %s", type(exc).__name__)
        return False
    return True


def _cleanup(db: Session, channels: int, doomed: list[_Doomed]) -> list[Thread]:
    """Post-commit best-effort cleanup of media, sandboxes and files; returns the checkpoint threads."""
    storage = FileManagementService()
    failed_files = 0
    for item in doomed:
        if not cleanup_conversation_artifacts(
            db,
            channel_id=item.channel_id,
            app_id=item.app_id,
            agent_id=item.agent_id,
            session_id=item.session_id,
            conversation_id=item.conversation_id,
            storage=storage,
        ):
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


def purge_for_agent_in_transaction(db: Session, agent_id: int) -> Callable[[], None]:
    """Last purge of an agent's channels, inside the caller's transaction (no commit).

    Locks the Agent row ``FOR UPDATE`` first: channel creation and re-binding take ``KEY SHARE`` on it through
    the foreign key, so they either finish before the lock (and are purged here) or wait until the caller's
    commit and then fail on the deleted agent. The caller deletes the agent in the same transaction and commits;
    nothing can bind a channel in between, so no conversation escapes the cleanup.

    Returns:
        ``finalize``: call it AFTER the commit to run the best-effort file/media/checkpoint cleanup. On any
        failure the caller rolls back and refuses the deletion (fail closed).
    """
    try:
        previous = InputChannelRepository.swap_local_lock_timeout(db, LOCK_TIMEOUT)
        InputChannelRepository.lock_agent_row(db, agent_id)
        channels, doomed = _purge_rows(db, InputChannel.agent_id == agent_id, commit=False)
        if not channels:
            # Agent without channels: the caller's statements keep their previous (unbounded) behaviour.
            InputChannelRepository.restore_lock_timeout(db, previous)
    except DBAPIError as exc:
        db.rollback()
        if is_lock_timeout(exc):
            raise ChannelPurgeBusyError from None
        raise

    def finalize() -> None:
        if channels:
            ConversationService.delete_thread_histories_in_background(_cleanup(db, channels, doomed))

    return finalize


def purge_for_app(db: Session, app_id: int) -> None:
    """Purge every channel of ``app_id``, then clean files and checkpoint threads."""
    channels, doomed = _purge_rows(db, InputChannel.app_id == app_id)
    if channels:
        ConversationService.delete_thread_histories_in_background(
            _cleanup(db, channels, doomed)
        )
