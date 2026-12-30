"""Chat histories deleted from a worker thread (app and user deletion) are really deleted.

A real checkpointer on the test database: its lock and pool only work on the event loop that opened them.
"""

import asyncio
import threading

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from services.agent_cache_service import CheckpointerCacheService
from services.conversation_service import ConversationService

THREADS = [(987001, "history_a"), (987001, "history_b"), (987002, "history_c")]


def _config(agent_id, session_id):
    return {"configurable": {"thread_id": f"thread_{agent_id}_{session_id}", "checkpoint_ns": ""}}


async def _remaining(saver):
    return [thread for thread in THREADS if await saver.aget_tuple(_config(*thread)) is not None]


@pytest.fixture
async def saver(test_engine, monkeypatch):
    url = test_engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    monkeypatch.setattr(CheckpointerCacheService, "_db_uri", url)
    await CheckpointerCacheService.initialize_pool()
    checkpointer = await CheckpointerCacheService.get_async_checkpointer()
    try:
        for thread in THREADS:
            await checkpointer.aput(_config(*thread), empty_checkpoint(), {}, {})
        yield checkpointer
    finally:
        for agent_id, session_id in THREADS:
            await checkpointer.adelete_thread(f"thread_{agent_id}_{session_id}")
        await CheckpointerCacheService.close_pool()


async def test_a_worker_thread_deletes_while_chats_hold_the_checkpointer(saver):
    assert await _remaining(saver) == THREADS
    async with saver.lock:
        # A chat of the main loop is waiting for the checkpointer too, as with several active chats.
        chat = asyncio.create_task(saver.aget_tuple(_config(*THREADS[0])))
        await asyncio.sleep(0.05)
        worker = threading.Thread(
            target=ConversationService.delete_thread_histories_in_background, args=(THREADS,), daemon=True
        )
        worker.start()
        await asyncio.sleep(0.3)
    await asyncio.wait_for(chat, 10)
    await asyncio.to_thread(worker.join, 10)
    assert not worker.is_alive()

    for _ in range(200):
        if not await _remaining(saver):
            break
        await asyncio.sleep(0.05)
    assert await _remaining(saver) == []
    # The checkpointer still works for the chats afterwards.
    await saver.aput(_config(*THREADS[0]), empty_checkpoint(), {}, {})
    assert await _remaining(saver) == THREADS[:1]


def _closed_loop():
    loop = asyncio.new_event_loop()
    loop.close()
    return loop


@pytest.mark.parametrize("make_loop", [_closed_loop, asyncio.new_event_loop], ids=["closed", "stopped"])
def test_a_checkpointer_whose_loop_is_gone_neither_hangs_nor_reports_success(mocker, make_loop):
    loop = make_loop()
    mocker.patch.object(CheckpointerCacheService, "owner_loop", return_value=loop)
    delete = mocker.patch.object(ConversationService, "delete_thread_history")
    logger = mocker.patch("services.conversation_service.logger")

    ConversationService.delete_thread_histories_in_background(THREADS)

    delete.assert_not_called()
    assert "not deleted" in logger.error.call_args.args[0]
    logger.info.assert_not_called()
    loop.close()


async def test_a_failed_deletion_is_not_logged_as_deleted(mocker):
    checkpointer = mocker.AsyncMock()
    checkpointer.adelete_thread.side_effect = RuntimeError("database down")
    mocker.patch.object(CheckpointerCacheService, "get_async_checkpointer", return_value=checkpointer)
    logger = mocker.patch("services.conversation_service.logger")

    await ConversationService.delete_thread_history(*THREADS[0])

    logger.info.assert_not_called()
    assert "was not deleted" in logger.error.call_args.args[0]
