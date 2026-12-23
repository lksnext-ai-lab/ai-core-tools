"""Round-trip test of the real `apikeyhash002` migration (raw API keys -> SHA-256 digests).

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
from sqlalchemy import create_engine, text

from utils.security import hash_api_key

REPO_ROOT = Path(__file__).resolve().parents[2]

DB_HOST = "localhost"
DB_PORT = "5433"
DB_SUPERUSER = "test_user"
DB_SUPERUSER_PASSWORD = "test_pass"  # pragma: allowlist secret
MAINTENANCE_DB = "test_db"
EPHEMERAL_DB_NAME = "mattin_test_apikeyhash002_round_trip"
PARENT_REVISION = "admlog001"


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


RAW_KEYS = ["AbCdEfGh1234567890abcdefghijklmn", "ZyXwVuTs1234567890abcdefghijklmn"]  # pragma: allowlist secret


def _keys(engine):
    with engine.connect() as conn:
        return conn.execute(text('SELECT * FROM "APIKey" ORDER BY key_id')).mappings().all()


def test_upgrade_hashes_existing_keys_and_downgrade_leaves_no_usable_key(ephemeral_db):
    _alembic_ok("upgrade", PARENT_REVISION)
    with ephemeral_db.begin() as conn:
        user_id = conn.execute(text(
            'INSERT INTO "User" (email) VALUES (\'keys@example.com\') RETURNING user_id')).scalar_one()
        app_id = conn.execute(text(
            'INSERT INTO "App" (name, slug) VALUES (\'keys\', \'keys\') RETURNING app_id')).scalar_one()
        for raw in RAW_KEYS:
            conn.execute(text(
                'INSERT INTO "APIKey" (key, name, app_id, user_id, created_at, is_active) '
                "VALUES (:k, 'k', :a, :u, now(), true)"), {"k": raw, "a": app_id, "u": user_id})

    _alembic_ok("upgrade", "apikeyhash002")
    rows = _keys(ephemeral_db)
    digests = [hash_api_key(raw) for raw in RAW_KEYS]
    assert [r["key_hash"] for r in rows] == digests
    assert [r["key_prefix"] for r in rows] == [raw[:8] for raw in RAW_KEYS]
    assert all(r["is_active"] for r in rows)
    assert "key" not in rows[0]

    _alembic_ok("downgrade", PARENT_REVISION)
    rows = _keys(ephemeral_db)
    # The old code compares `key` with what the caller sends: neither the digest nor
    # the original key may work, and the keys must be visibly inactive.
    assert not {r["key"] for r in rows} & {*digests, *RAW_KEYS}
    assert not any(r["is_active"] for r in rows)
    assert "key_prefix" not in rows[0]

    _alembic_ok("upgrade", "apikeyhash002")
