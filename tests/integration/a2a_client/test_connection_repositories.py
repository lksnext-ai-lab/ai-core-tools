"""A2A connection / context repositories on the real test DB: scoping, links, upsert, races (step_008)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from models.a2a_connection import (
    A2AConnection,
    A2AConnectionContext,
    AgentA2AConnection,
)
from models.conversation import Conversation
from repositories.a2a_connection_context_repository import (
    A2AConnectionContextRepository as Ctx,
)
from repositories.a2a_connection_repository import A2AConnectionRepository as Repo
from sqlalchemy import select, update

from tests.factories import AgentFactory, AppFactory, configure_factories

pytestmark = pytest.mark.integration


def make_connection(db, app, name="c"):
    conn = A2AConnection(
        app_id=app.app_id,
        name=name,
        tool_name=f"a2a_{name}",
        card_url="https://a.example/card.json",
        rpc_url="https://a.example/rpc",
        rpc_binding="JSONRPC",
    )
    return Repo.create(db, conn)


@pytest.fixture
def world(db, fake_app):
    configure_factories(db)
    other_app = AppFactory()
    agent = AgentFactory(app=fake_app)
    conv = Conversation(agent_id=agent.agent_id, session_id="sess-repo")
    db.add(conv)
    db.commit()
    conn = make_connection(db, fake_app, "mine")
    foreign = make_connection(db, other_app, "foreign")
    db.commit()
    return {
        "app": fake_app,
        "other_app": other_app,
        "agent": agent,
        "conv": conv,
        "conn": conn,
        "foreign": foreign,
    }


# ------------------------------------------------------------------- scoping


def test_reads_are_scoped_by_app(db, world):
    app, other, conn, foreign = (
        world["app"],
        world["other_app"],
        world["conn"],
        world["foreign"],
    )
    assert Repo.get(db, app.app_id, conn.id).id == conn.id
    assert Repo.get(db, app.app_id, foreign.id) is None  # another App's id
    assert Repo.get(db, other.app_id, conn.id) is None
    assert [c.id for c in Repo.list_by_app(db, app.app_id)] == [conn.id]
    assert Repo.get_by_name(db, app.app_id, "foreign") is None
    assert Repo.get_by_tool_name(db, app.app_id, "a2a_mine").id == conn.id
    assert Repo.valid_ids_for_app(db, [conn.id, foreign.id, 999999], app.app_id) == {
        conn.id
    }
    assert Repo.valid_ids_for_app(db, [], app.app_id) == set()


def test_links_replace_and_read_back(db, world):
    agent, conn = world["agent"], world["conn"]
    second = make_connection(db, world["app"], "second")
    assert (
        Repo.replace_links_for_agent(db, agent.agent_id, [conn.id, second.id, conn.id])
        is True
    )
    assert Repo.links_for_agent(db, agent.agent_id) == sorted([conn.id, second.id])
    assert Repo.replace_links_for_agent(db, agent.agent_id, [second.id]) is True
    assert Repo.links_for_agent(db, agent.agent_id) == [second.id]
    assert Repo.replace_links_for_agent(db, agent.agent_id, []) is True
    assert Repo.links_for_agent(db, agent.agent_id) == []


def test_replace_links_is_pure_data_access_and_only_flushes(db, world):
    """No ownership rule here (the service owns it) and no commit: the caller's rollback undoes it."""
    agent, foreign = world["agent"], world["foreign"]
    assert (
        Repo.replace_links_for_agent(db, agent.agent_id, [foreign.id]) is True
    )  # not validated here
    db.rollback()
    assert Repo.links_for_agent(db, agent.agent_id) == []


def test_replace_links_for_a_missing_agent_returns_false(db, world):
    assert Repo.replace_links_for_agent(db, 987654321, [world["conn"].id]) is False
    assert Repo.agent_app_id(db, 987654321) is None
    assert Repo.agent_app_id(db, world["agent"].agent_id) == world["app"].app_id


def test_usage_counts_and_used_by_exclude_internal_chat(db, world):
    app, conn = world["app"], world["conn"]
    hidden = AgentFactory(app=app, kind="internal_chat")
    Repo.replace_links_for_agent(db, world["agent"].agent_id, [conn.id])
    Repo.replace_links_for_agent(db, hidden.agent_id, [conn.id])
    assert Repo.usage_counts(db, app.app_id) == {conn.id: 1}
    assert Repo.usage_count(db, app.app_id, conn.id) == 1
    assert Repo.used_by(db, app.app_id, conn.id) == [
        (world["agent"].agent_id, world["agent"].name)
    ]
    assert Repo.used_by(db, world["other_app"].app_id, conn.id) == []
    assert Repo.usage_count(db, world["other_app"].app_id, conn.id) == 0


def test_link_fk_failure_returns_false_and_keeps_previous_links_and_session(db, world):
    """The connection vanished between validation and insert: FK violation -> False, savepoint undone."""
    agent, conn = world["agent"], world["conn"]
    keep = make_connection(db, world["app"], "keep")
    assert Repo.replace_links_for_agent(db, agent.agent_id, [keep.id])
    db.commit()
    ghost = conn.id
    Repo.delete(db, conn)

    assert Repo.replace_links_for_agent(db, agent.agent_id, [ghost]) is False
    assert Repo.links_for_agent(db, agent.agent_id) == [
        keep.id
    ]  # the savepoint rolled the delete back
    assert (
        Repo.get(db, world["app"].app_id, keep.id) is not None
    )  # session still usable


def test_caller_pending_flush_errors_are_not_misattributed_to_the_link_write(db, world):
    """Pending caller work is flushed before the savepoint: its own failure surfaces as itself."""
    from sqlalchemy.exc import IntegrityError

    dup = A2AConnection(
        app_id=world["app"].app_id,
        name="mine",
        tool_name="a2a_other",
        card_url="https://x.example",
    )  # same (app, name) as the existing connection
    db.add(dup)
    with pytest.raises(IntegrityError):
        Repo.replace_links_for_agent(db, world["agent"].agent_id, [])
    db.rollback()


def test_get_by_tool_name_and_valid_ids_empty(db, world):
    assert (
        Repo.get_by_tool_name(db, world["app"].app_id, "a2a_mine").id
        == world["conn"].id
    )
    assert (
        Repo.get_by_tool_name(db, world["app"].app_id, "a2a_foreign") is None
    )  # another App's tool name
    assert Repo.get_by_tool_name(db, world["app"].app_id, "nope") is None
    assert Repo.valid_ids_for_app(db, set(), world["app"].app_id) == set()
    assert Repo.valid_ids_for_app(db, [], world["app"].app_id) == set()


# ----------------------------------------------------------------- context repo


def test_upsert_creates_then_replaces_and_advances_updated_at(db, world):
    agent, conv, conn = world["agent"], world["conv"], world["conn"]
    assert (
        Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "ctx-1", "task-1")
        is True
    )
    db.commit()
    row = Ctx.get(db, conv.conversation_id, conn.id)
    assert (row.remote_context_id, row.pending_task_id) == ("ctx-1", "task-1")

    old = datetime(2000, 1, 1, tzinfo=UTC)
    db.execute(
        update(A2AConnectionContext)
        .where(A2AConnectionContext.conversation_id == conv.conversation_id)
        .values(updated_at=old)
    )
    db.commit()
    db.expire_all()
    assert Ctx.get(db, conv.conversation_id, conn.id).updated_at == old

    assert (
        Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "ctx-2", None)
        is True
    )
    db.commit()
    db.expire_all()
    row = Ctx.get(db, conv.conversation_id, conn.id)
    assert (row.remote_context_id, row.pending_task_id) == ("ctx-2", None)
    assert row.updated_at > old + timedelta(
        days=365
    )  # set explicitly: a Core upsert bypasses the ORM onupdate
    assert len(db.execute(select(A2AConnectionContext)).scalars().all()) == 1


def test_context_writes_only_flush(db, world):
    agent, conv, conn = world["agent"], world["conv"], world["conn"]
    assert Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "ctx")
    db.rollback()
    assert (
        Ctx.get(db, conv.conversation_id, conn.id) is None
    )  # nothing was committed behind the caller's back


def test_context_delete_and_delete_for_conversation(db, world):
    agent, conv, conn = world["agent"], world["conv"], world["conn"]
    second = make_connection(db, world["app"], "second")
    Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "a")
    Ctx.upsert(db, agent.agent_id, conv.conversation_id, second.id, "b")
    Ctx.delete(db, conv.conversation_id, conn.id)
    assert Ctx.get(db, conv.conversation_id, conn.id) is None
    assert Ctx.delete_for_conversation(db, conv.conversation_id) == 1
    assert Ctx.get(db, conv.conversation_id, second.id) is None


def test_context_is_tenant_scoped_by_conversation_agent_and_connection_app(db, world):
    app, agent, conv, conn, foreign = (
        world["app"],
        world["agent"],
        world["conv"],
        world["conn"],
        world["foreign"],
    )
    other_agent = AgentFactory(app=app)
    assert Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "mine") is True
    # another agent cannot write into / read this conversation's rows
    assert (
        Ctx.upsert(db, other_agent.agent_id, conv.conversation_id, conn.id, "stolen")
        is False
    )
    assert (
        Ctx.get_for_agent(db, conv.conversation_id, conn.id, other_agent.agent_id)
        is None
    )
    assert (
        Ctx.get_for_agent(
            db, conv.conversation_id, conn.id, agent.agent_id
        ).remote_context_id
        == "mine"
    )
    # a connection of another App can neither be written nor read
    assert (
        Ctx.upsert(db, agent.agent_id, conv.conversation_id, foreign.id, "x") is False
    )
    assert (
        Ctx.get_for_agent(db, conv.conversation_id, foreign.id, agent.agent_id) is None
    )
    assert Ctx.get(db, conv.conversation_id, foreign.id) is None
    # the other agent's value never changed
    assert Ctx.get(db, conv.conversation_id, conn.id).remote_context_id == "mine"


def test_upsert_when_the_connection_was_deleted_mid_call_is_best_effort(
    db, world, caplog
):
    from repositories import a2a_connection_context_repository as module

    module.logger.addHandler(caplog.handler)
    caplog.set_level("INFO")
    try:
        agent, conv, conn = world["agent"], world["conv"], world["conn"]
        pending = make_connection(db, world["app"], "pending-work")
        Repo.delete(db, conn)
        assert (
            Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "ctx")
            is False
        )
        assert "outcome=parent_gone" in caplog.text
    finally:
        module.logger.removeHandler(caplog.handler)
    assert (
        Repo.get(db, world["app"].app_id, pending.id) is not None
    )  # session intact, nothing else lost
    assert (
        Ctx.upsert(db, agent.agent_id, conv.conversation_id, pending.id, "ctx") is True
    )


def test_upsert_when_the_conversation_was_deleted_mid_call_is_best_effort(db, world):
    agent, conv, conn = world["agent"], world["conv"], world["conn"]
    conv_id = conv.conversation_id
    db.delete(conv)
    db.commit()
    assert Ctx.upsert(db, agent.agent_id, conv_id, conn.id, "ctx") is False
    assert Repo.get(db, world["app"].app_id, conn.id) is not None


def test_upsert_fk_violation_race_is_tolerated(db, world, monkeypatch):
    """The parent vanishes after the scoped SELECT matched: the FK violation is swallowed (no 500)."""
    from sqlalchemy.exc import IntegrityError

    class FkError(Exception):
        pgcode = "23503"

    real_execute = db.execute

    def failing(stmt, *a, **kw):
        if "a2a_connection_context" in str(stmt) and "INSERT" in str(stmt).upper():
            raise IntegrityError("stmt", {}, FkError())
        return real_execute(stmt, *a, **kw)

    monkeypatch.setattr(db, "execute", failing)
    assert (
        Ctx.upsert(
            db,
            world["agent"].agent_id,
            world["conv"].conversation_id,
            world["conn"].id,
            "c",
        )
        is False
    )


def test_cascades_from_conversation_and_connection(db, world):
    conv, conn, agent = world["conv"], world["conn"], world["agent"]
    Repo.replace_links_for_agent(db, agent.agent_id, [conn.id])
    Ctx.upsert(db, agent.agent_id, conv.conversation_id, conn.id, "ctx")
    db.commit()
    db.delete(conv)
    db.commit()
    assert db.execute(select(A2AConnectionContext)).scalars().all() == []
    assert Repo.links_for_agent(db, agent.agent_id) == [
        conn.id
    ]  # conversation delete leaves the link
    Repo.delete(db, conn)
    assert db.execute(select(AgentA2AConnection)).scalars().all() == []


def test_update_if_unchanged_is_a_conditional_flush_only_write(db, world):
    conn = world["conn"]
    app_id = world["app"].app_id
    expected = conn.update_date
    assert (
        Repo.update_if_unchanged(
            db, app_id, conn.id, expected, {"send_files_enabled": True}
        )
        == 1
    )
    db.expire_all()
    fresh = Repo.get(db, app_id, conn.id)
    assert fresh.send_files_enabled is True and fresh.update_date > expected
    assert (
        Repo.update_if_unchanged(
            db, app_id, conn.id, expected, {"send_files_enabled": False}
        )
        == 0
    )  # stale
    assert (
        Repo.update_if_unchanged(
            db, world["other_app"].app_id, conn.id, fresh.update_date, {}
        )
        == 0
    )
    db.rollback()  # flush only: nothing was committed behind the caller's back
    assert Repo.get(db, app_id, conn.id).send_files_enabled is False


def test_replace_links_returns_false_when_a_wanted_connection_is_missing(db, world):
    agent, conn = world["agent"], world["conn"]
    assert Repo.replace_links_for_agent(db, agent.agent_id, [conn.id]) is True
    assert (
        Repo.replace_links_for_agent(db, agent.agent_id, [conn.id, 987654321]) is False
    )
    assert Repo.links_for_agent(db, agent.agent_id) == [
        conn.id
    ]  # previous links untouched


def test_concurrent_replaces_serialise_on_the_agent_lock(test_engine):
    """Two real connections: the second writer waits behind the first (lock timeout here, so the test never
    hangs); once the first commits the second replaces its set. The result is one writer's set, not a union."""
    from models.a2a_connection import A2AConnection as Conn
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session
    from utils.db_errors import is_lock_timeout

    setup = Session(test_engine)
    configure_factories(setup)
    agent = AgentFactory()
    app = agent.app
    c1 = Conn(
        app_id=app.app_id,
        name="c1",
        tool_name="a2a_c1",
        card_url="https://x.example/c.json",
    )
    c2 = Conn(
        app_id=app.app_id,
        name="c2",
        tool_name="a2a_c2",
        card_url="https://x.example/c.json",
    )
    setup.add_all([c1, c2])
    setup.commit()
    ids = (agent.agent_id, c1.id, c2.id)
    agent_id, id1, id2 = ids
    writer1, writer2 = Session(test_engine), Session(test_engine)
    try:
        assert (
            Repo.replace_links_for_agent(writer1, agent_id, [id1]) is True
        )  # holds the agent lock, uncommitted

        writer2.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(OperationalError) as exc:
            Repo.replace_links_for_agent(writer2, agent_id, [id2])
        assert is_lock_timeout(exc.value)
        writer2.rollback()

        writer1.commit()
        assert Repo.replace_links_for_agent(writer2, agent_id, [id2]) is True
        writer2.commit()
        verify = Session(test_engine)
        try:
            assert Repo.links_for_agent(verify, agent_id) == [
                id2
            ]  # last writer's set, never the union
        finally:
            verify.close()
    finally:
        for session in (writer1, writer2):
            session.rollback()
            session.close()
        cleanup = Session(test_engine)
        try:
            cleanup.execute(
                text("DELETE FROM agent_a2a_connection WHERE agent_id = :a"),
                {"a": agent_id},
            )
            cleanup.execute(
                text("DELETE FROM a2a_connection WHERE id IN (:x, :y)"),
                {"x": id1, "y": id2},
            )
            cleanup.execute(
                text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": agent_id}
            )
            cleanup.commit()
        finally:
            cleanup.close()
        setup.close()
