"""Clean up after a turn whose channel was purged while the agent was running (AD-18, the "known gap" of purge.py).

The purge deletes a channel, its events and its conversations and then their files and checkpoints. A turn that
was already running keeps writing: the agent run creates (or re-creates) the checkpoints of its thread and may
write files for a conversation that no longer exists. Right after the agent step the turn asks
:func:`discard_if_orphaned`. The turn is an orphan ONLY when its conversation row is gone: then the thread
checkpoint, the conversation files and the media/sandbox it left behind are removed (same helper as the purge).
When only the event is gone (e.g. retention) the conversation is alive and nothing is deleted. Best effort and
idempotent; only class names are logged.
"""

from __future__ import annotations

from db.database import SessionLocal
from repositories.input_channel_repository import InputChannelRepository
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.conversation_service import ConversationService
from services.input_channels.agent_turn import TurnPlan
from services.input_channels.purge import cleanup_conversation_artifacts
from starlette.concurrency import run_in_threadpool
from utils.logger import get_logger

logger = get_logger(__name__)


def _conversation_gone(conversation_id: int) -> bool:
    db = SessionLocal()
    try:
        InputChannelRepository.set_local_lock_timeout(db)
        return not Repo.conversation_exists(db, conversation_id)
    finally:
        db.close()


def _delete_artifacts(plan: TurnPlan) -> None:
    runtime = plan.runtime
    db = SessionLocal()
    try:
        cleanup_conversation_artifacts(
            db,
            channel_id=runtime.channel_id,
            app_id=runtime.app_id,
            agent_id=runtime.agent_id,
            session_id=plan.session_id,
            conversation_id=plan.conversation_id,
        )
    finally:
        db.close()


async def discard_if_orphaned(plan: TurnPlan) -> bool:
    """Delete the thread checkpoint and the files of ``plan``'s conversation when that conversation was purged.

    Returns:
        ``True`` when the conversation is gone (the caller sends nothing and stores nothing), ``False`` otherwise
        (also when the check itself failed: the normal path then fails on its own).
    """
    try:
        gone = await run_in_threadpool(_conversation_gone, plan.conversation_id)
    except Exception as exc:  # noqa: BLE001 - the regular path reports a broken database
        logger.warning("Input channel orphan check failed: %s", type(exc).__name__)
        return False
    if not gone:
        return False
    try:
        await run_in_threadpool(_delete_artifacts, plan)
    except Exception as exc:  # noqa: BLE001 - best effort
        logger.warning(
            "Input channel orphan file cleanup failed: %s", type(exc).__name__
        )
    if plan.session_id:
        await ConversationService.delete_thread_history(
            plan.runtime.agent_id, plan.session_id
        )
    logger.info("Input channel turn outlived its channel: checkpoint and files removed")
    return True
