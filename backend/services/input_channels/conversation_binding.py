"""External conversation -> Mattin ``Conversation`` (FR-5), idempotent and safe under concurrency.

One transaction per attempt, global lock order Agent -> ``input_channel`` -> children:
``Agent FOR KEY SHARE`` (the Conversation insert takes ``KEY SHARE`` on the agent through its foreign key, so the
agent is locked first, as ``AgentService.delete_agent`` locks it ``FOR UPDATE`` before the channels), then
``input_channel FOR KEY SHARE``, then the thread ``FOR UPDATE`` (serialises binds of one external conversation).
The Conversation and its link are inserted in the SAME transaction (``commit=False``), so a crash or a lost race
never leaves a conversation without link. Pattern of ``a2a_server.context_binding_service._try_bind_once``: an
optimistic attempt that re-reads on conflict, bounded retries.

A foreign-key violation (channel or agent deleted meanwhile) means the turn is cancelled
(:class:`ConversationBindCancelled`); a lock timeout or deadlock is :class:`RuntimeBusyError` (retryable).
"""

from __future__ import annotations

from typing import Any

from models.conversation import ConversationSource
from models.input_channel import InputChannel
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.conversation_service import ConversationService
from services.input_channels.runtime_errors import (
    ConversationBindCancelled,
    ConversationBindFailed,
    raise_if_busy,
)
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from utils.db_errors import is_foreign_key_violation
from utils.logger import get_logger

logger = get_logger(__name__)

_MAX_BIND_ATTEMPTS = 4


def _try_bind_once(
    db: Session, channel_id: int, key_hash: str, user_context: dict[str, Any]
) -> int | None:
    """One attempt; the conversation id, or ``None`` when concurrent state changed and the caller must retry."""
    InputChannelRepository.set_local_lock_timeout(db)
    agent_id = Repo.get_channel_agent_id(db, channel_id)
    if agent_id is None:
        raise ConversationBindCancelled
    if not Repo.lock_agent_share(db, agent_id):
        # The agent is gone. If the channel was re-assigned meanwhile, retry with its new agent; else stop.
        if Repo.get_channel_agent_id(db, channel_id) not in (None, agent_id):
            return None
        raise ConversationBindCancelled
    locked_agent_id = Repo.lock_channel_share(db, channel_id)
    if locked_agent_id is None:
        raise ConversationBindCancelled
    if locked_agent_id != agent_id:
        # The channel was re-assigned between the read and the lock: retry, locking the new agent first.
        return None
    Repo.get_or_lock_thread(db, channel_id, key_hash)
    link = Repo.get_link(db, channel_id, agent_id, key_hash)
    if link is not None:
        conversation_id = link.conversation_id
        if Repo.touch_link(db, link.id, conversation_id):
            return conversation_id
        # The link vanished with its conversation: re-read and create a new one.
        return None
    conversation = ConversationService.create_conversation(
        db,
        agent_id=agent_id,
        user_context=user_context,
        title=None,
        source=ConversationSource.INPUT_CHANNEL,
        auto_title=False,
        commit=False,
        input_channel_id=channel_id,
    )
    conversation_id = conversation.conversation_id
    inserted = Repo.insert_link_if_absent(
        db,
        channel_id=channel_id,
        agent_id=agent_id,
        key_hash=key_hash,
        conversation_id=conversation_id,
    )
    if inserted is None:
        # Lost the race (cannot happen under the thread lock): the caller rolls our conversation back and retries.
        return None
    return conversation_id


def bind_conversation(
    db: Session,
    *,
    channel: InputChannel,
    conversation_key_hash: str,
    user_context: dict[str, Any],
) -> int:
    """Resolve the Mattin conversation of an external conversation, creating it (and its link) if needed.

    The link is keyed by ``(channel, current agent, key)``: after the channel's agent changes the next turn gets a
    new conversation of the new agent and the old one is kept (AC-18). A recovered execution reuses the link.

    Args:
        db: Dedicated session; this function commits (or rolls back) its own transactions.
        channel: The channel (only its id is read).
        conversation_key_hash: ``hashing.conversation_key_hash`` of the external conversation.
        user_context: ``identity.channel_user_context`` result.

    Returns:
        The ``Conversation`` id.

    Raises:
        ConversationBindCancelled: the channel or its agent no longer exists.
        RuntimeBusyError: lock timeout or deadlock; nothing was written, retry later.
        ConversationBindFailed: no convergence after the bounded attempts.
    """
    channel_id = channel.id
    for _ in range(_MAX_BIND_ATTEMPTS):
        try:
            conversation_id = _try_bind_once(
                db, channel_id, conversation_key_hash, user_context
            )
            if conversation_id is not None:
                db.commit()
                return conversation_id
            db.rollback()
        except IntegrityError as exc:
            db.rollback()
            if is_foreign_key_violation(exc):
                raise ConversationBindCancelled from None
            raise_if_busy(exc)
            logger.warning("Input channel binding conflict: %s", type(exc).__name__)
        except DBAPIError as exc:
            db.rollback()
            raise_if_busy(exc)
            raise
        except Exception:
            db.rollback()
            raise
    logger.error("Input channel binding did not converge: channel_id=%s", channel_id)
    raise ConversationBindFailed
