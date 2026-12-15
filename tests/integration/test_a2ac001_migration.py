"""Round-trip test of the real `a2ac001` migration (A2A client connections).

Same ephemeral-database + real `alembic` CLI pattern as test_ichat004_migration.py.

Requires: the `db_test` docker-compose service on port 5433.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]

DB_HOST = "localhost"
DB_PORT = "5433"
DB_SUPERUSER = "test_user"
DB_SUPERUSER_PASSWORD = "test_pass"  # pragma: allowlist secret
MAINTENANCE_DB = "test_db"
EPHEMERAL_DB_NAME = "mattin_test_a2ac001_round_trip"
PARENT_REVISION = "siloidx001"
TABLES = {"a2a_connection", "agent_a2a_connection", "a2a_connection_context"}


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


def _run_alembic(*args: str, db_name: str = EPHEMERAL_DB_NAME) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(
        DATABASE_USER=DB_SUPERUSER,
        DATABASE_PASSWORD=DB_SUPERUSER_PASSWORD,
        DATABASE_HOST=DB_HOST,
        DATABASE_PORT=DB_PORT,
        DATABASE_NAME=db_name,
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


def _tables(engine):
    return TABLES & set(inspect(engine).get_table_names())


def _ondelete(engine, table):
    return {
        (fk["constrained_columns"][0], fk["referred_table"]): (fk.get("options") or {}).get("ondelete")
        for fk in inspect(engine).get_foreign_keys(table)
    }


def _seed(conn):
    app_id = conn.execute(text(
        'INSERT INTO "App" (name, slug) VALUES (\'a2ac app\', \'a2ac-app\') RETURNING app_id')).scalar_one()
    agent_id = conn.execute(text(
        'INSERT INTO "Agent" (name, app_id, type) VALUES (\'a\', :a, \'agent\') RETURNING agent_id'),
        {"a": app_id}).scalar_one()
    conv_id = conn.execute(text(
        'INSERT INTO "Conversation" (agent_id, session_id, source, created_at, updated_at, message_count) '
        "VALUES (:a, 's1', 'PLAYGROUND', now(), now(), 0) RETURNING conversation_id"),
        {"a": agent_id}).scalar_one()
    return app_id, agent_id, conv_id


def _connection(conn, app_id, name="c1", tool="remote_one"):
    return conn.execute(text(
        "INSERT INTO a2a_connection (app_id, name, tool_name, card_url) VALUES (:a, :n, :t, 'https://x.example/card') "
        "RETURNING id"), {"a": app_id, "n": name, "t": tool}).scalar_one()


def test_upgrade_creates_tables_constraints_and_fk_rules(ephemeral_db):
    _alembic_ok("upgrade", PARENT_REVISION)
    assert not _tables(ephemeral_db)
    _alembic_ok("upgrade", "a2ac001")
    assert _tables(ephemeral_db) == TABLES
    insp = inspect(ephemeral_db)
    uniques = {tuple(u["column_names"]) for u in insp.get_unique_constraints("a2a_connection")}
    assert {("app_id", "name"), ("app_id", "tool_name")} <= uniques
    checks = {c["name"] for c in insp.get_check_constraints("a2a_connection")}
    assert "ck_a2a_connection_verification_status" in checks
    assert _ondelete(ephemeral_db, "a2a_connection") == {("app_id", "App"): "CASCADE"}
    assert _ondelete(ephemeral_db, "agent_a2a_connection") == {
        ("agent_id", "Agent"): "CASCADE", ("connection_id", "a2a_connection"): "CASCADE"}
    assert _ondelete(ephemeral_db, "a2a_connection_context") == {
        ("conversation_id", "Conversation"): "CASCADE", ("connection_id", "a2a_connection"): "CASCADE"}
    assert "ix_a2a_connection_app_id" in {i["name"] for i in insp.get_indexes("a2a_connection")}
    assert "ix_agent_a2a_connection_connection_id" in {i["name"] for i in insp.get_indexes("agent_a2a_connection")}
    assert "ix_a2a_connection_context_connection_id" in {
        i["name"] for i in insp.get_indexes("a2a_connection_context")}
    with ephemeral_db.connect() as conn:
        labels = {r[0] for r in conn.execute(text(
            "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
            "WHERE t.typname = 'agent_tool_call_type'"))}
    assert "A2A" in labels
    _alembic_ok("upgrade", "a2ac001")  # idempotent


def test_unique_and_check_constraints_are_enforced(ephemeral_db):
    _alembic_ok("upgrade", "a2ac001")
    with ephemeral_db.begin() as conn:
        app_id, _, _ = _seed(conn)
        _connection(conn, app_id)
    with pytest.raises(IntegrityError):
        with ephemeral_db.begin() as conn:
            _connection(conn, app_id, name="other name", tool="remote_one")
    with pytest.raises(IntegrityError):
        with ephemeral_db.begin() as conn:
            _connection(conn, app_id, name="c1", tool="remote_two")
    with pytest.raises(IntegrityError):
        with ephemeral_db.begin() as conn:
            conn.execute(text("UPDATE a2a_connection SET last_verification_status = 'bogus'"))
    with ephemeral_db.connect() as conn:  # defaults
        row = conn.execute(text(
            "SELECT auth_config, selected_skill_ids, send_files_enabled FROM a2a_connection")).one()
    assert row.auth_config == {"scheme": "none"} and row.selected_skill_ids == [] and row.send_files_enabled is False


def test_cascades_from_conversation_connection_agent_and_app(ephemeral_db):
    _alembic_ok("upgrade", "a2ac001")
    with ephemeral_db.begin() as conn:
        app_id, agent_id, conv_id = _seed(conn)
        c1 = _connection(conn, app_id, "c1", "t1")
        c2 = _connection(conn, app_id, "c2", "t2")
        for c in (c1, c2):
            conn.execute(text("INSERT INTO agent_a2a_connection VALUES (:a, :c)"), {"a": agent_id, "c": c})
            conn.execute(text(
                "INSERT INTO a2a_connection_context (conversation_id, connection_id, remote_context_id) "
                "VALUES (:v, :c, 'ctx')"), {"v": conv_id, "c": c})

    def count(conn, table):
        return conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()

    with ephemeral_db.begin() as conn:  # deleting a connection removes its links + contexts
        conn.execute(text("DELETE FROM a2a_connection WHERE id = :c"), {"c": c1})
        assert count(conn, "agent_a2a_connection") == 1 and count(conn, "a2a_connection_context") == 1
    with ephemeral_db.begin() as conn:  # deleting the conversation removes its contexts only
        conn.execute(text('DELETE FROM "Conversation" WHERE conversation_id = :v'), {"v": conv_id})
        assert count(conn, "a2a_connection_context") == 0
        assert count(conn, "a2a_connection") == 1 and count(conn, "agent_a2a_connection") == 1
    with ephemeral_db.begin() as conn:  # deleting the agent removes the link, not the connection
        conn.execute(text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": agent_id})
        assert count(conn, "agent_a2a_connection") == 0 and count(conn, "a2a_connection") == 1
    with ephemeral_db.begin() as conn:  # deleting the app removes its connections
        conn.execute(text('DELETE FROM "App" WHERE app_id = :a'), {"a": app_id})
        assert count(conn, "a2a_connection") == 0


def test_downgrade_drops_tables_and_upgrade_works_again(ephemeral_db):
    _alembic_ok("upgrade", "a2ac001")
    _alembic_ok("downgrade", "-1")
    assert not _tables(ephemeral_db)
    _alembic_ok("upgrade", "a2ac001")
    assert _tables(ephemeral_db) == TABLES


def test_single_alembic_head():
    result = _run_alembic("heads")
    assert result.returncode == 0, result.stderr
    heads = [line for line in result.stdout.splitlines() if "(head)" in line]
    assert len(heads) == 1, result.stdout
