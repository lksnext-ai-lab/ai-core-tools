"""Agent A2A specs are read with their own short session in one query (never the request Session)."""

from __future__ import annotations

import asyncio

import pytest
from models.a2a_connection import A2AConnection, AgentA2AConnection
from repositories.a2a_connection_repository import A2AConnectionRepository as Repo
from services.a2a_client import runtime_specs
from services.a2a_client.runtime_specs import build_snapshot, load_specs_for_agent
from services.a2a_client.types import AgentCardInfo
from sqlalchemy import event
from sqlalchemy.orm import Session

from tests.factories import AgentFactory, configure_factories

pytestmark = pytest.mark.integration


class QueryCounter:
    def __init__(self, engine):
        self.engine = engine
        self.count = 0

    def _hit(self, conn, cursor, statement, *a, **k):
        # SAVEPOINT / RELEASE bookkeeping of the test transaction is not a data query.
        if statement.lstrip().upper().startswith("SELECT"):
            self.count += 1

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


@pytest.fixture
def own_sessions(db, monkeypatch):
    """``SessionLocal`` stand-in: a NEW Session on the test transaction's connection (rows are uncommitted)."""
    created: list = []

    def factory():
        session = Session(bind=db.get_bind(), join_transaction_mode="create_savepoint")
        created.append(session)
        return session

    monkeypatch.setattr(runtime_specs, "SessionLocal", factory)
    yield created
    assert all(s is not db for s in created)


def _link(db, app, agent, n):
    for i in range(n):
        conn = A2AConnection(
            app_id=app.app_id,
            name=f"c{agent.agent_id}_{i}",
            tool_name=f"a2a_c{agent.agent_id}_{i}",
            card_url="https://a.example/card.json",
            rpc_url="https://a.example/rpc",
            rpc_binding="JSONRPC",
        )
        Repo.create(db, conn)
        db.add(AgentA2AConnection(agent_id=agent.agent_id, connection_id=conn.id))
    db.commit()


def test_load_specs_for_agent_is_one_query_on_its_own_session(
    db, fake_app, own_sessions
):
    """The turn commits (expiring the request session's objects) before create_agent; the specs are read by
    a worker thread with its OWN session in exactly one query, and the request session is never used."""
    configure_factories(db)
    root = AgentFactory(app=fake_app)
    _link(db, fake_app, root, 8)
    rows = db.query(A2AConnection).filter(A2AConnection.app_id == fake_app.app_id).all()
    for conn in rows:
        conn.card_snapshot = build_snapshot(AgentCardInfo(name=conn.name), {})
    db.commit()  # what the execution service does before building the chain
    agent_id = root.agent_id

    request_session_statements: list = []

    def _record(state):
        request_session_statements.append(state)

    event.listen(db, "do_orm_execute", _record)
    try:
        with QueryCounter(db.get_bind()) as q:
            specs = asyncio.run(asyncio.to_thread(load_specs_for_agent, agent_id))
    finally:
        event.remove(db, "do_orm_execute", _record)

    assert q.count == 1
    assert request_session_statements == []
    assert len(specs) == 8
    assert sorted(sp.connection_id for sp in specs) == sorted(c.id for c in rows)
