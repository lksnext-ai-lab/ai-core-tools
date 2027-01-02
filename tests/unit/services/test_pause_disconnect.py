"""A client that leaves while a paused turn's uploads are being copied.

The delivery of the run's files must have started, and the request must not get as far as removing its uploads
until the copy has ended, however many times it is cancelled meanwhile.
"""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest

from models.hitl_approval import ApprovalChannel
from services import agent_execution_service as execution
from services.agent_execution_service import AgentExecutionService
from tools.stream_guard import guarded_stream


@pytest.fixture
def turn():
    """A turn that paused with one upload, whose copy lasts until ``release`` is set."""
    order, started, release = [], threading.Event(), threading.Event()

    def hold(*args, **kwargs):
        started.set()
        assert release.wait(10)
        order.append("copied")

    async def register(_self, _ctx):
        order.append("delivery")
        return []

    ctx = SimpleNamespace(
        user_context={"user_id": 5}, conversation=SimpleNamespace(conversation_id=7), agent_id=1,
        fresh_agent=SimpleNamespace(agent_id=1, app_id=3), turn_config=None,
        agent=SimpleNamespace(name="Writer", type="agent", has_memory=True),
        processed_files=[{"file_id": "f1", "uploaded_this_turn": True}], effective_conv_id=7, sandbox_handle=None,
    )

    async def pause():
        await AgentExecutionService()._handle_pause(
            ctx, execution.RunPausedForApproval(MagicMock(), {}), MagicMock(), ApprovalChannel.PLAYGROUND
        )

    with patch.object(execution.approvals, "open_approval", AsyncMock(return_value=MagicMock())), \
            patch.object(execution.approvals, "pending_schema", return_value={}), \
            patch("tools.middleware.factory.human_in_the_loop_config", return_value=None), \
            patch.object(execution.RepositoryRepository, "get_save_targets", return_value=[1]), \
            patch.object(execution.FileManagementService, "hold_uploads", hold), \
            patch.object(AgentExecutionService, "_register_new_outputs", register):
        yield SimpleNamespace(order=order, started=started, release=release, pause=pause)
    release.set()


async def test_cancelling_twice_during_the_copy_still_waits_for_it(turn):
    async def request():
        try:
            await turn.pause()
        finally:
            turn.order.append("sources removed")

    running = asyncio.create_task(request())
    assert await asyncio.to_thread(turn.started.wait, 5)
    for _ in range(2):
        running.cancel()
        await asyncio.sleep(0.02)

    assert not running.done()
    assert turn.order == ["delivery"], "the delivery has started and nothing has been removed"
    turn.release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert turn.order == ["delivery", "copied", "sources removed"]


@pytest.mark.parametrize("guarded", [True, False], ids=["guarded", "direct"])
async def test_a_dropped_stream_waits_for_the_copy(turn, guarded):
    async def source():
        try:
            await turn.pause()
            yield "interrupt"
        finally:
            turn.order.append("sources removed")

    async def consume():
        stream = guarded_stream(source(), timeout_seconds=30, on_timeout=lambda: "timeout") if guarded else source()
        async for _ in stream:
            pass

    async with anyio.create_task_group() as group:  # how Starlette drops a streaming response
        group.start_soon(consume)
        assert await asyncio.to_thread(turn.started.wait, 5)
        threading.Timer(0.2, turn.release.set).start()
        group.cancel_scope.cancel()

    assert turn.order == ["delivery", "copied", "sources removed"]
