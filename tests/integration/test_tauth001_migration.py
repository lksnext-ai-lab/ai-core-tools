"""Round-trip test of the real `tauth001` migration (DENIED tool-call status + policy columns).

Uses an ephemeral database migrated through the real Alembic chain (same pattern as
`tests/integration/a2a_server/test_a2a001_migration_round_trip.py`): start at the parent
revision with a seeded tool-call row, upgrade, downgrade, upgrade again.

Requires: the `db_test` docker-compose service on port 5433.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import create_engine, inspect, text

REPO_ROOT = Path(__file__).resolve().parents[2]

DB_HOST = "localhost"
DB_PORT = "5433"
DB_USER = "test_user"
DB_PASSWORD = "test_pass"  # pragma: allowlist secret
MAINTENANCE_DB = "test_db"
EPHEMERAL_DB_NAME = "mattin_test_tauth001_round_trip"

PARENT_REVISION = "a2ac001"


def _admin_connection():
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD, dbname=MAINTENANCE_DB
    )
    conn.autocommit = True
    return conn


def _drop_db() -> None:
    conn = _admin_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{EPHEMERAL_DB_NAME}" WITH (FORCE)')
    finally:
        conn.close()


def _run_alembic(*args: str) -> None:
    env = dict(os.environ)
    env.update(
        DATABASE_USER=DB_USER,
        DATABASE_PASSWORD=DB_PASSWORD,
        DATABASE_HOST=DB_HOST,
        DATABASE_PORT=DB_PORT,
        DATABASE_NAME=EPHEMERAL_DB_NAME,
    )
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed (rc={result.returncode}).\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )


@pytest.fixture
def ephemeral_db():
    _drop_db()
    conn = _admin_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{EPHEMERAL_DB_NAME}"')
    finally:
        conn.close()
    engine = create_engine(
        f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{EPHEMERAL_DB_NAME}",
        pool_pre_ping=True,
    )
    try:
        yield engine
    finally:
        engine.dispose()
        _drop_db()


def _columns(engine) -> dict:
    return {c["name"]: c for c in inspect(engine).get_columns("agent_tool_call")}


def _enum_labels(engine) -> set:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                "WHERE t.typname = 'agent_tool_call_status'"
            )
        ).all()
    return {r[0] for r in rows}


def _insert_tool_call(engine, status: str, **extra) -> None:
    """Insert one agent_tool_call (+ its event) with FK checks off (no App/Agent fixtures needed)."""
    cols = ["tool_call_id", "event_id", "tool_name", "tool_type", "status", "started_at"]
    vals = [":tcid", ":eid", "'t'", "'MCP'", ":status", "now()"]
    params = {"tcid": str(uuid.uuid4()), "eid": str(uuid.uuid4()), "status": status}
    for k, v in extra.items():
        cols.append(k)
        vals.append(f":{k}")
        params[k] = v
    with engine.begin() as conn:
        conn.execute(text("SET session_replication_role = replica"))
        conn.execute(
            text(f"INSERT INTO agent_tool_call ({', '.join(cols)}) VALUES ({', '.join(vals)})"),
            params,
        )


def _count(engine, status: str | None = None) -> int:
    with engine.connect() as conn:
        if status is None:
            return conn.execute(text("SELECT count(*) FROM agent_tool_call")).scalar_one()
        return conn.execute(
            text("SELECT count(*) FROM agent_tool_call WHERE status::text = :s"), {"s": status}
        ).scalar_one()


def test_tauth001_upgrade_downgrade_upgrade(ephemeral_db):
    _run_alembic("upgrade", PARENT_REVISION)
    cols = _columns(ephemeral_db)
    assert "policy_reason" not in cols and "policy_would_deny" not in cols
    assert "DENIED" not in _enum_labels(ephemeral_db)
    _insert_tool_call(ephemeral_db, "ERROR")

    _run_alembic("upgrade", "tauth001")
    cols = _columns(ephemeral_db)
    assert cols["policy_reason"]["nullable"] is True
    assert cols["policy_reason"]["type"].length == 32
    assert cols["policy_would_deny"]["nullable"] is False
    assert "DENIED" in _enum_labels(ephemeral_db)
    with ephemeral_db.connect() as conn:
        row = conn.execute(text("SELECT policy_reason, policy_would_deny FROM agent_tool_call")).one()
    assert row == (None, False), "pre-existing row must read NULL / false"

    _insert_tool_call(ephemeral_db, "DENIED", policy_reason="tool_not_allowed")
    _insert_tool_call(ephemeral_db, "SUCCESS", policy_would_deny=True)
    assert _count(ephemeral_db) == 3

    _run_alembic("downgrade", PARENT_REVISION)
    cols = _columns(ephemeral_db)
    assert "policy_reason" not in cols and "policy_would_deny" not in cols
    # DENIED rows deleted; the rest survive; the enum value stays (PostgreSQL cannot drop it).
    assert _count(ephemeral_db) == 2
    assert "DENIED" in _enum_labels(ephemeral_db)

    # Idempotent re-upgrade (ADD VALUE IF NOT EXISTS).
    _run_alembic("upgrade", "tauth001")
    assert "policy_reason" in _columns(ephemeral_db)
    assert _count(ephemeral_db, "DENIED") == 0
