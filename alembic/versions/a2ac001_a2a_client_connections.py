"""A2A client connections.

Creates ``a2a_connection`` (remote A2A agents configured per App), ``agent_a2a_connection``
(Agent <-> connection M:N) and ``a2a_connection_context`` (remote context/task ids per
conversation and connection), and adds the 'A2A' value to ``agent_tool_call_type``.

Downgrade drops the three tables (connections and remembered remote contexts are lost);
the enum value stays (PostgreSQL cannot drop an enum value).

Revision ID: a2ac001
Revises: siloidx001
"""

import sqlalchemy as sa

from alembic import op

revision = "a2ac001"
down_revision = "siloidx001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "a2a_connection",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("app_id", sa.Integer(), sa.ForeignKey("App.app_id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("tool_name", sa.String(64), nullable=False),
        sa.Column("card_url", sa.String(2048), nullable=False),
        sa.Column("card_final_url", sa.String(2048), nullable=True),
        sa.Column("auth_config", sa.JSON(), nullable=False, server_default=sa.text('\'{"scheme":"none"}\'')),
        sa.Column("card_snapshot", sa.JSON(), nullable=True),
        sa.Column("card_fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rpc_url", sa.String(2048), nullable=True),
        sa.Column("rpc_binding", sa.String(32), nullable=True),
        sa.Column("rpc_protocol_version", sa.String(16), nullable=True),
        sa.Column("rpc_tenant", sa.String(255), nullable=True),
        sa.Column("selected_skill_ids", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("description_override", sa.Text(), nullable=True),
        sa.Column("send_files_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verification_status", sa.String(16), nullable=True),
        sa.Column("last_verification_error", sa.String(255), nullable=True),
        sa.Column("create_date", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.Column("update_date", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=True),
        sa.UniqueConstraint("app_id", "name", name="uq_a2a_connection_app_name"),
        sa.UniqueConstraint("app_id", "tool_name", name="uq_a2a_connection_app_tool_name"),
        sa.CheckConstraint(
            "last_verification_status IN ('ok','error')", name="ck_a2a_connection_verification_status"
        ),
    )
    op.create_index("ix_a2a_connection_app_id", "a2a_connection", ["app_id"])

    op.create_table(
        "agent_a2a_connection",
        sa.Column("agent_id", sa.Integer(), sa.ForeignKey("Agent.agent_id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "connection_id", sa.Integer(), sa.ForeignKey("a2a_connection.id", ondelete="CASCADE"), primary_key=True
        ),
    )
    op.create_index("ix_agent_a2a_connection_connection_id", "agent_a2a_connection", ["connection_id"])

    op.create_table(
        "a2a_connection_context",
        sa.Column(
            "conversation_id", sa.Integer(), sa.ForeignKey("Conversation.conversation_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "connection_id", sa.Integer(), sa.ForeignKey("a2a_connection.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("remote_context_id", sa.String(255), nullable=False),
        sa.Column("pending_task_id", sa.String(255), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_a2a_connection_context_connection_id", "a2a_connection_context", ["connection_id"])

    # IMPORTANT for any future migration: Postgres only lets a session use a value added by
    # `ALTER TYPE ... ADD VALUE` once the adding transaction has committed. Keep this statement
    # last, and never write rows using the 'A2A' tool type in this same migration/transaction.
    op.execute("ALTER TYPE agent_tool_call_type ADD VALUE IF NOT EXISTS 'A2A'")


def downgrade():
    # PostgreSQL cannot drop an enum value; 'A2A' stays in agent_tool_call_type (harmless).
    op.drop_index("ix_a2a_connection_context_connection_id", table_name="a2a_connection_context")
    op.drop_table("a2a_connection_context")
    op.drop_index("ix_agent_a2a_connection_connection_id", table_name="agent_a2a_connection")
    op.drop_table("agent_a2a_connection")
    op.drop_index("ix_a2a_connection_app_id", table_name="a2a_connection")
    op.drop_table("a2a_connection")
