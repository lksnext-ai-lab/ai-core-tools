"""Lifecycle purge of input channels (AD-18): channel, agent and App deletion."""

import os
import uuid

import pytest
from models.agent import Agent
from models.conversation import Conversation, ConversationSource
from models.input_channel import InputChannel
from models.input_channel_runtime import (
    InputChannelConversationLink,
    InputChannelEvent,
    InputChannelThread,
)
from services import conversation_service as conversation_module
from services.agent_service import AgentService
from services.app_service import AppService
from services.conversation_service import ConversationService
from services.input_channels import purge
from services.input_channels.identity import (
    channel_storage_user_id,
    channel_user_context,
)
from sqlalchemy import event

from tests.factories import AgentFactory, configure_factories


@pytest.fixture
def received(monkeypatch, tmp_path):
    """Captured threads handed to the (patched) background checkpoint deletion; storage kept off real data."""
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    threads: list = []
    monkeypatch.setattr(
        conversation_module.ConversationService,
        "delete_thread_histories_in_background",
        staticmethod(lambda items: threads.extend(items)),
    )
    return threads


@pytest.fixture
def agents(db, fake_app, fake_ai_service):
    configure_factories(db)
    return (
        AgentFactory(app=fake_app, ai_service=fake_ai_service, name="current"),
        AgentFactory(app=fake_app, ai_service=fake_ai_service, name="previous"),
    )


def _channel(db, app, agent, user, name) -> InputChannel:
    channel = InputChannel(
        public_id=str(uuid.uuid4()),
        app_id=app.app_id,
        agent_id=agent.agent_id,
        provider_key="p_test",
        name=name,
        public_config={},
        created_by=user.user_id,
    )
    db.add(channel)
    db.flush()
    return channel


def _conversation(db, channel, agent) -> Conversation:
    ctx, _ = channel_user_context(db, channel)
    return ConversationService.create_conversation(
        db,
        agent.agent_id,
        ctx,
        source=ConversationSource.INPUT_CHANNEL,
        input_channel_id=channel.id,
        commit=False,
    )


def _populate(db, channel, current, previous):
    """Thread + two conversations (current and previous agent) with links and an event; returns them."""
    thread = InputChannelThread(
        input_channel_id=channel.id, conversation_key_hash=uuid.uuid4().hex
    )
    db.add(thread)
    db.flush()
    convs = [_conversation(db, channel, current), _conversation(db, channel, previous)]
    db.flush()
    for conv in convs:
        db.add(
            InputChannelConversationLink(
                input_channel_id=channel.id,
                agent_id=conv.agent_id,
                conversation_key_hash=uuid.uuid4().hex,
                conversation_id=conv.conversation_id,
            )
        )
    db.add(
        InputChannelEvent(
            input_channel_id=channel.id,
            thread_id=thread.id,
            event_key_hash=uuid.uuid4().hex,
            action="run_agent",
            status="queued",
            pending_text="hi",
            conversation_kind="direct",
            correlation_id="c" * 16,
        )
    )
    db.commit()
    return convs


def _count(db, model, **filters) -> int:
    return db.query(model).filter_by(**filters).count()


def _make_files(channel, conv) -> list[str]:
    """Create the conversation working directories the purge must remove."""
    from services.file_management_service import FileManagementService

    storage = FileManagementService()
    ctx = {"user_id": channel_storage_user_id(channel.id), "app_id": channel.app_id}
    key = storage._get_session_key(conv.agent_id, ctx, str(conv.conversation_id))
    paths = [
        os.path.join(storage._persistent_dir, key),
        os.path.join(
            storage._tmp_base_folder, "conversations", str(conv.conversation_id)
        ),
    ]
    for path in paths:
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "f.txt"), "w") as handle:
            handle.write("x")
    return paths


def test_purge_channel_removes_everything_and_returns_both_threads(
    db, fake_app, fake_user, agents
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    channel_id = channel.id
    expected = {(c.agent_id, c.session_id) for c in convs}

    threads = purge.purge_channel(db, channel)

    assert set(threads) == expected
    assert _count(db, InputChannel, id=channel_id) == 0
    for model in (InputChannelThread, InputChannelConversationLink, InputChannelEvent):
        assert _count(db, model, input_channel_id=channel_id) == 0
    assert _count(db, Conversation, input_channel_id=channel_id) == 0


def test_purge_channel_hands_threads_to_background_deletion(
    db, fake_app, fake_user, agents, received
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    expected = {(c.agent_id, c.session_id) for c in convs}

    purge.purge_for_agent(db, current.agent_id)

    assert set(received) == expected
    assert db.query(InputChannel).filter_by(agent_id=current.agent_id).count() == 0


def test_purge_removes_conversation_files(
    db, fake_app, fake_user, agents, monkeypatch, tmp_path
):
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    paths = [p for conv in convs for p in _make_files(channel, conv)]
    assert all(os.path.isdir(p) for p in paths)

    purge.purge_channel(db, channel)

    assert not any(os.path.exists(p) for p in paths)


def test_purge_channel_is_idempotent(db, fake_app, fake_user, agents):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    _populate(db, channel, current, previous)
    assert len(purge.purge_channel(db, channel)) == 2

    assert purge.purge_channel(db, channel) == []


def test_files_and_threads_cleanup_run_only_after_commit(
    db, fake_app, fake_user, agents, monkeypatch
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    _populate(db, channel, current, previous)
    channel_id = channel.id
    cleaned = []
    monkeypatch.setattr(purge, "_cleanup", lambda *args: cleaned.append(1))
    original_commit = db.commit
    monkeypatch.setattr(
        db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    with pytest.raises(RuntimeError):
        purge.purge_channel(db, channel)

    assert cleaned == []  # nothing non-transactional ran
    monkeypatch.setattr(db, "commit", original_commit)
    assert _count(db, InputChannel, id=channel_id) == 1  # rolled back, rows intact
    assert _count(db, Conversation, input_channel_id=channel_id) == 2


def test_delete_agent_purges_its_channels_and_old_agent_conversations(
    db, fake_app, fake_user, agents, received
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    channel_id = channel.id
    previous_conv_id = convs[1].conversation_id
    expected = {(c.agent_id, c.session_id) for c in convs}

    assert AgentService().delete_agent(db, current.agent_id) is True

    assert _count(db, InputChannel, id=channel_id) == 0
    assert _count(db, Conversation, conversation_id=previous_conv_id) == 0
    assert expected <= set(received)
    assert len(received) == len(set(received))  # no duplicate threads
    assert (
        _count(db, InputChannelEvent, input_channel_id=channel_id) == 0
    )  # pending_text rows gone


def test_delete_app_purges_channels_and_leaves_other_app(
    db, fake_app, fake_user, fake_ai_service, agents, received
):
    from models.app import App

    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    channel_id, app_id = channel.id, fake_app.app_id
    expected_threads = {(c.agent_id, c.session_id) for c in convs}

    other_app = App(
        name="other-app",
        slug=f"other-{uuid.uuid4().hex[:8]}",
        owner_id=fake_user.user_id,
    )
    db.add(other_app)
    db.flush()
    other_agent = AgentFactory(
        app=other_app, ai_service=fake_ai_service, name="other-agent"
    )
    other_channel = _channel(db, other_app, other_agent, fake_user, "other")
    other_conv = _conversation(db, other_channel, other_agent)
    db.commit()
    other_channel_id, other_conv_id = other_channel.id, other_conv.conversation_id

    assert AppService(db).delete_app(app_id) is True

    assert _count(db, InputChannel, id=channel_id) == 0
    assert _count(db, Conversation, input_channel_id=channel_id) == 0
    assert (
        _count(db, InputChannelEvent, input_channel_id=channel_id) == 0
    )  # pending_text rows gone
    assert expected_threads <= set(received)  # threads reached the background delete
    assert _count(db, InputChannel, id=other_channel_id) == 1
    assert _count(db, Conversation, conversation_id=other_conv_id) == 1


def test_purge_for_agent_leaves_channel_of_another_app(
    db, fake_app, fake_user, fake_ai_service, agents, received
):
    from models.app import App

    current, _ = agents
    other_app = App(
        name="other-app2",
        slug=f"other-{uuid.uuid4().hex[:8]}",
        owner_id=fake_user.user_id,
    )
    db.add(other_app)
    db.flush()
    other_agent = AgentFactory(
        app=other_app, ai_service=fake_ai_service, name="other-agent"
    )
    other_channel = _channel(db, other_app, other_agent, fake_user, "other")
    _channel(db, fake_app, current, fake_user, "mine")
    db.commit()
    other_id = other_channel.id

    purge.purge_for_app(db, fake_app.app_id)

    assert _count(db, InputChannel, id=other_id) == 1
    assert db.query(InputChannel).filter_by(app_id=fake_app.app_id).count() == 0


def test_changing_channel_agent_deletes_nothing(db, fake_app, fake_user, agents):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    channel.agent_id = previous.agent_id
    db.commit()

    assert _count(db, Conversation, input_channel_id=channel.id) == len(convs)


def test_purge_locks_channel_before_collecting_conversations(
    db, fake_app, fake_user, agents
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    _populate(db, channel, current, previous)
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        purge.purge_for_agent(db, current.agent_id)
    finally:
        event.remove(bind, "before_cursor_execute", record)

    relevant = [
        x
        for x in statements
        if "FROM input_channel " in x or 'FROM "Conversation"' in x
    ]
    assert "FROM input_channel " in relevant[0] and "FOR UPDATE" in relevant[0]
    assert "ORDER BY input_channel.id" in relevant[0]
    first_conversation = next(
        i for i, x in enumerate(statements) if 'FROM "Conversation"' in x
    )
    assert statements.index(relevant[0]) < first_conversation


def test_purge_skips_channel_that_changed_agent_under_the_lock(
    db, fake_app, fake_user, agents, received
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    _populate(db, channel, current, previous)
    channel.agent_id = previous.agent_id
    db.commit()

    purge.purge_for_agent(
        db, current.agent_id
    )  # the channel no longer matches the filter

    assert _count(db, InputChannel, id=channel.id) == 1
    assert received == []


def test_purge_for_agent_and_app_without_channels_are_noops(
    db, fake_app, agents, received
):
    current, _ = agents

    purge.purge_for_agent(db, current.agent_id)
    purge.purge_for_app(db, fake_app.app_id)

    assert received == []


def test_background_delete_not_called_when_commit_fails(
    db, fake_app, fake_user, agents, received, monkeypatch
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    _populate(db, channel, current, previous)
    monkeypatch.setattr(
        db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    with pytest.raises(RuntimeError):
        purge.purge_for_app(db, fake_app.app_id)

    assert received == []


def test_delete_agent_fails_closed_when_purge_fails(
    db, fake_app, fake_user, agents, received, monkeypatch
):
    current, previous = agents
    channel = _channel(db, fake_app, current, fake_user, "c1")
    convs = _populate(db, channel, current, previous)
    channel_id, agent_id = channel.id, current.agent_id
    monkeypatch.setattr(
        purge, "purge_for_agent", lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    assert AgentService().delete_agent(db, agent_id) is False

    assert db.query(Agent).filter_by(agent_id=agent_id).count() == 1
    assert _count(db, InputChannel, id=channel_id) == 1
    assert _count(db, Conversation, input_channel_id=channel_id) == len(convs)
    assert received == []
