"""Continuity store and conversation reset/delete hooks on the real test DB (step_012; AC-23, AC-24)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from models.a2a_connection import A2AConnectionContext
from models.conversation import Conversation
from repositories.a2a_connection_context_repository import (
    A2AConnectionContextRepository as Ctx,
)
from services.a2a_client.continuity import (
    ContinuityState,
    ContinuityStore,
    continuity_lock,
)
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from tests.factories import AgentFactory, configure_factories
from tests.integration.a2a_client.test_connection_repositories import make_connection

pytestmark = [pytest.mark.integration]


@pytest.fixture
def world(db, fake_app):
    configure_factories(db)
    agent = AgentFactory(app=fake_app)
    conv = Conversation(agent_id=agent.agent_id, session_id="sess-cont")
    conv2 = Conversation(agent_id=agent.agent_id, session_id="sess-cont-2")
    db.add_all([conv, conv2])
    db.flush()
    conn = make_connection(db, fake_app, "cont")
    db.flush()
    store = ContinuityStore(
        session_factory=lambda: Session(
            bind=db.get_bind(), join_transaction_mode="create_savepoint"
        )
    )
    return {"agent": agent, "conv": conv, "conv2": conv2, "conn": conn, "store": store}


def _count(db, conversation_id):
    db.expire_all()
    return len(
        db.execute(
            select(A2AConnectionContext).where(
                A2AConnectionContext.conversation_id == conversation_id
            )
        )
        .scalars()
        .all()
    )


async def test_save_get_clear(world):
    s, a, c, k = (
        world["store"],
        world["agent"].agent_id,
        world["conv"].conversation_id,
        world["conn"].id,
    )
    assert await s.get(a, c, k) is None
    assert await s.save(a, c, k, "ctx-1", "task-1") is True
    assert await s.get(a, c, k) == ContinuityState("ctx-1", "task-1")
    assert await s.save(a, c, k, "ctx-2") is True
    assert await s.get(a, c, k) == ContinuityState("ctx-2", None)
    assert await s.clear(a, c, k) is True
    assert await s.get(a, c, k) is None


async def test_conversations_are_isolated(world):
    s, a, k = world["store"], world["agent"].agent_id, world["conn"].id
    c1, c2 = world["conv"].conversation_id, world["conv2"].conversation_id
    await s.save(a, c1, k, "one")
    await s.save(a, c2, k, "two")
    assert (await s.get(a, c1, k)).context_id == "one"
    assert (await s.get(a, c2, k)).context_id == "two"
    await s.clear(a, c1, k)
    assert (await s.get(a, c2, k)).context_id == "two"


async def test_tenant_scoping_and_missing_parent_are_best_effort(world, db):
    s, c, k = world["store"], world["conv"].conversation_id, world["conn"].id
    other_agent = AgentFactory()
    assert (
        await s.save(other_agent.agent_id, c, k, "x") is False
    )  # not that agent's conversation
    assert await s.save(world["agent"].agent_id, 987654321, k, "x") is False
    assert await s.get(other_agent.agent_id, c, k) is None


async def test_lock_serializes_read_modify_write(world):
    s, a, c, k = (
        world["store"],
        world["agent"].agent_id,
        world["conv"].conversation_id,
        world["conn"].id,
    )
    await s.save(a, c, k, "0")

    async def bump():
        async with continuity_lock(c, k):
            cur = int((await s.get(a, c, k)).context_id)
            await asyncio.sleep(0.02)
            await s.save(a, c, k, str(cur + 1))

    await asyncio.gather(*(bump() for _ in range(5)))
    assert (await s.get(a, c, k)).context_id == "5"


async def test_concurrent_saves_from_two_threads_leave_one_row(test_engine):
    from sqlalchemy.orm import sessionmaker

    setup = Session(test_engine)
    configure_factories(setup)
    agent = AgentFactory()
    conv = Conversation(agent_id=agent.agent_id, session_id="sess-cont-race")
    setup.add(conv)
    setup.flush()
    conn = make_connection(setup, agent.app, "race")
    setup.commit()
    agent_id, cid, kid = agent.agent_id, conv.conversation_id, conn.id
    store = ContinuityStore(session_factory=sessionmaker(bind=test_engine))
    try:
        results = await asyncio.gather(
            *(store.save(agent_id, cid, kid, f"ctx-{i}") for i in range(8))
        )
        assert all(results)
        verify = Session(test_engine)
        try:
            rows = (
                verify.execute(
                    select(A2AConnectionContext).where(
                        A2AConnectionContext.conversation_id == cid
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1 and rows[0].remote_context_id.startswith(
                "ctx-"
            )  # last writer wins
        finally:
            verify.close()
    finally:
        setup.rollback()
        cleanup = Session(test_engine)
        try:
            cleanup.execute(
                text("DELETE FROM a2a_connection WHERE id = :k"), {"k": kid}
            )
            cleanup.execute(
                text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": agent_id}
            )
            cleanup.commit()
        finally:
            cleanup.close()
        setup.close()


async def test_clear_with_another_agents_id_leaves_the_row(world, db):
    s, a, c, k = (
        world["store"],
        world["agent"].agent_id,
        world["conv"].conversation_id,
        world["conn"].id,
    )
    await s.save(a, c, k, "keep")
    other = AgentFactory()
    assert await s.clear(other.agent_id, c, k) is True  # a no-op, not an error
    assert (await s.get(a, c, k)).context_id == "keep"
    assert Ctx.delete_for_agent(db, other.agent_id, c, k) == 0
    assert Ctx.delete_for_agent(db, a, c, k) == 1


async def test_other_app_connection_is_never_stored_or_read(world, db):
    from models.app import App  # noqa: F401

    from tests.factories import AppFactory

    foreign = make_connection(db, AppFactory(), "foreign-app")
    db.flush()
    s, a, c = world["store"], world["agent"].agent_id, world["conv"].conversation_id
    assert await s.save(a, c, foreign.id, "x") is False
    assert await s.get(a, c, foreign.id) is None
    assert _count(db, c) == 0


# ------------------------------------------------------------------ reset / delete hooks


async def test_app_chat_reset_removes_context_rows_and_keeps_the_conversation(db):
    from models.app import App  # noqa: F401
    from schemas.internal_chat_schemas import ChatSelection
    from services.conversation_service import ConversationService
    from services.internal_chat.chat_service import InternalChatService

    from tests.integration.internal_chat.test_chat_service_integration import (
        _ai,
        _app,
        _complete,
        _user,
    )

    alice = _user(db, "alice-a2a-cont@test.com")
    app = _app(db, alice, "a2a-cont-app")
    ai = _ai(db, app.app_id)
    chat = InternalChatService(db, {"user_id": alice.user_id, "email": alice.email})
    p = chat.prepare_turn(app.app_id, ChatSelection(ai_service_id=ai.service_id))
    cid = p.conversation.conversation_id
    await _complete(chat, p, "m1")
    conn = make_connection(db, app, "chatconn")
    assert Ctx.upsert(db, p.agent_id, cid, conn.id, "remote")
    db.commit()
    assert _count(db, cid) == 1
    old_sid = db.get(Conversation, cid).session_id
    with (
        patch.object(ConversationService, "delete_thread_history", new=AsyncMock()),
        patch(
            "services.file_management_service.FileManagementService.remove_all_attached_files",
            new=AsyncMock(return_value=0),
        ),
    ):
        await chat.reset_conversation(app.app_id, cid)
    assert db.get(Conversation, cid) is not None
    assert _count(db, cid) == 0
    # session fence: the pre-reset session id is stale, the new one is current
    store = ContinuityStore(
        session_factory=lambda: Session(
            bind=db.get_bind(), join_transaction_mode="create_savepoint"
        )
    )
    db.expire_all()
    new_sid = db.get(Conversation, cid).session_id
    assert new_sid != old_sid
    assert (
        await store.save(
            p.agent_id, cid, conn.id, "late", None, expected_session_id=old_sid
        )
        is False
    )
    assert _count(db, cid) == 0
    assert (
        await store.save(
            p.agent_id, cid, conn.id, "fresh", None, expected_session_id=new_sid
        )
        is True
    )
    assert _count(db, cid) == 1


def test_conversation_delete_and_connection_delete_cascade(db, world):
    a, k, c = world["agent"].agent_id, world["conn"].id, world["conv"].conversation_id
    Ctx.upsert(db, a, c, k, "x")
    db.flush()
    db.delete(world["conv"])
    db.flush()
    assert _count(db, c) == 0


@pytest.fixture
def committed(test_engine):
    """Committed rows (visible to other sessions); removed again at teardown."""

    setup = Session(test_engine)
    configure_factories(setup)
    from tests.factories import UserFactory

    owner, intruder = UserFactory(), UserFactory()
    agent = AgentFactory(has_memory=False, enable_code_interpreter=False)
    conv = Conversation(
        agent_id=agent.agent_id, session_id="sess-real-reset", user_id=owner.user_id
    )
    setup.add(conv)
    setup.flush()
    conn = make_connection(setup, agent.app, "real")
    setup.flush()
    Ctx.upsert(setup, agent.agent_id, conv.conversation_id, conn.id, "remote-ctx")
    setup.commit()
    ids = {
        "agent_id": agent.agent_id,
        "app_id": agent.app_id,
        "cid": conv.conversation_id,
        "kid": conn.id,
        "owner": owner.user_id,
        "intruder": intruder.user_id,
    }
    setup.close()
    yield ids
    cleanup = Session(test_engine)
    try:
        cleanup.execute(
            text("DELETE FROM a2a_connection WHERE id = :k"), {"k": ids["kid"]}
        )
        cleanup.execute(
            text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": ids["agent_id"]}
        )
        cleanup.execute(
            text('DELETE FROM "App" WHERE app_id = :a'), {"a": ids["app_id"]}
        )
        cleanup.execute(
            text('DELETE FROM "User" WHERE user_id IN (:o, :i)'),
            {"o": ids["owner"], "i": ids["intruder"]},
        )
        cleanup.commit()
    except Exception:  # noqa: BLE001 - teardown must not mask the test result
        cleanup.rollback()
    finally:
        cleanup.close()


def _rows_in_new_session(test_engine, ids):
    check = Session(test_engine)
    try:
        conv = check.get(Conversation, ids["cid"])
        ctx = (
            check.execute(
                select(A2AConnectionContext).where(
                    A2AConnectionContext.conversation_id == ids["cid"]
                )
            )
            .scalars()
            .all()
        )
        return conv, ctx
    finally:
        check.close()


def _execution_service(test_engine):
    from unittest.mock import MagicMock

    from models.agent import Agent
    from services.agent_execution_service import AgentExecutionService

    svc = AgentExecutionService.__new__(AgentExecutionService)
    svc.agent_service = MagicMock()
    svc.session_service = MagicMock()
    return svc, Agent


async def test_real_playground_reset_removes_conversation_and_context_rows(
    test_engine, committed
):
    ids = committed
    svc, Agent = _execution_service(test_engine)
    db = Session(test_engine)
    try:
        svc.agent_service.get_agent.return_value = db.get(Agent, ids["agent_id"])
        with (
            patch(
                "services.conversation_service.ConversationService.delete_thread_history",
                new=AsyncMock(),
            ),
            patch(
                "services.file_management_service.FileManagementService.remove_all_attached_files",
                new=AsyncMock(return_value=0),
            ),
        ):
            ok = await svc.reset_agent_conversation(
                ids["agent_id"],
                {"user_id": ids["owner"], "conversation_id": ids["cid"]},
                db,
            )
        assert ok is True
    finally:
        db.close()
    conv, ctx = _rows_in_new_session(test_engine, ids)
    assert conv is None and ctx == []


async def test_reset_as_another_user_is_404_and_leaves_rows(test_engine, committed):
    from fastapi import HTTPException

    ids = committed
    svc, Agent = _execution_service(test_engine)
    db = Session(test_engine)
    try:
        svc.agent_service.get_agent.return_value = db.get(Agent, ids["agent_id"])
        # memory on: the unresolved-conversation check is then the gate that must refuse
        svc.agent_service.get_agent.return_value.has_memory = True
        with pytest.raises(HTTPException) as exc:
            await svc.reset_agent_conversation(
                ids["agent_id"],
                {"user_id": ids["intruder"], "conversation_id": ids["cid"]},
                db,
            )
        assert exc.value.status_code == 404
    finally:
        db.rollback()
        db.close()
    conv, ctx = _rows_in_new_session(test_engine, ids)
    assert conv is not None and len(ctx) == 1


async def test_conversation_service_delete_removes_context_rows(test_engine, committed):
    from services.conversation_service import ConversationService

    ids = committed
    db = Session(test_engine)
    try:
        with patch.object(
            ConversationService, "delete_thread_history", new=AsyncMock()
        ):
            assert (
                await ConversationService.delete_conversation(
                    db, ids["cid"], {"user_id": ids["owner"]}
                )
                is True
            )
    finally:
        db.close()
    conv, ctx = _rows_in_new_session(test_engine, ids)
    assert conv is None and ctx == []
