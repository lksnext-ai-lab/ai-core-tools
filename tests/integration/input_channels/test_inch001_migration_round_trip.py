"""Round-trip and constraint tests of the real `inch001` migration (input channels schema).

Same ephemeral-database + real `alembic` CLI pattern as
`tests/integration/a2a_server/test_a2a001_migration_round_trip.py`: the shared `db` fixture builds
its schema from the ORM models (which already contain everything inch001 adds), so it cannot
exercise the migration itself.

Requires: the `db_test` docker-compose service on port 5433.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import create_engine, func, inspect, text
from sqlalchemy.exc import IntegrityError

REPO_ROOT = Path(__file__).resolve().parents[3]

DB_HOST = "localhost"
DB_PORT = "5433"
DB_SUPERUSER = "test_user"
DB_SUPERUSER_PASSWORD = "test_pass"  # pragma: allowlist secret
MAINTENANCE_DB = "test_db"
ROUND_TRIP_DB = "mattin_test_inch001_round_trip"
CONSTRAINTS_DB = "mattin_test_inch001_constraints"
PARENT_REVISION = "a2ac001"

NEW_TABLES = (
    "input_channel",
    "input_channel_thread",
    "input_channel_conversation_link",
    "input_channel_event",
)
TERMINAL = ("replied", "failed", "unknown", "discarded", "cancelled")
NON_TERMINAL = ("queued", "running", "replying")


def _admin_connection():
    conn = psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_SUPERUSER,
        password=DB_SUPERUSER_PASSWORD,
        dbname=MAINTENANCE_DB,
    )
    conn.autocommit = True
    return conn


def _drop_db(name: str) -> None:
    conn = _admin_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        conn.close()


def _create_db(name: str) -> None:
    _drop_db(name)
    conn = _admin_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
    finally:
        conn.close()


def _run_alembic(db_name: str, *args: str) -> subprocess.CompletedProcess:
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
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _alembic_ok(db_name: str, *args: str) -> None:
    result = _run_alembic(db_name, *args)
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} failed (rc={result.returncode}).\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )


def _engine(db_name: str):
    return create_engine(
        f"postgresql://{DB_SUPERUSER}:{DB_SUPERUSER_PASSWORD}@{DB_HOST}:{DB_PORT}/{db_name}",
        pool_pre_ping=True,
    )


@pytest.fixture
def round_trip_db():
    _create_db(ROUND_TRIP_DB)
    engine = _engine(ROUND_TRIP_DB)
    try:
        yield engine
    finally:
        engine.dispose()
        _drop_db(ROUND_TRIP_DB)


@pytest.fixture(scope="module")
def head_db():
    """One database migrated to head, shared by the constraint tests (each uses its own rows)."""
    _create_db(CONSTRAINTS_DB)
    _alembic_ok(CONSTRAINTS_DB, "upgrade", "head")
    engine = _engine(CONSTRAINTS_DB)
    try:
        yield engine
    finally:
        engine.dispose()
        _drop_db(CONSTRAINTS_DB)


def _enum_labels(conn, type_name: str) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            text(
                "SELECT enumlabel FROM pg_enum JOIN pg_type ON pg_type.oid = pg_enum.enumtypid "
                "WHERE pg_type.typname = :t ORDER BY pg_enum.enumsortorder"
            ),
            {"t": type_name},
        ).fetchall()
    ]


def _new_app_agent(conn) -> tuple[int, int]:
    tag = uuid.uuid4().hex[:12]
    app_id = conn.execute(
        text('INSERT INTO "App" (name, slug) VALUES (:n, :s) RETURNING app_id'),
        {"n": f"app {tag}", "s": f"app-{tag}"},
    ).scalar_one()
    agent_id = conn.execute(
        text(
            'INSERT INTO "Agent" (name, app_id, type) VALUES (:n, :a, :t) RETURNING agent_id'
        ),
        {"n": f"agent {tag}", "a": app_id, "t": "agent"},
    ).scalar_one()
    return app_id, agent_id


def _new_channel(
    conn,
    app_id: int,
    agent_id: int,
    *,
    name: str | None = None,
    public_id: str | None = None,
    provider_key: str = "prov",
    provider_identity: str | None = None,
    reply_language: str = "en",
) -> int:
    return conn.execute(
        text(
            "INSERT INTO input_channel (public_id, app_id, agent_id, provider_key, provider_identity, name, "
            "reply_language, public_config) VALUES (:pid, :app, :agent, :pk, :pi, :name, :lang, '{}') RETURNING id"
        ),
        {
            "pid": public_id or str(uuid.uuid4()),
            "app": app_id,
            "agent": agent_id,
            "pk": provider_key,
            "pi": provider_identity,
            "name": name or f"ch-{uuid.uuid4().hex[:8]}",
            "lang": reply_language,
        },
    ).scalar_one()


def _new_thread(conn, channel_id: int, key: str | None = None) -> int:
    return conn.execute(
        text(
            "INSERT INTO input_channel_thread (input_channel_id, conversation_key_hash) VALUES (:c, :k) RETURNING id"
        ),
        {"c": channel_id, "k": key or uuid.uuid4().hex},
    ).scalar_one()


def _new_event(
    conn,
    channel_id: int,
    thread_id: int,
    *,
    status: str = "queued",
    action: str = "run_agent",
    event_key: str | None = None,
    pending_text: str | None = None,
    pending_reply: str | None = None,
    reply_ref: str | None = None,
) -> int:
    return conn.execute(
        text(
            "INSERT INTO input_channel_event (input_channel_id, thread_id, event_key_hash, action, status, "
            "pending_text, pending_reply, reply_ref, conversation_kind, correlation_id, finished_at) "
            "VALUES (:c, :t, :k, :action, :status, :pt, CAST(:pr AS json), CAST(:rr AS json), 'personal', 'corr', "
            "CASE WHEN :term THEN now() END) "
            "RETURNING id"
        ),
        {
            "c": channel_id,
            "t": thread_id,
            "k": event_key or uuid.uuid4().hex,
            "action": action,
            "status": status,
            "term": status in TERMINAL,
            "pt": pending_text,
            "pr": pending_reply,
            "rr": reply_ref,
        },
    ).scalar_one()


def _new_conversation(
    conn, agent_id: int, *, source: str = "INPUT_CHANNEL", channel_id: int | None = None
) -> int:
    return conn.execute(
        text(
            'INSERT INTO "Conversation" (agent_id, session_id, source, input_channel_id) '
            "VALUES (:a, :s, :src, :ch) RETURNING conversation_id"
        ),
        {
            "a": agent_id,
            "s": f"inch001-{uuid.uuid4()}",
            "src": source,
            "ch": channel_id,
        },
    ).scalar_one()


def _count(conn, table: str, where: str, params: dict) -> int:
    return conn.execute(
        text(f'SELECT count(*) FROM "{table}" WHERE {where}'), params
    ).scalar_one()


CHECKPOINT_TABLES = {
    "checkpoints": "thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', checkpoint_id TEXT NOT NULL",
    "checkpoint_blobs": "thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL, version TEXT NOT NULL",
    "checkpoint_writes": "thread_id TEXT NOT NULL, checkpoint_ns TEXT NOT NULL DEFAULT '', checkpoint_id TEXT NOT NULL, task_id TEXT NOT NULL, idx INTEGER NOT NULL",
}


def _seed_checkpoints(conn, thread_id: str) -> None:
    for table in CHECKPOINT_TABLES:
        values = {
            "checkpoints": "(:t, '', 'c1')",
            "checkpoint_blobs": "(:t, '', 'ch', 'v1')",
            "checkpoint_writes": "(:t, '', 'c1', 'task', 0)",
        }[table]
        conn.execute(text(f"INSERT INTO {table} VALUES {values}"), {"t": thread_id})


def _checkpoint_threads(conn) -> set[str]:
    found: set[str] = set()
    for table in CHECKPOINT_TABLES:
        found |= {r[0] for r in conn.execute(text(f"SELECT thread_id FROM {table}"))}
    return found


def test_inch001_round_trip(round_trip_db):
    engine = round_trip_db
    _alembic_ok(ROUND_TRIP_DB, "upgrade", "head")

    with engine.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id, provider_identity="ident-1")
        thread_id = _new_thread(conn, channel_id, "k1")
        _new_event(conn, channel_id, thread_id, status="replied")
        conversation_id = _new_conversation(conn, agent_id, channel_id=channel_id)
        conn.execute(
            text(
                "INSERT INTO input_channel_conversation_link "
                "(input_channel_id, agent_id, conversation_key_hash, conversation_id) VALUES (:c, :a, 'k1', :conv)"
            ),
            {"c": channel_id, "a": agent_id, "conv": conversation_id},
        )
        # A normal playground conversation and an event using the new caller type.
        kept_conversation = _new_conversation(conn, agent_id, source="PLAYGROUND")
        conn.execute(
            text(
                "INSERT INTO agent_execution_event (event_id, app_id, agent_id, conversation_id, caller_type, "
                "started_at, status) VALUES (:e, :app, :a, :conv, 'INPUT_CHANNEL', now(), 'SUCCESS')"
            ),
            {
                "e": uuid.uuid4(),
                "app": app_id,
                "a": agent_id,
                "conv": kept_conversation,
            },
        )

    with engine.begin() as conn:
        # Orphan-by-column conversation (source set, no channel) and an approval on a channel conversation.
        source_only_conversation = _new_conversation(conn, agent_id, channel_id=None)
        conn.execute(
            text(
                "INSERT INTO hitl_approval (id, app_id, agent_id, conversation_id, thread_id, interrupt_id, "
                "channel, status, actions, created_at, expires_at) VALUES (:id, :app, :a, :conv, 't', 'i', "
                "'input_channel', 'pending', '[]', now(), now() + interval '1 hour')"
            ),
            {
                "id": str(uuid.uuid4()),
                "app": app_id,
                "a": agent_id,
                "conv": conversation_id,
            },
        )
        # LangGraph checkpoint tables (minimal columns; created by AsyncPostgresSaver.setup in production).
        for table, columns in CHECKPOINT_TABLES.items():
            conn.execute(text(f"CREATE TABLE IF NOT EXISTS {table} ({columns})"))
        sessions = dict(
            conn.execute(
                text('SELECT conversation_id, session_id FROM "Conversation"')
            ).fetchall()
        )
        channel_threads = {
            f"thread_{agent_id}_{sessions[conversation_id]}",
            f"thread_{agent_id}_{sessions[source_only_conversation]}",
        }
        kept_thread = f"thread_{agent_id}_{sessions[kept_conversation]}"
        unrelated_thread = "thread_999999_unrelated"
        for thread in (*channel_threads, kept_thread, unrelated_thread):
            _seed_checkpoints(conn, thread)

    with engine.connect() as conn:
        assert "INPUT_CHANNEL" in _enum_labels(conn, "conversationsource")
        assert "INPUT_CHANNEL" in _enum_labels(conn, "agent_execution_caller_type")

    _alembic_ok(ROUND_TRIP_DB, "downgrade", PARENT_REVISION)

    with engine.connect() as conn:
        inspector = inspect(conn)
        for table in NEW_TABLES:
            assert not inspector.has_table(table), (
                f"{table} must not exist after downgrade"
            )
        assert "input_channel_id" not in {
            c["name"] for c in inspector.get_columns("Conversation")
        }
        assert "ix_conversation_input_channel_id" not in {
            i["name"] for i in inspector.get_indexes("Conversation")
        }
        assert (
            _count(conn, "Conversation", "conversation_id = :c", {"c": conversation_id})
            == 0
        )
        assert (
            _count(
                conn, "Conversation", "conversation_id = :c", {"c": kept_conversation}
            )
            == 1
        )
        assert (
            _count(
                conn,
                "Conversation",
                "conversation_id = :c",
                {"c": source_only_conversation},
            )
            == 0
        )
        assert _count(conn, "hitl_approval", "channel = 'input_channel'", {}) == 0
        assert _checkpoint_threads(conn) == {kept_thread, unrelated_thread}
        caller_type = conn.execute(
            text("SELECT caller_type FROM agent_execution_event")
        ).scalar_one()
        assert caller_type == "INTERNAL_PLAYGROUND"
        assert _enum_labels(conn, "conversationsource") == [
            "PLAYGROUND",
            "MARKETPLACE",
            "API",
            "SCHEDULED_TASK",
            "A2A",
            "INTERNAL_CHAT",
        ]
        assert _enum_labels(conn, "agent_execution_caller_type") == [
            "INTERNAL_PLAYGROUND",
            "PUBLIC_API",
            "MCP",
            "AGENT_AS_TOOL",
            "SCHEDULED_TASK",
            "A2A",
            "INTERNAL_CHAT",
        ]
        leftovers = conn.execute(
            text(
                "SELECT typname FROM pg_type WHERE typname IN ('conversationsource_old', "
                "'agent_execution_caller_type_old')"
            )
        ).fetchall()
        assert leftovers == []

    _alembic_ok(ROUND_TRIP_DB, "upgrade", "head")
    # The purge helper is idempotent: running it again over the same data changes nothing.
    migration = _load_migration()
    with engine.begin() as conn:
        migration._purge_channel_conversation_checkpoints(conn)
        migration._purge_channel_conversation_checkpoints(conn)
        assert _checkpoint_threads(conn) == {kept_thread, unrelated_thread}
    with engine.connect() as conn:
        inspector = inspect(conn)
        for table in NEW_TABLES:
            assert inspector.has_table(table)
        assert "INPUT_CHANNEL" in _enum_labels(conn, "conversationsource")


def _load_migration():
    path = REPO_ROOT / "alembic" / "versions" / "inch001_input_channels.py"
    spec = importlib.util.spec_from_file_location("inch001_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unique_app_and_name_and_public_id(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        _new_channel(conn, app_id, agent_id, name="dup", public_id="pid-fixed")
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_app_name"),
        head_db.begin() as conn,
    ):
        _new_channel(conn, app_id, agent_id, name="dup")
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_public_id"),
        head_db.begin() as conn,
    ):
        _new_channel(conn, app_id, agent_id, name="other", public_id="pid-fixed")
    # The same name in another App is fine.
    with head_db.begin() as conn:
        other_app, other_agent = _new_app_agent(conn)
        _new_channel(conn, other_app, other_agent, name="dup")


def test_provider_identity_partial_unique_index(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        ident = f"id-{uuid.uuid4().hex}"
        _new_channel(conn, app_id, agent_id, provider_key="pk", provider_identity=ident)
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_provider_identity"),
        head_db.begin() as conn,
    ):
        other_app, other_agent = _new_app_agent(conn)  # global: even in another App
        _new_channel(
            conn, other_app, other_agent, provider_key="pk", provider_identity=ident
        )
    with head_db.begin() as conn:
        _new_channel(
            conn, app_id, agent_id, provider_key="other-pk", provider_identity=ident
        )  # other provider
        _new_channel(conn, app_id, agent_id, provider_key="pk", provider_identity=None)
        _new_channel(
            conn, app_id, agent_id, provider_key="pk", provider_identity=None
        )  # NULLs coexist


def test_event_and_link_and_thread_uniqueness(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id, "same-key")
        _new_event(conn, channel_id, thread_id, event_key="ev1")
        conv = _new_conversation(conn, agent_id, channel_id=channel_id)
        conn.execute(
            text(
                "INSERT INTO input_channel_conversation_link "
                "(input_channel_id, agent_id, conversation_key_hash, conversation_id) VALUES (:c, :a, 'k', :v)"
            ),
            {"c": channel_id, "a": agent_id, "v": conv},
        )
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_thread_key"),
        head_db.begin() as conn,
    ):
        _new_thread(conn, channel_id, "same-key")
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_event_key"),
        head_db.begin() as conn,
    ):
        _new_event(conn, channel_id, thread_id, event_key="ev1")
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_link_key"),
        head_db.begin() as conn,
    ):
        conv2 = _new_conversation(conn, agent_id, channel_id=channel_id)
        conn.execute(
            text(
                "INSERT INTO input_channel_conversation_link "
                "(input_channel_id, agent_id, conversation_key_hash, conversation_id) VALUES (:c, :a, 'k', :v)"
            ),
            {"c": channel_id, "a": agent_id, "v": conv2},
        )
    # Same event key on another channel is fine.
    with head_db.begin() as conn:
        other = _new_channel(conn, app_id, agent_id)
        _new_event(conn, other, _new_thread(conn, other), event_key="ev1")


def test_check_constraints_status_action_language(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id)
        for status in (*NON_TERMINAL, *TERMINAL):
            _new_event(conn, channel_id, thread_id, status=status)
        for language in ("en", "es", "eu"):
            _new_channel(conn, app_id, agent_id, reply_language=language)
        _new_event(conn, channel_id, thread_id, action="notice")
    for bad_status in ("rate_limited", "done", ""):
        with (
            pytest.raises(IntegrityError, match="ck_input_channel_event_status"),
            head_db.begin() as conn,
        ):
            _new_event(conn, channel_id, thread_id, status=bad_status)
    with (
        pytest.raises(IntegrityError, match="ck_input_channel_event_action"),
        head_db.begin() as conn,
    ):
        _new_event(conn, channel_id, thread_id, action="other")
    with (
        pytest.raises(IntegrityError, match="ck_input_channel_reply_language"),
        head_db.begin() as conn,
    ):
        _new_channel(conn, app_id, agent_id, reply_language="fr")


@pytest.mark.parametrize("terminal", TERMINAL)
@pytest.mark.parametrize("column", ["pending_text", "pending_reply", "reply_ref"])
def test_privacy_check_rejects_payload_on_terminal_update(head_db, terminal, column):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id)
        event_id = _new_event(
            conn,
            channel_id,
            thread_id,
            status="replying",
            pending_text="hello",
            pending_reply='["part"]',
            reply_ref='{"id": "x"}',
        )
    value = "'secret'" if column == "pending_text" else "CAST('[1]' AS json)"
    # Moving to a terminal state while keeping the payload fails ...
    with (
        pytest.raises(
            IntegrityError, match="ck_input_channel_event_terminal_no_payload"
        ),
        head_db.begin() as conn,
    ):
        conn.execute(
            text(
                "UPDATE input_channel_event SET status = :s, finished_at = now() WHERE id = :i"
            ),
            {"s": terminal, "i": event_id},
        )
    # ... clearing only the other two payload columns is not enough either ...
    others = {"pending_text", "pending_reply", "reply_ref"} - {column}
    with (
        pytest.raises(
            IntegrityError, match="ck_input_channel_event_terminal_no_payload"
        ),
        head_db.begin() as conn,
    ):
        conn.execute(
            text(
                f"UPDATE input_channel_event SET status = :s, finished_at = now(), {', '.join(f'{c} = NULL' for c in others)} "
                "WHERE id = :i"
            ),
            {"s": terminal, "i": event_id},
        )
    # ... and writing the column on an already-terminal row fails.
    with head_db.begin() as conn:
        conn.execute(
            text(
                "UPDATE input_channel_event SET status = :s, finished_at = now(), pending_text = NULL, pending_reply = NULL, "
                "reply_ref = NULL WHERE id = :i"
            ),
            {"s": terminal, "i": event_id},
        )
    with (
        pytest.raises(
            IntegrityError, match="ck_input_channel_event_terminal_no_payload"
        ),
        head_db.begin() as conn,
    ):
        conn.execute(
            text(f"UPDATE input_channel_event SET {column} = {value} WHERE id = :i"),
            {"i": event_id},
        )


def test_privacy_check_allows_payload_on_non_terminal(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id)
        for status in NON_TERMINAL:
            _new_event(
                conn,
                channel_id,
                thread_id,
                status=status,
                pending_text="t",
                pending_reply="[]",
                reply_ref="{}",
            )
    # Direct terminal insert with payload is rejected too.
    with (
        pytest.raises(
            IntegrityError, match="ck_input_channel_event_terminal_no_payload"
        ),
        head_db.begin() as conn,
    ):
        _new_event(conn, channel_id, thread_id, status="failed", pending_text="t")


def test_cascade_from_channel_deletes_everything(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        keep_channel = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id, "kc")
        event_id = _new_event(conn, channel_id, thread_id)
        conv = _new_conversation(conn, agent_id, channel_id=channel_id)
        # A conversation linked only through input_channel_id, and an unrelated one.
        conv_no_link = _new_conversation(conn, agent_id, channel_id=channel_id)
        other_conv = _new_conversation(conn, agent_id, source="PLAYGROUND")
        keep_conv = _new_conversation(conn, agent_id, channel_id=keep_channel)
        conn.execute(
            text(
                "INSERT INTO input_channel_conversation_link "
                "(input_channel_id, agent_id, conversation_key_hash, conversation_id) VALUES (:c, :a, 'kc', :v)"
            ),
            {"c": channel_id, "a": agent_id, "v": conv},
        )
    with head_db.begin() as conn:
        conn.execute(text("DELETE FROM input_channel WHERE id = :c"), {"c": channel_id})
    with head_db.connect() as conn:
        assert _count(conn, "input_channel_thread", "id = :i", {"i": thread_id}) == 0
        assert _count(conn, "input_channel_event", "id = :i", {"i": event_id}) == 0
        assert (
            _count(
                conn,
                "input_channel_conversation_link",
                "input_channel_id = :c",
                {"c": channel_id},
            )
            == 0
        )
        assert (
            _count(
                conn,
                "Conversation",
                "conversation_id IN (:a, :b)",
                {"a": conv, "b": conv_no_link},
            )
            == 0
        )
        assert (
            _count(
                conn,
                "Conversation",
                "conversation_id IN (:a, :b)",
                {"a": other_conv, "b": keep_conv},
            )
            == 2
        )


def test_cascade_from_conversation_and_thread_and_agent(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        conv = _new_conversation(conn, agent_id, channel_id=channel_id)
        conn.execute(
            text(
                "INSERT INTO input_channel_conversation_link "
                "(input_channel_id, agent_id, conversation_key_hash, conversation_id) VALUES (:c, :a, 'x', :v)"
            ),
            {"c": channel_id, "a": agent_id, "v": conv},
        )
        thread_id = _new_thread(conn, channel_id)
        event_id = _new_event(conn, channel_id, thread_id)
    # Deleting the Conversation deletes its link (and keeps the channel).
    with head_db.begin() as conn:
        conn.execute(
            text('DELETE FROM "Conversation" WHERE conversation_id = :c'), {"c": conv}
        )
    with head_db.connect() as conn:
        assert (
            _count(
                conn,
                "input_channel_conversation_link",
                "conversation_id = :c",
                {"c": conv},
            )
            == 0
        )
        assert _count(conn, "input_channel", "id = :c", {"c": channel_id}) == 1
    # Deleting the thread deletes its events.
    with head_db.begin() as conn:
        conn.execute(
            text("DELETE FROM input_channel_thread WHERE id = :t"), {"t": thread_id}
        )
    with head_db.connect() as conn:
        assert _count(conn, "input_channel_event", "id = :i", {"i": event_id}) == 0
    # Deleting the Agent deletes its channels (the App FK is CASCADE too: see the schema-shape test).
    with head_db.begin() as conn:
        conn.execute(text('DELETE FROM "Agent" WHERE agent_id = :a'), {"a": agent_id})
    with head_db.connect() as conn:
        assert _count(conn, "input_channel", "id = :c", {"c": channel_id}) == 0


def test_schema_shape_indexes_and_fk_actions(head_db):
    with head_db.connect() as conn:
        index_names = {
            r[0]
            for r in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
            )
        }
        for expected in (
            "ix_input_channel_agent_id",
            "uq_input_channel_provider_identity",
            "uq_input_channel_link_conversation_id",
            "ix_input_channel_link_agent_id",
            "ix_input_channel_event_thread_status",
            "ix_input_channel_event_open_received",
            "ix_input_channel_event_finished",
            "ix_conversation_input_channel_id",
        ):
            assert expected in index_names, expected
        predicate = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_conversation_input_channel_id'"
            )
        ).scalar_one()
        assert "WHERE (input_channel_id IS NOT NULL)" in predicate
        for name, fragment in (
            ("ix_input_channel_event_open_received", "'queued'"),
            ("ix_input_channel_event_finished", "finished_at IS NOT NULL"),
        ):
            definition = conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"),
                {"n": name},
            ).scalar_one()
            assert " WHERE " in definition and fragment in definition, definition
        assert "ix_input_channel_event_status_received" not in index_names
        assert "ix_input_channel_event_status_finished" not in index_names
        assert (
            "UNIQUE"
            in conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_input_channel_link_conversation_id'"
                )
            ).scalar_one()
        )
        # created_by is SET NULL, every other FK of the new tables / column CASCADE.
        rows = conn.execute(
            text(
                "SELECT conrelid::regclass::text, conname, confdeltype FROM pg_constraint WHERE contype = 'f' AND "
                "(conrelid::regclass::text LIKE 'input_channel%' OR conname LIKE '%input_channel_id_fkey')"
            )
        ).fetchall()
        assert rows
        for table, conname, action in rows:
            expected_action = "n" if conname.endswith("created_by_fkey") else "c"
            assert action == expected_action, (table, conname, action)


def test_event_terminal_requires_finished_at(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id)
        event_id = _new_event(conn, channel_id, thread_id, status="running")
    for terminal in TERMINAL:
        with (
            pytest.raises(
                IntegrityError, match="ck_input_channel_event_terminal_finished"
            ),
            head_db.begin() as conn,
        ):
            conn.execute(
                text("UPDATE input_channel_event SET status = :s WHERE id = :i"),
                {"s": terminal, "i": event_id},
            )
    with (
        head_db.begin() as conn
    ):  # non-terminal without finished_at, terminal with it: fine
        conn.execute(
            text(
                "UPDATE input_channel_event SET status = 'replied', finished_at = now() WHERE id = :i"
            ),
            {"i": event_id},
        )


def test_link_conversation_id_is_unique(head_db):
    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        conv = _new_conversation(conn, agent_id, channel_id=channel_id)
        sql = text(
            "INSERT INTO input_channel_conversation_link "
            "(input_channel_id, agent_id, conversation_key_hash, conversation_id) VALUES (:c, :a, :k, :v)"
        )
        conn.execute(sql, {"c": channel_id, "a": agent_id, "k": "k1", "v": conv})
    with (
        pytest.raises(IntegrityError, match="uq_input_channel_link_conversation_id"),
        head_db.begin() as conn,
    ):
        conn.execute(sql, {"c": channel_id, "a": agent_id, "k": "k2", "v": conv})


@pytest.mark.parametrize("terminal", TERMINAL)
@pytest.mark.parametrize("via", ["orm", "core_update", "core_update_values"])
def test_terminal_transition_with_python_none_stores_sql_null(head_db, terminal, via):
    """JSON(none_as_null=True): Python None must be SQL NULL, or the privacy CHECK rejects the transition."""
    from models.input_channel import InputChannel
    from models.input_channel_runtime import InputChannelEvent
    from sqlalchemy import update
    from sqlalchemy.orm import Session

    with head_db.begin() as conn:
        app_id, agent_id = _new_app_agent(conn)
        channel_id = _new_channel(conn, app_id, agent_id)
        thread_id = _new_thread(conn, channel_id)
        event_id = _new_event(
            conn,
            channel_id,
            thread_id,
            status="replying",
            pending_text="hello",
            pending_reply='["part"]',
            reply_ref='{"id": "x"}',
        )
    with Session(head_db) as session:
        if via == "orm":
            event = session.get(InputChannelEvent, event_id)
            event.status = terminal
            event.pending_text = None
            event.pending_reply = None
            event.reply_ref = None
            event.finished_at = func.now()
        elif via == "core_update":
            session.execute(
                update(InputChannelEvent)
                .where(InputChannelEvent.id == event_id)
                .values(
                    status=terminal,
                    pending_text=None,
                    pending_reply=None,
                    reply_ref=None,
                    finished_at=func.now(),
                )
            )
        else:
            session.execute(
                update(InputChannelEvent.__table__)
                .where(InputChannelEvent.__table__.c.id == event_id)
                .values(
                    {
                        "status": terminal,
                        "pending_text": None,
                        "pending_reply": None,
                        "reply_ref": None,
                        "finished_at": func.now(),
                    }
                )
            )
        session.commit()
    with head_db.connect() as conn:
        assert (
            conn.execute(
                text(
                    "SELECT pending_text IS NULL AND pending_reply IS NULL AND reply_ref IS NULL "
                    "FROM input_channel_event WHERE id = :i"
                ),
                {"i": event_id},
            ).scalar_one()
            is True
        )
    # credentials: Python None is SQL NULL as well.
    with Session(head_db) as session:
        channel = session.get(InputChannel, channel_id)
        channel.credentials = {"k": "v"}
        session.commit()
        channel.credentials = None
        session.commit()
    with head_db.connect() as conn:
        assert (
            conn.execute(
                text("SELECT credentials IS NULL FROM input_channel WHERE id = :c"),
                {"c": channel_id},
            ).scalar_one()
            is True
        )
