"""Lock behaviour on the real database: two committed sessions, bounded waits, the agent-deletion window.

The savepoint-wrapped ``db`` fixture cannot show lock contention (its rows are invisible to other sessions), so
these tests commit real rows through ``SessionLocal`` and delete them in ``finally``.
"""

from __future__ import annotations

import uuid

import pytest
from connectors.registry import find_input_provider
from db.database import SessionLocal
from models.agent import Agent
from models.app import App
from models.conversation import Conversation, ConversationSource
from models.input_channel import InputChannel
from models.user import User
from repositories import input_channel_repository as repo_module
from repositories.input_channel_repository import InputChannelRepository as Repo
from schemas.input_channel_schemas import InputChannelCreate, InputChannelUpdate
from services import conversation_service as conversation_module
from services.agent_service import AgentService
from services.conversation_service import ConversationService
from services.input_channels import api_errors as codes
from services.input_channels import purge
from services.input_channels.api_errors import InputChannelError
from services.input_channels.channel_service import InputChannelService
from services.input_channels.config_change import parse_settings
from services.input_channels.identity import channel_user_context
from sqlalchemy import text
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

from tests.unit.connectors.teams_bot.test_teams_bot_reply import APP, SECRET, TENANT

pytestmark = pytest.mark.integration
SHORT = "300ms"


@pytest.fixture
def world(test_engine):
    """Committed User + App + Agent; removed (with any channel) afterwards."""
    tag = uuid.uuid4().hex[:10]
    session = SessionLocal()
    user = User(
        email=f"locks-{tag}@mattin-test.com",
        name="Locks",
        is_active=True,
        platform_role="editor",
    )
    session.add(user)
    session.flush()
    app = App(
        name=f"Locks {tag}",
        slug=f"locks-{tag}",
        owner_id=user.user_id,
        agent_rate_limit=0,
        max_file_size_mb=10,
    )
    session.add(app)
    session.flush()
    agent = Agent(name="locks-agent", app_id=app.app_id)
    session.add(agent)
    session.commit()
    ids = {"user": user.user_id, "app": app.app_id, "agent": agent.agent_id}
    session.close()
    yield ids
    cleaner = SessionLocal()
    try:
        cleaner.query(InputChannel).filter(InputChannel.app_id == ids["app"]).delete()
        cleaner.query(Conversation).filter(
            Conversation.agent_id == ids["agent"]
        ).delete()
        cleaner.query(Agent).filter(Agent.app_id == ids["app"]).delete()
        cleaner.query(App).filter(App.app_id == ids["app"]).delete()
        cleaner.query(User).filter(User.user_id == ids["user"]).delete()
        cleaner.commit()
    finally:
        cleaner.close()


@pytest.fixture
def short_waits(monkeypatch):
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", SHORT)
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", SHORT)


def cfg() -> InputChannelsConfig:
    return InputChannelsConfig(
        **{
            **get_input_channels_config().__dict__,
            "public_base_url": "https://b.example.com",
        }
    )


def channel_row(ids, name="c1", app_id=None) -> InputChannel:
    return InputChannel(
        public_id=str(uuid.uuid4()),
        app_id=app_id or ids["app"],
        agent_id=ids["agent"],
        provider_key="p_test",
        name=name,
        public_config={},
        created_by=ids["user"],
    )


def create_args(ids):
    config = {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT}
    data = InputChannelCreate(
        name="real",
        provider_key="teams_bot",
        agent_id=ids["agent"],
        public_config=config,
        credentials={"client_secret": SECRET},
    )
    provider = find_input_provider("teams_bot")
    return (
        data,
        provider,
        parse_settings("teams_bot", config, {"client_secret": SECRET}),
    )


def test_creation_waits_on_the_app_lock_then_reports_busy_then_succeeds(
    world, short_waits
):
    holder, session = SessionLocal(), SessionLocal()
    try:
        assert (
            Repo.lock_app_and_count(holder, world["app"]) == 0
        )  # B holds the App row, uncommitted
        data, provider, settings = create_args(world)
        service = InputChannelService(session, cfg())
        with pytest.raises(InputChannelError) as busy:
            service._create_write(world["app"], data, provider, settings, world["user"])
        assert busy.value.code == codes.BUSY and busy.value.status_code == 409
        assert session.query(InputChannel).count() == 0
        holder.commit()
        read = service._create_write(
            world["app"], data, provider, settings, world["user"]
        )
        assert read.name == "real"
    finally:
        holder.close()
        session.close()


def test_patch_sees_a_concurrent_commit_and_refuses_with_changed(world):
    seed = SessionLocal()
    row = channel_row(world)
    seed.add(row)
    seed.commit()
    channel_id = row.id
    seed.close()
    session_a, session_b = SessionLocal(), SessionLocal()
    try:
        service = InputChannelService(session_a, cfg())
        data = InputChannelUpdate(
            agent_id=world["agent"]
        )  # config-class change: re-read under a lock
        plan = service._update_prepare(world["app"], channel_id, data)
        loaded = Repo.get_for_app(session_a, world["app"], channel_id)
        assert loaded.name == "c1"
        other = Repo.get_for_app(session_b, world["app"], channel_id)
        other.name = "renamed by B"
        session_b.commit()
        # The repository-level re-read refreshes the already loaded row with B's committed values.
        assert (
            Repo.get_for_app(session_a, world["app"], channel_id, for_update=True).name
            == "renamed by B"
        )
        session_a.rollback()
        with pytest.raises(InputChannelError) as changed:
            service._update_write(world["app"], channel_id, data, plan)
        assert changed.value.code == codes.CHANGED
        assert (
            session_a.query(InputChannel).filter_by(id=channel_id).one().name
            == "renamed by B"
        )
    finally:
        session_a.close()
        session_b.close()


def test_purge_of_a_locked_channel_is_busy_and_rolled_back(world, short_waits):
    seed = SessionLocal()
    row = channel_row(world)
    seed.add(row)
    seed.commit()
    channel_id = row.id
    seed.close()
    holder, session = SessionLocal(), SessionLocal()
    try:
        holder.query(InputChannel).filter_by(
            id=channel_id
        ).with_for_update().one()  # an ingestion step's lock
        target = session.get(InputChannel, channel_id)
        with pytest.raises(purge.ChannelPurgeBusyError):
            purge.purge_channel(session, target)
        holder.rollback()
        assert (
            session.query(InputChannel).filter_by(id=channel_id).count() == 1
        )  # nothing deleted
        assert (
            purge.purge_channel(session, session.get(InputChannel, channel_id)) == []
        )  # retry works
        assert session.query(InputChannel).filter_by(id=channel_id).count() == 0
    finally:
        holder.close()
        session.close()


def test_agent_lock_waits_for_an_in_flight_channel_insert_then_purges_it(
    world, monkeypatch
):
    """The agent deletion blocks on a channel being bound (FK ``KEY SHARE``) and, once it commits, purges it in the
    very same call."""
    import threading
    import time

    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")
    binder, deleter = SessionLocal(), SessionLocal()
    outcome: dict = {}

    def delete_side():
        try:
            outcome["finalize"] = purge.purge_for_agent_in_transaction(
                deleter, world["agent"]
            )
            outcome["remaining_in_txn"] = (
                deleter.query(InputChannel).filter_by(app_id=world["app"]).count()
            )
            deleter.commit()
        except Exception as exc:  # noqa: BLE001 - reported by the assertions below
            outcome["error"] = exc

    try:
        binder.add(channel_row(world, "binding"))
        binder.flush()  # uncommitted insert holds KEY SHARE on the agent row
        worker = threading.Thread(target=delete_side)
        worker.start()
        time.sleep(0.7)
        assert worker.is_alive() and not outcome  # still waiting for the binder
        binder.commit()
        worker.join(15)
        assert not worker.is_alive() and "error" not in outcome, outcome.get("error")
        assert (
            outcome["remaining_in_txn"] == 0
        )  # the channel committed during the wait was purged in this call
        outcome["finalize"]()
        assert deleter.query(InputChannel).filter_by(app_id=world["app"]).count() == 0
    finally:
        binder.close()
        deleter.close()


def test_a_channel_bound_after_the_agent_lock_fails_on_the_deleted_agent(
    world, monkeypatch
):
    import threading
    import time

    from sqlalchemy.exc import IntegrityError
    from utils.db_errors import is_foreign_key_violation

    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")
    deleter, binder = SessionLocal(), SessionLocal()
    outcome: dict = {}

    def bind_side():
        try:
            binder.add(channel_row(world, "late"))
            binder.flush()  # the FK check needs KEY SHARE on the agent row: waits for the deleter
            outcome["flushed"] = True
        except IntegrityError as exc:
            outcome["error"] = exc
            binder.rollback()

    try:
        purge.purge_for_agent_in_transaction(
            deleter, world["agent"]
        )  # agent row locked until commit
        worker = threading.Thread(target=bind_side)
        worker.start()
        time.sleep(0.7)
        assert worker.is_alive()  # blocked behind the lock
        deleter.query(Agent).filter_by(agent_id=world["agent"]).delete()
        deleter.commit()
        worker.join(15)
        assert "flushed" not in outcome
        assert is_foreign_key_violation(outcome["error"])
    finally:
        deleter.close()
        binder.close()


def test_delete_agent_purges_a_channel_bound_in_the_window(
    db, fake_app, fake_user, fake_ai_service, monkeypatch, tmp_path
):
    """The re-bind case: after the first purge a channel is bound to the agent A being deleted, and its conversation
    belongs to another agent B. Only the in-transaction purge can clean B's checkpoint thread and files."""
    import os

    from tests.factories import AgentFactory, configure_factories
    from tests.integration.input_channels.test_purge import _make_files

    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    threads: list = []
    monkeypatch.setattr(
        conversation_module.ConversationService,
        "delete_thread_histories_in_background",
        staticmethod(lambda items: threads.extend(items)),
    )
    configure_factories(db)
    agent_a = AgentFactory(app=fake_app, ai_service=fake_ai_service)
    agent_b = AgentFactory(app=fake_app, ai_service=fake_ai_service)
    db.commit()
    a_id, b_id = agent_a.agent_id, agent_b.agent_id
    late: dict = {}
    original_release = ConversationService.release_agent_conversations

    def release_then_bind(session, target_agent_id):
        channel = InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=fake_app.app_id,
            agent_id=target_agent_id,
            provider_key="p_test",
            name="late",
            public_config={},
            created_by=fake_user.user_id,
        )
        session.add(channel)
        session.flush()
        ctx, _ = channel_user_context(session, channel)
        conv = ConversationService.create_conversation(
            session,
            b_id,
            ctx,
            source=ConversationSource.INPUT_CHANNEL,
            input_channel_id=channel.id,
            commit=False,
        )
        session.commit()
        late.update(
            channel_id=channel.id,
            conversation_id=conv.conversation_id,
            thread=(conv.agent_id, conv.session_id),
            paths=_make_files(channel, conv),
        )
        return original_release(session, target_agent_id)

    monkeypatch.setattr(
        ConversationService,
        "release_agent_conversations",
        staticmethod(release_then_bind),
    )

    real_in_transaction = purge.purge_for_agent_in_transaction
    spy: dict = {}

    def spied(session, target_agent_id):
        finalize = real_in_transaction(session, target_agent_id)
        # Right after the call, still uncommitted: the channel must already be gone from this transaction.
        spy["remaining_in_txn"] = (
            session.query(InputChannel).filter_by(id=late["channel_id"]).count()
        )
        spy["called"] = True
        return finalize

    monkeypatch.setattr(purge, "purge_for_agent_in_transaction", spied)

    assert AgentService().delete_agent(db, a_id) is True
    assert spy == {"remaining_in_txn": 0, "called": True}
    assert db.query(Agent).filter_by(agent_id=a_id).count() == 0
    assert (
        db.query(Conversation)
        .filter_by(conversation_id=late["conversation_id"])
        .count()
        == 0
    )
    assert (
        late["thread"] == (b_id, late["thread"][1]) and late["thread"] in threads
    )  # B's checkpoint thread
    assert [
        path for path in late["paths"] if os.path.exists(path)
    ] == []  # B's files under tmp_path


def test_delete_agent_fails_closed_when_the_last_purge_fails(
    db, fake_app, fake_ai_service, monkeypatch
):
    from tests.factories import AgentFactory, configure_factories

    configure_factories(db)
    agent = AgentFactory(app=fake_app, ai_service=fake_ai_service)
    db.commit()
    agent_id = agent.agent_id

    def boom(session, target):
        raise purge.ChannelPurgeBusyError

    monkeypatch.setattr(purge, "purge_for_agent_in_transaction", boom)
    assert AgentService().delete_agent(db, agent_id) is False
    assert db.query(Agent).filter_by(agent_id=agent_id).count() == 1


def test_purge_without_channels_leaves_the_session_lock_timeout_alone(
    db, fake_app, fake_ai_service
):
    from tests.factories import AgentFactory, configure_factories

    configure_factories(db)
    agent = AgentFactory(app=fake_app, ai_service=fake_ai_service)
    db.commit()
    before = db.execute(text("SHOW lock_timeout")).scalar()
    purge.purge_for_agent(db, agent.agent_id)
    purge.purge_for_app(db, fake_app.app_id)
    assert db.execute(text("SHOW lock_timeout")).scalar() == before
    late = purge.purge_for_agent_in_transaction(db, agent.agent_id)
    late()
    assert db.execute(text("SHOW lock_timeout")).scalar() == before
