"""Query plans of the maintenance queries and the thread-creation sequence, on the real schema."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from db.database import SessionLocal
from models.input_channel_runtime import InputChannelEvent
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels.hashing import conversation_key_hash
from sqlalchemy import insert, text
from sqlalchemy.dialects import postgresql

from tests.integration.input_channels.runtime_support import EXT

pytestmark = pytest.mark.integration

OLD = datetime(2026, 1, 1, tzinfo=UTC)
TERMINAL_ROWS = 30000
OPEN_ROWS = 300


@pytest.fixture
def many_events(world):
    s = SessionLocal()
    try:
        thread = Repo.get_or_lock_thread(
            s, world["a"], conversation_key_hash(world["a"], EXT)
        )
        common = {
            "input_channel_id": world["a"],
            "thread_id": thread.id,
            "action": "run_agent",
            "conversation_kind": "group",
            "correlation_id": "c" * 16,
        }
        rows = [
            {
                **common,
                "event_key_hash": f"t{i}",
                "status": "replied",
                "received_at": OLD + timedelta(seconds=i),
                "finished_at": OLD + timedelta(seconds=i),
            }
            for i in range(TERMINAL_ROWS)
        ]
        rows += [
            {
                **common,
                "event_key_hash": f"o{i}",
                "status": "queued",
                "pending_text": "x",
                "received_at": OLD + timedelta(seconds=i),
            }
            for i in range(OPEN_ROWS)
        ]
        s.execute(insert(InputChannelEvent), rows)
        s.commit()
        s.connection().exec_driver_sql("ANALYZE input_channel_event")
        s.commit()
    finally:
        s.close()
    yield


def _plan(stmt) -> str:
    s = SessionLocal()
    try:
        compiled = stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"render_postcompile": True}
        )
        rows = (
            s.connection()
            .exec_driver_sql("EXPLAIN " + str(compiled), dict(compiled.params))
            .fetchall()
        )
        return "\n".join(r[0] for r in rows)
    finally:
        s.rollback()
        s.close()


def _statements(db):
    """The statement each query executes, captured by a recording session (the queries run for real)."""
    captured = []
    real_execute = db.execute

    def recording(stmt, *a, **kw):
        captured.append(stmt)
        return real_execute(stmt, *a, **kw)

    db.execute = recording
    cutoff = datetime(2099, 1, 1, tzinfo=UTC)
    out = []
    for call in (
        lambda: Repo.stuck_events(db, cutoff, 1000),
        lambda: Repo.non_terminal_events(db, 1000, 0),
        lambda: Repo.queued_without_enqueue(db, cutoff, 1000),
        lambda: Repo.delete_terminal_before(db, OLD + timedelta(seconds=10), 1000),
    ):
        captured.clear()
        call()
        out.append(captured[-1])
    db.rollback()
    return out


def test_open_event_queries_use_the_partial_index_and_never_seq_scan(
    world, many_events, capsys
):
    s = SessionLocal()
    try:
        stuck, non_terminal, queued, delete = _statements(s)
    finally:
        s.close()
    plan = _plan(stuck)
    print(f"\n--- stuck_events\n{plan}")
    assert "ix_input_channel_event_open_received" in plan, plan
    assert "Seq Scan on input_channel_event" not in plan, plan
    plan = _plan(queued)
    print(f"\n--- queued_without_enqueue\n{plan}")
    assert re.search(r"Index (Only )?Scan using \w+ on input_channel_event", plan), plan
    assert "Seq Scan on input_channel_event" not in plan, plan
    plan = _plan(non_terminal)
    print(f"\n--- non_terminal_events\n{plan}")
    assert "Seq Scan on input_channel_event" not in plan, plan
    plan = _plan(delete)
    print(f"\n--- delete_terminal_before\n{plan}")
    assert "Seq Scan on input_channel_event" not in plan, plan


def test_delete_terminal_before_deletes_in_batches_and_skips_locked_rows(
    world, many_events
):
    s, holder = SessionLocal(), SessionLocal()
    try:
        cutoff = OLD + timedelta(seconds=500)
        locked = (
            holder.execute(
                text(
                    "SELECT id FROM input_channel_event WHERE finished_at IS NOT NULL ORDER BY finished_at, id LIMIT 3 FOR UPDATE"
                )
            )
            .scalars()
            .all()
        )
        assert len(locked) == 3
        deleted = Repo.delete_terminal_before(s, cutoff, 100)
        s.commit()
        assert (
            deleted == 100
        )  # the three locked rows were skipped, not waited for, and the batch is still full
        assert (
            s.query(InputChannelEvent).filter(InputChannelEvent.id.in_(locked)).count()
            == 3
        )
    finally:
        holder.rollback()
        holder.close()
        s.close()


def _sequence_value(s) -> int:
    return s.execute(
        text("SELECT last_value FROM input_channel_thread_id_seq")
    ).scalar()


def test_get_or_lock_thread_does_not_burn_a_sequence_value_for_an_existing_thread(
    world,
):
    key = conversation_key_hash(world["a"], "seq")
    s = SessionLocal()
    try:
        first = Repo.get_or_lock_thread(s, world["a"], key)
        s.commit()
        before = _sequence_value(s)
        for _ in range(3):
            again = Repo.get_or_lock_thread(s, world["a"], key)
            s.commit()
            assert again.id == first.id
        assert _sequence_value(s) == before
    finally:
        s.close()
