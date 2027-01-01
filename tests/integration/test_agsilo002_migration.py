"""Tests with data of the real `agsilo002` migration (Agent.silo_id is dropped).

Same ephemeral-database + real `alembic` CLI pattern as test_agsilo001_migration.py.

Requires: the `db_test` docker-compose service on port 5433.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import psycopg2
import pytest
from models.agent import Agent
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[2]

DB_HOST = "localhost"
DB_PORT = "5433"
DB_SUPERUSER = "test_user"
DB_SUPERUSER_PASSWORD = "test_pass"  # pragma: allowlist secret
MAINTENANCE_DB = "test_db"
EPHEMERAL_DB_NAME = "mattin_test_agsilo002_round_trip"
BEFORE_SILOS = "apikeyhash002"
STOPPED = "agsilo002 stopped and changed nothing"
FOREIGN_KEY = "Agent_silo_id_fkey"


def _admin_connection():
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, user=DB_SUPERUSER, password=DB_SUPERUSER_PASSWORD, dbname=MAINTENANCE_DB
    )
    conn.autocommit = True
    return conn


def _drop_ephemeral_db() -> None:
    conn = _admin_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{EPHEMERAL_DB_NAME}" WITH (FORCE)')
    finally:
        conn.close()


def _create_ephemeral_db() -> None:
    _drop_ephemeral_db()
    conn = _admin_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{EPHEMERAL_DB_NAME}"')
    finally:
        conn.close()


def _alembic_env(**extra) -> dict:
    return {
        **os.environ,
        "DATABASE_USER": DB_SUPERUSER,
        "DATABASE_PASSWORD": DB_SUPERUSER_PASSWORD,
        "DATABASE_HOST": DB_HOST,
        "DATABASE_PORT": DB_PORT,
        "DATABASE_NAME": EPHEMERAL_DB_NAME,
        **extra,
    }


def _run_alembic(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO_ROOT), env=_alembic_env(), capture_output=True, text=True, timeout=300,
    )


def _alembic_ok(*args: str) -> str:
    result = _run_alembic(*args)
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed (rc={result.returncode}).\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
    return result.stdout


def _script(*args: str) -> str:
    """What ``alembic ... --sql`` writes, which has to run as it is."""
    return _alembic_ok(*args, "--sql")


def _run_script(script: str) -> list[str]:
    """Run a script as psql would, and return the notices it raised."""
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, user=DB_SUPERUSER, password=DB_SUPERUSER_PASSWORD, dbname=EPHEMERAL_DB_NAME
    )
    conn.autocommit = True  # the script has its own BEGIN/COMMIT
    try:
        with conn.cursor() as cur:
            cur.execute(script)
        return list(conn.notices)
    finally:
        conn.close()  # rolls back what a failed script left open


@pytest.fixture
def ephemeral_db():
    _create_ephemeral_db()
    engine = None
    try:
        url = f"postgresql://{DB_SUPERUSER}:{DB_SUPERUSER_PASSWORD}@{DB_HOST}:{DB_PORT}/{EPHEMERAL_DB_NAME}"
        engine = create_engine(url, pool_pre_ping=True)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        _drop_ephemeral_db()


def _insert(conn, table, key, **values):
    columns = ", ".join(values)
    marks = ", ".join(f":{name}" for name in values)
    return conn.execute(text(f'INSERT INTO "{table}" ({columns}) VALUES ({marks}) RETURNING {key}'), values).scalar_one()


def _attach(conn, agent, silo, position):
    conn.execute(
        text("INSERT INTO agent_silos (agent_id, silo_id, position) VALUES (:a, :s, :p)"),
        {"a": agent, "s": silo, "p": position},
    )


def _turn_get_files_off(engine, *pairs):
    with engine.begin() as conn:
        for agent, silo in pairs:
            conn.execute(
                text("UPDATE agent_silos SET can_get_files = false WHERE agent_id = :a AND silo_id = :s"),
                {"a": agent, "s": silo},
            )


def _seed(engine, **agents):
    """An App with silos a, b, c and one agent per keyword: name -> the silo in ``Agent.silo_id`` (or None)."""
    with engine.begin() as conn:
        app = _insert(conn, "App", "app_id", name="app", slug="app")
        silos = [_insert(conn, "Silo", "silo_id", name=n, app_id=app, is_frozen=False) for n in "abc"]
        ids = {
            name: _insert(
                conn, "Agent", "agent_id", name=name, app_id=app,
                type="ocr_agent" if name == "ocr" else "agent", silo_id=None if silo is None else silos[silo],
            )
            for name, silo in agents.items()
        }
    return silos, ids


def _rows(engine):
    """{agent_id: [silo_id, ...]} in order."""
    result: dict = {}
    with engine.connect() as conn:
        query = text("SELECT agent_id, silo_id FROM agent_silos ORDER BY agent_id, position, silo_id")
        for agent_id, silo_id in conn.execute(query):
            result.setdefault(agent_id, []).append(silo_id)
    return result


def _column(engine):
    with engine.connect() as conn:
        return dict(conn.execute(text('SELECT agent_id, silo_id FROM "Agent"')).tuples().all())


def _version(engine):
    with engine.connect() as conn:
        return conn.scalar(text("SELECT version_num FROM alembic_version"))


def _silo_columns(engine):
    return {c["name"] for c in inspect(engine).get_columns("Agent")} & {"silo_id"}


def _silo_foreign_keys(engine):
    return [
        (k["name"], k["constrained_columns"], k["referred_table"], k["referred_columns"], k["options"])
        for k in inspect(engine).get_foreign_keys("Agent") if k["referred_table"] == "Silo"
    ]


@pytest.fixture
def state(ephemeral_db):
    """At agsilo001: agents with zero, one and three silos, and the two ways the two places may differ harmlessly.

    ``unattached`` has a silo_id and no row (written by code that only knew the column); ``first_deleted`` has rows
    and no silo_id (what deleting the first silo left).
    """
    _alembic_ok("upgrade", "agsilo001")
    silos, ids = _seed(ephemeral_db, none=None, one=0, three=2, unattached=1, first_deleted=None, ocr=0)
    a, b, c = silos
    with ephemeral_db.begin() as conn:
        _attach(conn, ids["one"], a, 0)
        _attach(conn, ids["ocr"], a, 0)
        for position, silo in enumerate((c, a, b)):
            _attach(conn, ids["three"], silo, position)
        _attach(conn, ids["first_deleted"], c, 1)
        _attach(conn, ids["first_deleted"], b, 2)
    expected = {
        ids["one"]: [a], ids["ocr"]: [a], ids["three"]: [c, a, b], ids["unattached"]: [b],
        ids["first_deleted"]: [c, b],
    }
    return ephemeral_db, silos, ids, expected


def test_upgrade_attaches_what_is_missing_and_drops_the_column(state):
    engine, _, _, expected = state
    assert _silo_foreign_keys(engine) == [(FOREIGN_KEY, ["silo_id"], "Silo", ["silo_id"], {})]

    _alembic_ok("upgrade", "agsilo002")

    assert _rows(engine) == expected
    assert _silo_columns(engine) == set() and _silo_foreign_keys(engine) == []
    with engine.connect() as conn:
        assert all(value for (value,) in conn.execute(text("SELECT can_get_files FROM agent_silos")))


def test_downgrade_restores_the_first_silo_and_prints_the_others(state):
    engine, silos, ids, expected = state
    a, b, c = silos
    _alembic_ok("upgrade", "agsilo002")
    _turn_get_files_off(engine, (ids["three"], b), (ids["one"], a))

    output = _alembic_ok("downgrade", "agsilo001")

    printed = [line for line in output.splitlines() if line.startswith("agsilo002 downgrade")]
    assert printed == [
        f"agsilo002 downgrade: Agent.silo_id cannot hold all of (agent_id={agent}, silo_id={silo}, "
        f"position={position}, can_get_files={files}); downgrading agsilo001 loses it."
        for agent, silo, position, files in (
            (ids["one"], a, 0, "false"), (ids["three"], a, 1, "true"), (ids["three"], b, 2, "false"),
            (ids["first_deleted"], b, 2, "true"),
        )
    ]
    assert _column(engine) == {
        ids["none"]: None, ids["one"]: a, ids["ocr"]: a, ids["three"]: c, ids["unattached"]: b,
        ids["first_deleted"]: c,
    }
    assert _silo_foreign_keys(engine) == [(FOREIGN_KEY, ["silo_id"], "Silo", ["silo_id"], {})]
    assert _rows(engine) == expected  # still in the table: nothing is lost until agsilo001 goes

    _alembic_ok("upgrade", "agsilo002")
    assert _rows(engine) == expected


def test_the_whole_chain_down_to_before_the_silos_and_up_again(ephemeral_db):
    _alembic_ok("upgrade", BEFORE_SILOS)
    silos, ids = _seed(ephemeral_db, none=None, one=0, three=2)
    a, b, c = silos

    _alembic_ok("upgrade", "head")
    assert _rows(ephemeral_db) == {ids["one"]: [a], ids["three"]: [c]}
    with ephemeral_db.begin() as conn:
        _attach(conn, ids["three"], a, 1)
        _attach(conn, ids["three"], b, 2)

    output = _alembic_ok("downgrade", BEFORE_SILOS)
    assert [f"(agent_id={ids['three']}, silo_id={s}, " in output for s in (a, b, c)] == [True, True, False]
    assert not inspect(ephemeral_db).has_table("agent_silos")
    assert _column(ephemeral_db) == {ids["none"]: None, ids["one"]: a, ids["three"]: c}

    _alembic_ok("upgrade", "head")
    assert _rows(ephemeral_db) == {ids["one"]: [a], ids["three"]: [c]}
    assert _silo_columns(ephemeral_db) == set()


def test_upgrade_stops_and_says_what_to_do_when_silo_id_is_not_attached(state):
    engine, silos, ids, expected = state
    a, _, c = silos
    with engine.begin() as conn:
        conn.execute(text('UPDATE "Agent" SET silo_id = :s WHERE agent_id IN (:x, :y)'),
                     {"s": c, "x": ids["one"], "y": ids["ocr"]})
    rows, column = _rows(engine), _column(engine)

    result = _run_alembic("upgrade", "agsilo002")

    assert result.returncode != 0
    assert STOPPED in result.stderr
    for agent in ("one", "ocr"):
        assert f"agent {ids[agent]} (app " in result.stderr
    assert f"silo_id {c}, attached silos {a}" in result.stderr
    for other in ("none", "three", "unattached", "first_deleted"):
        assert f"agent {ids[other]} (app " not in result.stderr
    assert "UPDATE \"Agent\" SET silo_id = NULL WHERE agent_id = <agent_id>" in result.stderr
    assert _version(engine) == "agsilo001" and _silo_columns(engine) == {"silo_id"}
    assert (_rows(engine), _column(engine)) == (rows, column)  # not even the missing attachment was added

    # The two ways out that the message gives: drop what silo_id says for one agent, attach it for the other.
    with engine.begin() as conn:
        conn.execute(text('UPDATE "Agent" SET silo_id = NULL WHERE agent_id = :a'), {"a": ids["one"]})
        conn.execute(
            text("INSERT INTO agent_silos (agent_id, silo_id, position) "
                 "SELECT :a, :s, max(position) + 1 FROM agent_silos WHERE agent_id = :a"),
            {"a": ids["ocr"], "s": c},
        )
    _alembic_ok("upgrade", "agsilo002")
    assert _rows(engine) == {**expected, ids["ocr"]: [a, c]}


def test_a_stop_while_upgrading_from_agsilo001_leaves_head_upgrade_repeatable(state):
    engine, silos, ids, _ = state
    with engine.begin() as conn:
        conn.execute(text('UPDATE "Agent" SET silo_id = :s WHERE agent_id = :a'), {"s": silos[1], "a": ids["one"]})

    assert _run_alembic("upgrade", "head").returncode != 0
    assert _run_alembic("upgrade", "head").returncode != 0
    assert _version(engine) == "agsilo001"


def test_upgrade_checks_only_after_concurrent_writes_are_done(state):
    """A write that is not committed yet when the upgrade starts is still seen by the check."""
    engine, silos, ids, _ = state
    writer = engine.connect()
    transaction = writer.begin()
    writer.execute(text('UPDATE "Agent" SET silo_id = :s WHERE agent_id = :a'), {"s": silos[1], "a": ids["one"]})
    upgrade = subprocess.Popen(
        [sys.executable, "-m", "alembic", "upgrade", "agsilo002"],
        cwd=str(REPO_ROOT), env=_alembic_env(ALEMBIC_LOCK_TIMEOUT="60s"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        deadline = time.monotonic() + 120
        while True:
            with engine.connect() as conn:
                if conn.scalar(waiting):
                    break
            assert upgrade.poll() is None and time.monotonic() < deadline, "the upgrade never waited for the writer"
            time.sleep(0.1)
        transaction.commit()
        _, stderr = upgrade.communicate(timeout=120)
    finally:
        writer.close()
        if upgrade.poll() is None:
            upgrade.kill()
            upgrade.communicate()

    assert upgrade.returncode != 0 and STOPPED in stderr, stderr
    assert _version(engine) == "agsilo001" and _silo_columns(engine) == {"silo_id"}


def test_the_sql_scripts_do_the_same(state):
    engine, silos, ids, expected = state
    a, b, c = silos
    upgrade = _script("upgrade", "agsilo001:agsilo002")
    downgrade = _script("downgrade", "agsilo002:agsilo001")

    with engine.begin() as conn:
        conn.execute(text('UPDATE "Agent" SET silo_id = :s WHERE agent_id = :a'), {"s": b, "a": ids["one"]})
    with pytest.raises(psycopg2.errors.RaiseException, match=f"agent {ids['one']} .*silo_id {b}, attached silos {a}"):
        _run_script(upgrade)
    assert _version(engine) == "agsilo001" and _silo_columns(engine) == {"silo_id"}

    with engine.begin() as conn:
        conn.execute(text('UPDATE "Agent" SET silo_id = NULL WHERE agent_id = :a'), {"a": ids["one"]})
    _run_script(upgrade)
    assert _version(engine) == "agsilo002" and _silo_columns(engine) == set()
    assert _rows(engine) == expected

    _turn_get_files_off(engine, (ids["three"], b))
    notices = _run_script(downgrade)
    assert [n.split("cannot hold all of ")[1].split(";")[0] for n in notices if "cannot hold" in n] == [
        f"(agent_id={agent}, silo_id={silo}, position={position}, can_get_files={files})"
        for agent, silo, position, files in (
            (ids["three"], a, 1, "true"), (ids["three"], b, 2, "false"), (ids["first_deleted"], b, 2, "true"),
        )
    ]
    assert _version(engine) == "agsilo001" and _column(engine)[ids["three"]] == c


def test_deleting_a_silo_or_an_agent_removes_only_its_rows(state):
    engine, silos, ids, _ = state
    a, b, c = silos
    _alembic_ok("upgrade", "agsilo002")
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM "Silo" WHERE silo_id = :s'), {"s": a})
        conn.execute(text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": ids["first_deleted"]})
        agents = set(conn.scalars(text('SELECT agent_id FROM "Agent"')))

    assert _rows(engine) == {ids["three"]: [c, b], ids["unattached"]: [b]}
    assert agents == set(ids.values()) - {ids["first_deleted"]}  # deleting a silo keeps its agents


def test_the_agent_table_matches_the_model(ephemeral_db):
    _alembic_ok("upgrade", "head")
    inspector = inspect(ephemeral_db)

    assert {c["name"] for c in inspector.get_columns("Agent")} == {c.name for c in Agent.__table__.columns}
