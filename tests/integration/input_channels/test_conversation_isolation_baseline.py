"""Baseline: a scheduled-task conversation (user_id NULL) is hidden from every get and listing path.

Characterisation of current behaviour; the INPUT_CHANNEL source will reuse ``assert_conversation_hidden``.
"""

import pytest
from models.conversation import Conversation, ConversationSource
from models.scheduled_task import ScheduledTask
from services.conversation_service import ConversationService
from services.internal_chat.chat_service import InternalChatService
from utils.security import hash_api_key

from tests.factories import AgentFactory, configure_factories

from .conftest import assert_conversation_hidden, find_leaks


@pytest.fixture
def agent(db, fake_app, fake_ai_service):
    configure_factories(db)
    return AgentFactory(app=fake_app, ai_service=fake_ai_service, name="sched-agent")


@pytest.fixture
def task_conversation(db, fake_app, fake_user, agent):
    task = ScheduledTask(
        name="t", agent_id=agent.agent_id, app_id=fake_app.app_id, created_by=fake_user.user_id,
        orchestrator_schedule_name="sched-isolation-baseline", cron_expression="*/5 * * * *",
        input={"message": "hi"},
    )
    db.add(task)
    db.flush()
    conversation = ConversationService.create_conversation(
        db, agent.agent_id, {"user_id": f"scheduled_task_{task.id}"},
        source=ConversationSource.SCHEDULED_TASK, scheduled_task_id=task.id, commit=False,
    )
    return task, conversation


def test_conversation_has_no_user_and_no_api_key(task_conversation):
    task, conversation = task_conversation
    assert conversation.user_id is None
    assert conversation.api_key_hash is None
    assert conversation.scheduled_task_id == task.id


def test_scheduled_task_conversation_hidden_from_every_path(db, fake_user, app_chat_agent, task_conversation):
    _, conversation = task_conversation
    assert_conversation_hidden(
        db, conversation, app_owner_user_id=fake_user.user_id, app_chat_agent_id=app_chat_agent
    )


def test_only_the_owning_task_context_can_get_it(db, task_conversation):
    task, conversation = task_conversation
    get = ConversationService.get_conversation
    assert get(db, conversation.conversation_id, {"scheduled_task_id": task.id}) is conversation
    assert get(db, conversation.conversation_id, {"scheduled_task_id": task.id + 1}) is None


def test_app_chat_surfaces_can_return_rows(db, fake_app, fake_user, app_chat_agent):
    """Positive sanity: the App Chat list / by-id paths the helper relies on do return a visible row."""
    chat_conv = ConversationService.create_conversation(
        db, app_chat_agent, {"user_id": fake_user.user_id}, source=ConversationSource.INTERNAL_CHAT, commit=False,
    )
    service = InternalChatService(db, {"user_id": fake_user.user_id})
    listed, total = service.list_conversations(fake_app.app_id)
    assert [c.conversation_id for c in listed] == [chat_conv.conversation_id] and total == 1
    assert service._load_conversation(fake_app.app_id, chat_conv.conversation_id) is chat_conv
    # And the helper reports it as leaking on the App Chat paths.
    leaks = find_leaks(db, chat_conv, app_owner_user_id=fake_user.user_id, app_chat_agent_id=app_chat_agent)
    assert {"app_chat_list", "app_chat_load", "app_chat_get[internal_agent]", "list[internal_agent]"} <= set(leaks)


def _user_owned(db, agent, user, **kw):
    return Conversation(agent_id=agent.agent_id, user_id=user.user_id, session_id="conv_visible", title="v",
                        message_count=0, **kw)


@pytest.mark.parametrize("kind,expected", [
    ("user", {"get[owner]", "get[auth_context]", "list[owner,include_internal_chat=False]",
              "list[auth_context,include_internal_chat=False]"}),
    ("api_key", {"get[api_key]", "list[api_key,include_internal_chat=False]"}),
    ("marketplace", {"marketplace_get", "marketplace_list"}),
])
def test_helper_fails_on_the_intended_path(db, fake_user, fake_api_key, agent, app_chat_agent, kind, expected):
    """Negative controls: a visible conversation of each kind makes the helper raise, naming its path."""
    if kind == "user":
        visible = _user_owned(db, agent, fake_user)
    elif kind == "api_key":
        visible = Conversation(agent_id=agent.agent_id, user_id=None, api_key_hash=hash_api_key(fake_api_key.key),
                               session_id="conv_visible", title="v", message_count=0, source=ConversationSource.API)
    else:
        visible = _user_owned(db, agent, fake_user, source=ConversationSource.MARKETPLACE)
    db.add(visible)
    db.flush()

    leaks = find_leaks(db, visible, app_owner_user_id=fake_user.user_id, app_chat_agent_id=app_chat_agent)
    assert expected <= set(leaks)
    with pytest.raises(AssertionError) as caught:
        assert_conversation_hidden(
            db, visible, app_owner_user_id=fake_user.user_id, app_chat_agent_id=app_chat_agent
        )
    assert all(name in str(caught.value) for name in expected)
    if kind == "api_key":  # the owner never sees it: only the API-key paths leak
        assert not {name for name in leaks if "owner" in name or "auth_context" in name}
