"""Round-trip test with data of the real `agsilo001` migration (agent_silos).

Same ephemeral-database + real `alembic` CLI pattern as test_ichat002_migration.py.

Requires: the `db_test` docker-compose service on port 5433.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
from models.agent import AgentSilo
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[2]

DB_HOST = "localhost"
DB_PORT = "5433"
DB_SUPERUSER = "test_user"
DB_SUPERUSER_PASSWORD = "test_pass"  # pragma: allowlist secret
MAINTENANCE_DB = "test_db"
EPHEMERAL_DB_NAME = "mattin_test_agsilo001_round_trip"
PARENT_REVISION = "apikeyhash002"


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


def _run_alembic(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(
        DATABASE_USER=DB_SUPERUSER,
        DATABASE_PASSWORD=DB_SUPERUSER_PASSWORD,
        DATABASE_HOST=DB_HOST,
        DATABASE_PORT=DB_PORT,
        DATABASE_NAME=EPHEMERAL_DB_NAME,
    )
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=300,
    )


def _alembic_ok(*args: str) -> None:
    result = _run_alembic(*args)
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed (rc={result.returncode}).\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )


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


@pytest.fixture
def seeded(ephemeral_db):
    """The parent revision with agents that share a silo, have their own, are of type OCR or have none."""
    _alembic_ok("upgrade", PARENT_REVISION)
    with ephemeral_db.begin() as conn:
        app = _insert(conn, "App", "app_id", name="app", slug="app")
        shared, own = (_insert(conn, "Silo", "silo_id", name=name, app_id=app, is_frozen=False) for name in "ab")
        agents = {
            _insert(conn, "Agent", "agent_id", name=name, app_id=app, type=kind, silo_id=silo): silo
            for name, kind, silo in (
                ("first", "agent", shared), ("second", "agent", shared), ("own", "agent", own),
                ("ocr", "ocr_agent", own), ("without", "agent", None),
            )
        }
    return ephemeral_db, agents


def _attached(engine):
    with engine.connect() as conn:
        return {tuple(row) for row in conn.execute(text("SELECT agent_id, silo_id, position FROM agent_silos"))}


def _can_get_files(engine):
    with engine.connect() as conn:
        return [value for (value,) in conn.execute(text("SELECT can_get_files FROM agent_silos"))]


def _column(engine):
    with engine.connect() as conn:
        return dict(conn.execute(text('SELECT agent_id, silo_id FROM "Agent"')).tuples().all())


def test_every_silo_is_copied_and_the_round_trip_loses_nothing(seeded):
    engine, agents = seeded
    expected = {(agent, silo, 0) for agent, silo in agents.items() if silo}

    _alembic_ok("upgrade", "agsilo001")
    assert _attached(engine) == expected and _column(engine) == agents
    assert _can_get_files(engine) == [True] * len(expected)  # on for every migrated attachment (FR-24)

    _alembic_ok("downgrade", PARENT_REVISION)
    assert not inspect(engine).has_table("agent_silos") and _column(engine) == agents

    _alembic_ok("upgrade", "agsilo001")
    assert _attached(engine) == expected


def test_deleting_a_silo_or_an_agent_removes_only_its_rows(seeded):
    engine, agents = seeded
    _alembic_ok("upgrade", "agsilo001")
    first, second, own, *_ = agents
    shared_silo, own_silo = agents[first], agents[own]
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO agent_silos VALUES (:a, :s, 1)"), {"a": first, "s": own_silo})
        conn.execute(text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": second})
        conn.execute(text('UPDATE "Agent" SET silo_id = NULL WHERE silo_id = :s'), {"s": own_silo})
        conn.execute(text('DELETE FROM "Silo" WHERE silo_id = :s'), {"s": own_silo})

    assert _attached(engine) == {(first, shared_silo, 0)}


def test_the_table_matches_the_model(ephemeral_db):
    _alembic_ok("upgrade", "head")
    inspector = inspect(ephemeral_db)
    table = AgentSilo.__table__

    assert {c["name"]: c["nullable"] for c in inspector.get_columns("agent_silos")} == {
        c.name: c.nullable for c in table.columns
    }
    assert inspector.get_pk_constraint("agent_silos")["constrained_columns"] == [c.name for c in table.primary_key]
    assert {i["name"] for i in inspector.get_indexes("agent_silos")} == {i.name for i in table.indexes}
    defaults = {c["name"]: c["default"] for c in inspector.get_columns("agent_silos")}
    assert defaults["can_get_files"] == "true" and table.c.can_get_files.server_default.arg == "true"
    assert defaults["can_save_files"] == "false" and table.c.can_save_files.server_default.arg == "false"
    assert {k["options"].get("ondelete") for k in inspector.get_foreign_keys("agent_silos")} == {"CASCADE"}


def test_the_sql_script_can_be_generated_without_a_database():
    result = _run_alembic("upgrade", f"{PARENT_REVISION}:agsilo001", "--sql")

    assert result.returncode == 0, result.stderr
    assert "INSERT INTO agent_silos" in result.stdout and result.stdout.rstrip().endswith("COMMIT;")
