"""Input channels: tables, Conversation.input_channel_id and INPUT_CHANNEL enum values.

- New tables ``input_channel``, ``input_channel_thread``, ``input_channel_conversation_link``
  and ``input_channel_event`` (dedupe keys, per-conversation threads, state machine; a CHECK
  forbids a terminal event from keeping ``pending_text`` / ``pending_reply`` / ``reply_ref``).
- ``Conversation.input_channel_id`` (FK ``input_channel.id`` ON DELETE CASCADE, partial index
  ``WHERE input_channel_id IS NOT NULL``): database-level safety net; normal deletion goes through
  the channel purge service, which frees checkpoints and files first.
- ``conversationsource`` and ``agent_execution_caller_type`` gain 'INPUT_CHANNEL' (no row written
  by this migration uses the new label; see the a2a001 note on ADD VALUE and same-transaction
  use). ``ApprovalChannel`` is a String column: Python-only change.

Downgrade (DATA LOSS by design): deletes every Conversation with ``source = 'INPUT_CHANNEL'`` or
``input_channel_id IS NOT NULL`` (their link rows and hitl_approval rows go by FK cascade) after
purging their LangGraph checkpoint rows by EXACT thread id (``thread_{agent_id}_{session_id}``;
a thread whose Conversation row is already gone is left, to avoid scanning the checkpoint
tables), drops the four tables (channels, credentials, threads, events are lost) and the column,
relabels ``agent_execution_event.caller_type`` INPUT_CHANNEL -> INTERNAL_PLAYGROUND and recreates
both enum types without the label. DBOS workflow rows are not touched (they hold only ids and
short results). The purge is idempotent.

Upgrade notes: the upgrade takes ACCESS EXCLUSIVE on "Conversation" (new column and FK) and
SHARE ROW EXCLUSIVE on "App", "Agent" and "User" (new FKs) for the whole transaction. Deploy at
low traffic and raise ALEMBIC_LOCK_TIMEOUT (default 5s) if the backend crash-loops waiting for
the lock. Later migrations must NOT use the new 'INPUT_CHANNEL' enum label in the same
``alembic upgrade`` run (PostgreSQL: a value added by ADD VALUE cannot be used in the transaction
that added it; same note as a2a001).

Downgrade runbook (maintenance window; roll back = downgrade first, then deploy the old image;
redeploying the old image WITHOUT downgrading breaks ORM reads of Conversation.source and
agent_execution_event.caller_type, which would hit unknown enum labels):
  1. Stop the backend.
  2. Before downgrading, set the kill switch (INPUT_CHANNELS_ENABLED=false) or disable every
     channel, and wait for the DBOS queues ``input-channel-turns`` and ``input-channel-notices``
     to drain.
  3. Delete the maintenance schedule: ``DBOS.delete_schedule("input-channel-maintenance")``.
  4. Cancel the remaining ``input-channel-event-*`` workflows (workflow ids
     ``input-channel-event-{channel_id}-{event_key_hash}``); this migration does not touch DBOS rows.
  5. Run ``alembic downgrade a2ac001``. The downgrade rewrites "Conversation" and
     agent_execution_event (column type change) under ACCESS EXCLUSIVE locks; the
     agent_execution_event rewrite cost scales with its row count. It does NOT delete files on
     disk that belong to the deleted conversations (under ``data/tmp``).
  Events relabelled INPUT_CHANNEL -> INTERNAL_PLAYGROUND count as playground in metrics afterwards.

Revision ID: inch001
Revises: a2ac001
"""

import sqlalchemy as sa

from alembic import op

revision = "inch001"
down_revision = "a2ac001"
branch_labels = None
depends_on = None

TERMINAL = "('replied','failed','unknown','discarded','cancelled')"


def _assert_no_unexpected_type_users(bind, type_name, expected_table, expected_column):
    rows = bind.execute(
        sa.text(
            """
            SELECT c.relname, a.attname
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE t.typname = :type_name AND a.attnum > 0 AND NOT a.attisdropped
            """
        ),
        {"type_name": type_name},
    ).fetchall()
    unexpected = [
        (r[0], r[1]) for r in rows if (r[0], r[1]) != (expected_table, expected_column)
    ]
    if unexpected:
        raise RuntimeError(
            f"inch001 downgrade: unexpected column(s) still use type {type_name!r}: {unexpected}"
        )


def _recreate_enum_without_label(
    bind, *, type_name, original_labels, table, column, has_default
):
    """Postgres cannot DROP a single enum value; recreate the type without it."""
    old_type_name = f"{type_name}_old"
    bind.execute(sa.text(f"ALTER TYPE {type_name} RENAME TO {old_type_name}"))
    labels_sql = ", ".join(f"'{label}'" for label in original_labels)
    bind.execute(sa.text(f"CREATE TYPE {type_name} AS ENUM ({labels_sql})"))
    _assert_no_unexpected_type_users(bind, old_type_name, table, column)
    if has_default:
        bind.execute(
            sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" DROP DEFAULT')
        )
    bind.execute(
        sa.text(
            f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
            f'TYPE {type_name} USING "{column}"::text::{type_name}'
        )
    )
    if has_default:
        bind.execute(
            sa.text(
                f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
                f"SET DEFAULT '{original_labels[0]}'::{type_name}"
            )
        )
    bind.execute(sa.text(f"DROP TYPE {old_type_name}"))


def _table_exists(bind, name):
    return (
        bind.execute(sa.text("SELECT to_regclass(:n)"), {"n": name}).scalar()
        is not None
    )


def _purge_channel_conversation_checkpoints(bind):
    """Delete LangGraph checkpoint rows of the channel conversations' threads, by exact thread id."""
    thread_ids = [
        r[0]
        for r in bind.execute(
            sa.text(
                "SELECT 'thread_' || agent_id || '_' || session_id FROM \"Conversation\" "
                "WHERE source = 'INPUT_CHANNEL' OR input_channel_id IS NOT NULL"
            )
        )
    ]
    for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        if _table_exists(bind, table):
            for start in range(0, len(thread_ids), 1000):
                bind.execute(
                    sa.text(f"DELETE FROM {table} WHERE thread_id = ANY(:ids)"),
                    {"ids": thread_ids[start : start + 1000]},
                )


def upgrade():
    # --- Enum values (no row of this migration uses them) --------------------
    op.execute("ALTER TYPE conversationsource ADD VALUE IF NOT EXISTS 'INPUT_CHANNEL'")
    op.execute(
        "ALTER TYPE agent_execution_caller_type ADD VALUE IF NOT EXISTS 'INPUT_CHANNEL'"
    )

    # --- input_channel ---------------------------------------------------------
    op.create_table(
        "input_channel",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", sa.String(36), nullable=False),
        sa.Column(
            "app_id",
            sa.Integer(),
            sa.ForeignKey("App.app_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "agent_id",
            sa.Integer(),
            sa.ForeignKey("Agent.agent_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider_key", sa.String(64), nullable=False),
        sa.Column("provider_identity", sa.String(255), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("reply_language", sa.String(8), nullable=False, server_default="en"),
        sa.Column("public_config", sa.JSON(), nullable=False),
        sa.Column("credentials", sa.JSON(), nullable=True),
        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("User.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_reply_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("warning_code", sa.String(64), nullable=True),
        sa.UniqueConstraint("public_id", name="uq_input_channel_public_id"),
        sa.UniqueConstraint("app_id", "name", name="uq_input_channel_app_name"),
        sa.CheckConstraint(
            "reply_language IN ('en','es','eu')", name="ck_input_channel_reply_language"
        ),
    )
    op.create_index("ix_input_channel_agent_id", "input_channel", ["agent_id"])
    op.create_index(
        "uq_input_channel_provider_identity",
        "input_channel",
        ["provider_key", "provider_identity"],
        unique=True,
        postgresql_where=sa.text("provider_identity IS NOT NULL"),
    )

    # --- input_channel_thread --------------------------------------------------
    op.create_table(
        "input_channel_thread",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "input_channel_id",
            sa.Integer(),
            sa.ForeignKey("input_channel.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("conversation_key_hash", sa.String(64), nullable=False),
        sa.Column("last_notice_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "input_channel_id",
            "conversation_key_hash",
            name="uq_input_channel_thread_key",
        ),
    )

    # --- Conversation.input_channel_id ----------------------------------------
    op.add_column(
        "Conversation",
        sa.Column(
            "input_channel_id",
            sa.Integer(),
            sa.ForeignKey("input_channel.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_conversation_input_channel_id",
        "Conversation",
        ["input_channel_id"],
        postgresql_where=sa.text("input_channel_id IS NOT NULL"),
    )

    # --- input_channel_conversation_link ---------------------------------------
    op.create_table(
        "input_channel_conversation_link",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "input_channel_id",
            sa.Integer(),
            sa.ForeignKey("input_channel.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "agent_id",
            sa.Integer(),
            sa.ForeignKey("Agent.agent_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("conversation_key_hash", sa.String(64), nullable=False),
        sa.Column(
            "conversation_id",
            sa.Integer(),
            sa.ForeignKey("Conversation.conversation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "last_used_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "input_channel_id",
            "agent_id",
            "conversation_key_hash",
            name="uq_input_channel_link_key",
        ),
    )
    op.create_index(
        "uq_input_channel_link_conversation_id",
        "input_channel_conversation_link",
        ["conversation_id"],
        unique=True,
    )
    op.create_index(
        "ix_input_channel_link_agent_id",
        "input_channel_conversation_link",
        ["agent_id"],
    )

    # --- input_channel_event ---------------------------------------------------
    op.create_table(
        "input_channel_event",
        sa.Column("id", sa.BigInteger(), autoincrement=True, primary_key=True),
        sa.Column(
            "input_channel_id",
            sa.Integer(),
            sa.ForeignKey("input_channel.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "thread_id",
            sa.Integer(),
            sa.ForeignKey("input_channel_thread.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_key_hash", sa.String(64), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("notice_key", sa.String(32), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("pending_text", sa.Text(), nullable=True),
        sa.Column("pending_reply", sa.JSON(), nullable=True),
        sa.Column("reply_ref", sa.JSON(), nullable=True),
        sa.Column("conversation_kind", sa.String(16), nullable=False),
        sa.Column("correlation_id", sa.String(16), nullable=False),
        sa.Column(
            "attachments_ignored",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "input_truncated",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column(
            "reply_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("agent_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "input_channel_id", "event_key_hash", name="uq_input_channel_event_key"
        ),
        sa.CheckConstraint(
            "action IN ('run_agent','notice')", name="ck_input_channel_event_action"
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','replying','replied','failed','unknown','discarded','cancelled')",
            name="ck_input_channel_event_status",
        ),
        sa.CheckConstraint(
            f"NOT (status IN {TERMINAL}) OR "
            "(pending_text IS NULL AND pending_reply IS NULL AND reply_ref IS NULL)",
            name="ck_input_channel_event_terminal_no_payload",
        ),
        sa.CheckConstraint(
            f"NOT (status IN {TERMINAL}) OR finished_at IS NOT NULL",
            name="ck_input_channel_event_terminal_finished",
        ),
    )
    op.create_index(
        "ix_input_channel_event_thread_status",
        "input_channel_event",
        ["thread_id", "status"],
    )
    op.create_index(
        "ix_input_channel_event_open_received",
        "input_channel_event",
        ["received_at"],
        postgresql_where=sa.text("status IN ('queued','running','replying')"),
    )
    op.create_index(
        "ix_input_channel_event_finished",
        "input_channel_event",
        ["finished_at"],
        postgresql_where=sa.text("finished_at IS NOT NULL"),
    )


def downgrade():
    bind = op.get_bind()

    # Channel conversations: checkpoints first (exact thread ids), then the rows. The link rows and
    # hitl_approval rows of those conversations go by FK cascade.
    _purge_channel_conversation_checkpoints(bind)
    op.execute(
        "DELETE FROM \"Conversation\" WHERE source = 'INPUT_CHANNEL' OR input_channel_id IS NOT NULL"
    )

    op.drop_table("input_channel_event")
    op.drop_table("input_channel_conversation_link")
    op.drop_table("input_channel_thread")
    op.drop_index("ix_conversation_input_channel_id", table_name="Conversation")
    op.drop_column("Conversation", "input_channel_id")
    op.drop_table("input_channel")

    op.execute(
        "UPDATE agent_execution_event SET caller_type = 'INTERNAL_PLAYGROUND' WHERE caller_type = 'INPUT_CHANNEL'"
    )
    _recreate_enum_without_label(
        bind,
        type_name="conversationsource",
        original_labels=[
            "PLAYGROUND",
            "MARKETPLACE",
            "API",
            "SCHEDULED_TASK",
            "A2A",
            "INTERNAL_CHAT",
        ],
        table="Conversation",
        column="source",
        has_default=True,
    )
    _recreate_enum_without_label(
        bind,
        type_name="agent_execution_caller_type",
        original_labels=[
            "INTERNAL_PLAYGROUND",
            "PUBLIC_API",
            "MCP",
            "AGENT_AS_TOOL",
            "SCHEDULED_TASK",
            "A2A",
            "INTERNAL_CHAT",
        ],
        table="agent_execution_event",
        column="caller_type",
        has_default=False,
    )
