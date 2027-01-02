"""Tests with data of the real `agsilo003` migration (the "save files" setting of an attached silo).

Same ephemeral-database + real `alembic` CLI pattern as test_agsilo002_migration.py, whose helpers it uses.

Requires: the `db_test` docker-compose service on port 5433.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url

from tests.integration import test_agsilo002_migration as previous

EPHEMERAL_DB_NAME = "mattin_test_agsilo003_round_trip"


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(previous, "EPHEMERAL_DB_NAME", EPHEMERAL_DB_NAME)
    if url := os.environ.get("TEST_DATABASE_URL"):  # CREATE/DROP DATABASE from the database of this run
        monkeypatch.setattr(previous, "MAINTENANCE_DB", make_url(url).database)
    yield from previous.ephemeral_db.__wrapped__()


@pytest.fixture
def state(engine):
    """At agsilo002: one agent with silos a, b, c."""
    previous._alembic_ok("upgrade", "agsilo001")
    silos, ids = previous._seed(engine, one=None)
    agent = ids["one"]
    previous._alembic_ok("upgrade", "agsilo002")
    with engine.begin() as conn:
        for position, silo in enumerate(silos):
            previous._attach(conn, agent, silo, position)
    return engine, agent, silos


def _saving(engine):
    with engine.connect() as conn:
        query = text("SELECT silo_id, can_save_files FROM agent_silos ORDER BY position")
        return dict(conn.execute(query).tuples().all())


def _turn_on(engine, *silos):
    with engine.begin() as conn:
        for silo in silos:
            conn.execute(text("UPDATE agent_silos SET can_save_files = true WHERE silo_id = :s"), {"s": silo})


def _columns(engine):
    return {c["name"]: c for c in inspect(engine).get_columns("agent_silos")}


def test_the_setting_is_off_for_migrated_and_new_rows(state):
    engine, agent, (a, b, c) = state
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM agent_silos WHERE silo_id = :s"), {"s": c})

    previous._alembic_ok("upgrade", "agsilo003")
    with engine.begin() as conn:
        previous._attach(conn, agent, c, 2)

    assert _saving(engine) == {a: False, b: False, c: False}
    column = _columns(engine)["can_save_files"]
    assert (column["nullable"], column["default"]) == (False, "false")


def test_downgrade_prints_the_rows_that_have_it_on_and_upgrading_again_leaves_them_off(state):
    engine, agent, (a, b, c) = state
    previous._alembic_ok("upgrade", "agsilo003")
    _turn_on(engine, c, a)

    output = previous._alembic_ok("downgrade", "agsilo002")

    assert [line for line in output.splitlines() if line.startswith("agsilo003 downgrade")] == [
        f"agsilo003 downgrade: 'save files' is on for agent_id={agent}, silo_id={silo}; the setting is lost and is "
        f"off after upgrading again."
        for silo in (a, c)
    ]
    assert "can_save_files" not in _columns(engine) and previous._version(engine) == "agsilo002"
    assert previous._rows(engine) == {agent: [a, b, c]}

    previous._alembic_ok("upgrade", "agsilo003")
    assert _saving(engine) == {a: False, b: False, c: False}
    assert "agsilo003 downgrade" not in previous._alembic_ok("downgrade", "agsilo002")


def test_the_sql_scripts_do_the_same(state):
    engine, agent, (a, b, c) = state
    upgrade = previous._script("upgrade", "agsilo002:agsilo003")
    downgrade = previous._script("downgrade", "agsilo003:agsilo002")

    previous._run_script(upgrade)
    assert previous._version(engine) == "agsilo003" and _saving(engine) == {a: False, b: False, c: False}

    _turn_on(engine, b)
    notices = previous._run_script(downgrade)

    [notice] = [n.strip() for n in notices if "agsilo003" in n]
    assert notice == (
        f"NOTICE:  agsilo003 downgrade: 'save files' is on for agent_id={agent}, silo_id={b}; the setting is lost and "
        f"is off after upgrading again."
    )
    assert previous._version(engine) == "agsilo002" and "can_save_files" not in _columns(engine)
