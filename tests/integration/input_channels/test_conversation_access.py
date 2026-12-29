"""A conversation owned by an input channel is reachable only with that channel's context (AD-10)."""

import uuid

import pytest
from models.conversation import ConversationSource
from models.input_channel import InputChannel
from repositories.input_channel_repository import InputChannelRepository
from services.conversation_service import ConversationService
from services.input_channels.identity import channel_user_context
from utils.error_handlers import ValidationError

from tests.factories import AgentFactory, configure_factories

from .conftest import assert_conversation_hidden


@pytest.fixture
def agent(db, fake_app, fake_ai_service):
    configure_factories(db)
    return AgentFactory(app=fake_app, ai_service=fake_ai_service, name="channel-agent")


def _channel(db, fake_app, agent, fake_user, name) -> InputChannel:
    channel = InputChannel(
        public_id=str(uuid.uuid4()),
        app_id=fake_app.app_id,
        agent_id=agent.agent_id,
        provider_key="p_test",
        name=name,
        public_config={},
        created_by=fake_user.user_id,
    )
    db.add(channel)
    db.flush()
    return channel


@pytest.fixture
def channel(db, fake_app, agent, fake_user):
    return _channel(db, fake_app, agent, fake_user, "channel-a")


@pytest.fixture
def other_channel(db, fake_app, agent, fake_user):
    return _channel(db, fake_app, agent, fake_user, "channel-b")


@pytest.fixture
def conversation(db, agent, channel):
    ctx, _ = channel_user_context(db, channel)
    return ConversationService.create_conversation(
        db,
        agent.agent_id,
        ctx,
        source=ConversationSource.INPUT_CHANNEL,
        input_channel_id=channel.id,
        commit=False,
    )


def test_conversation_is_owned_by_the_channel_only(conversation, channel):
    assert conversation.input_channel_id == channel.id
    assert conversation.user_id is None and conversation.api_key_hash is None
    assert conversation.source == ConversationSource.INPUT_CHANNEL


def test_hidden_from_every_get_and_list_path(
    db, fake_user, app_chat_agent, conversation
):
    assert_conversation_hidden(
        db,
        conversation,
        app_owner_user_id=fake_user.user_id,
        app_chat_agent_id=app_chat_agent,
    )


def test_channel_context_gets_it(db, channel, conversation):
    ctx, _ = channel_user_context(db, channel)
    got = ConversationService.get_conversation(db, conversation.conversation_id, ctx)
    assert got is conversation
    assert ConversationService.get_conversation(
        db, conversation.conversation_id, ctx, agent_id=conversation.agent_id
    )


def test_other_contexts_get_none(
    db, fake_user, fake_api_key, other_channel, conversation
):
    cid = conversation.conversation_id
    other_ctx, _ = channel_user_context(db, other_channel)
    contexts = {
        "other_channel": other_ctx,
        "owner": {"user_id": fake_user.user_id},
        "api_key": {"api_key": fake_api_key.key, "user_id": "apikey_x"},
        "scheduled_task": {"scheduled_task_id": conversation.input_channel_id},
        "channel_id_as_user": {
            "user_id": f"input_channel_{conversation.input_channel_id}"
        },
        "empty": {},
    }
    for name, ctx in contexts.items():
        assert ConversationService.get_conversation(db, cid, ctx) is None, name


def test_channel_context_does_not_reach_other_conversations(
    db, agent, fake_user, channel
):
    ctx, _ = channel_user_context(db, channel)
    own = ConversationService.create_conversation(
        db, agent.agent_id, {"user_id": fake_user.user_id}, commit=False
    )
    assert ConversationService.get_conversation(db, own.conversation_id, ctx) is None


def test_channel_conversations_are_not_listed_to_users_or_the_channel(
    db, agent, fake_user, channel, conversation
):
    ctx, _ = channel_user_context(db, channel)
    for who in (ctx, {"user_id": fake_user.user_id}):
        listed, total = ConversationService.list_conversations(db, agent.agent_id, who)
        assert conversation.conversation_id not in {c.conversation_id for c in listed}
        assert total == len(listed)


def test_channel_conversation_never_stores_user_or_api_key(
    db, agent, channel, fake_user, fake_api_key
):
    conv = ConversationService.create_conversation(
        db,
        agent.agent_id,
        {"user_id": fake_user.user_id, "api_key": fake_api_key.key},
        source=ConversationSource.INPUT_CHANNEL,
        input_channel_id=channel.id,
        commit=False,
    )
    assert conv.user_id is None and conv.api_key_hash is None
    with pytest.raises(ValidationError):
        ConversationService.create_conversation(
            db,
            agent.agent_id,
            {},
            source=ConversationSource.INPUT_CHANNEL,
            input_channel_id=channel.id,
            scheduled_task_id=1,
            commit=False,
        )


def test_input_channel_id_and_source_must_go_together(db, agent, channel):
    with pytest.raises(ValidationError):
        ConversationService.create_conversation(
            db, agent.agent_id, {"user_id": 1}, input_channel_id=channel.id
        )
    with pytest.raises(ValidationError):
        ConversationService.create_conversation(
            db, agent.agent_id, {"user_id": 1}, source=ConversationSource.INPUT_CHANNEL
        )


def test_repository_lookups(db, fake_app, channel, other_channel, agent):
    assert (
        InputChannelRepository.get_for_app(db, fake_app.app_id, channel.id) is channel
    )
    assert (
        InputChannelRepository.get_for_app(db, fake_app.app_id + 999, channel.id)
        is None
    )
    found = InputChannelRepository.get_by_public_id(db, channel.public_id)
    assert (
        found is channel
        and found.agent.agent_id == agent.agent_id
        and found.app.app_id == fake_app.app_id
    )
    assert InputChannelRepository.get_by_public_id(db, "missing") is None
    assert [
        c.name for c in InputChannelRepository.list_for_app(db, fake_app.app_id)
    ] == ["channel-a", "channel-b"]
    ids = sorted([channel.id, other_channel.id])
    assert InputChannelRepository.list_ids_for_agent(db, agent.agent_id) == ids
    assert InputChannelRepository.list_ids_for_app(db, fake_app.app_id) == ids


def test_touch_status_rejects_non_status_columns(db, channel):
    for field in (
        "credentials",
        "public_config",
        "name",
        "agent_id",
        "enabled",
        "id",
        "public_id",
        "created_by",
    ):
        with pytest.raises(ValueError):
            InputChannelRepository.touch_status(db, channel.id, **{field: None})
    assert (
        InputChannelRepository.touch_status(
            db, channel.id, warning_code="BILLING_FALLBACK_OWNER"
        )
        is True
    )


def test_touch_status_partial_update(db, channel):
    assert (
        InputChannelRepository.touch_status(
            db, channel.id, last_error_code="AUTH_REJECTED"
        )
        is True
    )
    db.refresh(channel)
    assert channel.last_error_code == "AUTH_REJECTED"
    assert (
        InputChannelRepository.touch_status(db, channel.id + 9999, last_error_code="X")
        is False
    )
    with pytest.raises(ValueError):
        InputChannelRepository.touch_status(db, channel.id, credentials={})


def test_get_by_public_id_eager_loads_agent_and_app_when_detached(
    db, fake_app, agent, fake_user
):
    created = InputChannelRepository.create(
        db,
        InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=fake_app.app_id,
            agent_id=agent.agent_id,
            provider_key="p_test",
            name="eager",
            public_config={},
            created_by=fake_user.user_id,
        ),
    )
    public_id, agent_id, app_id = created.public_id, agent.agent_id, fake_app.app_id
    db.flush()
    db.expire_all()
    found = InputChannelRepository.get_by_public_id(db, public_id)
    db.expunge(found)
    assert found.agent.agent_id == agent_id and found.app.app_id == app_id


def test_get_by_public_id_with_ocr_agent(db, fake_app, fake_ai_service, fake_user):
    from models.ocr_agent import OCRAgent

    ocr = OCRAgent(
        name="ocr-agent",
        description="",
        app_id=fake_app.app_id,
        service_id=fake_ai_service.service_id,
        vision_service_id=fake_ai_service.service_id,
        system_prompt="",
        has_memory=False,
        temperature=0.7,
    )
    db.add(ocr)
    db.flush()
    channel = InputChannelRepository.create(
        db,
        InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=fake_app.app_id,
            agent_id=ocr.agent_id,
            provider_key="p_test",
            name="ocr-channel",
            public_config={},
            created_by=fake_user.user_id,
        ),
    )
    public_id, agent_id = channel.public_id, ocr.agent_id
    db.flush()
    db.expire_all()
    found = InputChannelRepository.get_by_public_id(db, public_id)
    db.expunge(found)
    assert found.agent.agent_id == agent_id


def test_create_save_delete_round_trip_cascades(db, fake_app, agent, fake_user):
    from models.input_channel_runtime import (
        InputChannelConversationLink,
        InputChannelEvent,
        InputChannelThread,
    )

    channel = InputChannelRepository.create(
        db,
        InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=fake_app.app_id,
            agent_id=agent.agent_id,
            provider_key="p_test",
            name="round-trip",
            public_config={},
            created_by=fake_user.user_id,
        ),
    )
    assert channel.id is not None
    db.commit()  # service-style: the caller commits
    channel.name = "renamed"
    InputChannelRepository.save(db, channel)
    db.commit()
    db.expire_all()
    assert (
        InputChannelRepository.get_for_app(db, fake_app.app_id, channel.id).name
        == "renamed"
    )

    channel_id = channel.id
    thread = InputChannelThread(
        input_channel_id=channel_id, conversation_key_hash="a" * 64
    )
    db.add(thread)
    db.flush()
    conv = ConversationService.create_conversation(
        db,
        agent.agent_id,
        {},
        source=ConversationSource.INPUT_CHANNEL,
        input_channel_id=channel_id,
        commit=False,
    )
    db.add(
        InputChannelConversationLink(
            input_channel_id=channel_id,
            agent_id=agent.agent_id,
            conversation_key_hash="a" * 64,
            conversation_id=conv.conversation_id,
        )
    )
    db.add(
        InputChannelEvent(
            input_channel_id=channel_id,
            thread_id=thread.id,
            event_key_hash="b" * 64,
            action="run_agent",
            status="queued",
            conversation_kind="direct",
            correlation_id="c" * 16,
            pending_text="hi",
        )
    )
    db.flush()
    InputChannelRepository.delete(db, channel)
    db.commit()
    assert InputChannelRepository.get_for_app(db, fake_app.app_id, channel_id) is None
    for model in (InputChannelThread, InputChannelConversationLink, InputChannelEvent):
        assert (
            db.query(model).filter(model.input_channel_id == channel_id).count() == 0
        ), model.__name__
