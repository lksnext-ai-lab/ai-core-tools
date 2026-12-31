"""Async paths that can wait for a repository's lock do that work outside the event loop."""

import asyncio
from inspect import iscoroutinefunction
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from routers.internal import agents as internal_agents
from routers.internal import apps as internal_apps
from routers.internal import collaboration as internal_collaboration
from routers.internal import folders as internal_folders
from routers.public.v1 import agents as public_agents
from services import scheduled_task_service
from services.conversation_service import ConversationService
from services.internal_chat import chat_service
from services.scheduled_task_service import ScheduledTaskService


@pytest.mark.parametrize(
    "handler",
    [internal_agents.delete_agent, public_agents.delete_agent, internal_folders.create_folder,
     internal_apps.leave_app, internal_collaboration.remove_collaborator],
    ids=["delete-agent", "public-delete-agent", "create-folder", "leave-app", "remove-collaborator"],
)
def test_handlers_that_await_nothing_run_in_the_threadpool(handler):
    assert not iscoroutinefunction(handler)


@pytest.fixture
def on_the_loop(mocker):
    """One entry per call of the blocking work: whether it ran on the event loop."""
    calls = []

    def record(*_args, **_kwargs):
        calls.append(asyncio._get_running_loop() is not None)

    mocker.patch.object(ConversationService, "release_conversation_resources", side_effect=record)
    mocker.patch.object(ConversationService, "delete_thread_history", AsyncMock())
    return calls


async def test_conversation_deletion(mocker, on_the_loop):
    mocker.patch.object(ConversationService, "get_conversation", return_value=MagicMock())

    assert await ConversationService.delete_conversation(MagicMock(), 1, {}) is True

    assert on_the_loop == [False]


def _chat(mocker):
    service = chat_service.InternalChatService.__new__(chat_service.InternalChatService)
    service.db = MagicMock()
    service._user_id = 1
    conversation = SimpleNamespace(agent_id=3, session_id="conv_3_a")
    mocker.patch.object(service, "_load_conversation", return_value=conversation)
    mocker.patch.object(service, "_release_db_connection")
    mocker.patch.object(service, "_destroy_sandbox_bounded", AsyncMock(return_value=True))
    mocker.patch.object(service, "_attached_file_ids", AsyncMock(return_value=[]))
    mocker.patch.object(chat_service, "set_local_timeouts")
    mocker.patch.object(chat_service, "ChatAttachmentService").remove_many = AsyncMock()
    mocker.patch.object(chat_service.ChatConversationStateRepository, "lock", return_value=(1, 1, "conv_3_a"))
    for repository, method in (
        (chat_service.ChatConversationStateRepository, "bump_generation"),
        (chat_service.ChatConversationStateRepository, "rotate_session"),
        (chat_service.ConversationTurnRepository, "delete_for_conversation"),
        (chat_service.A2AConnectionContextRepository, "delete_for_conversation"),
    ):
        mocker.patch.object(repository, method)
    return service


@pytest.mark.parametrize("operation", ["delete_conversation", "reset_conversation"])
async def test_chat(mocker, on_the_loop, operation):
    await getattr(_chat(mocker), operation)(1, 2)

    assert on_the_loop == [False]


async def test_scheduled_task_deletion(mocker, on_the_loop):
    service = ScheduledTaskService(MagicMock())
    mocker.patch.object(service, "_task")
    mocker.patch.object(service, "_purge", side_effect=lambda _task: on_the_loop.append(
        asyncio._get_running_loop() is not None) or [])

    await service.delete(1, 2)

    assert on_the_loop == [False]


async def test_scheduled_task_pruning(mocker, on_the_loop):
    db = MagicMock()
    query = db.query.return_value
    query.filter.return_value = query
    query.order_by.return_value = query
    query.all.return_value = [SimpleNamespace(id=i, conversation_id=i, output_files=[]) for i in (2, 1)]
    db.get.side_effect = lambda _model, i: SimpleNamespace(conversation_id=i, agent_id=3, session_id=f"s{i}")
    mocker.patch.object(scheduled_task_service, "task_user_context", return_value={})
    mocker.patch("services.file_management_service.FileManagementService")
    task = SimpleNamespace(id=7, max_runs_retained=1, persistent_conversation_id=None)

    assert await ScheduledTaskService(db).prune_runs(task) == 1

    assert on_the_loop == [False]
