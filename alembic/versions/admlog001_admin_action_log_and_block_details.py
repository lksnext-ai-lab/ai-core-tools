"""Add the admin action history and who/when/why of an app block.

- ``admin_action_log``: one row per administrative action (block, transfer, access, role, ...).
  Names/emails are copied into the row, so it stays readable after the people or the app are
  deleted; the foreign keys then become NULL (ON DELETE SET NULL).
- ``App.blocked_by_user_id`` / ``blocked_at`` / ``block_reason``: the current block, if any.
  Apps blocked before this migration keep NULL details (no backfill).

Revision ID: admlog001
Revises: merge002_permmatrix_a2a
Create Date: 2026-12-22
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "admlog001"
down_revision = "merge002_permmatrix_a2a"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "App",
        sa.Column(
            "blocked_by_user_id",
            sa.Integer(),
            sa.ForeignKey("User.user_id", ondelete="SET NULL", name="fk_app_blocked_by_user"),
            nullable=True,
        ),
    )
    op.add_column("App", sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("App", sa.Column("block_reason", sa.String(500), nullable=True))

    op.create_table(
        "admin_action_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column(
            "actor_user_id",
            sa.Integer(),
            sa.ForeignKey("User.user_id", ondelete="SET NULL", name="fk_admin_action_log_actor_user"),
            nullable=True,
        ),
        sa.Column("actor_email", sa.String(255), nullable=True),
        sa.Column(
            "target_user_id",
            sa.Integer(),
            sa.ForeignKey("User.user_id", ondelete="SET NULL", name="fk_admin_action_log_target_user"),
            nullable=True,
        ),
        sa.Column("target_email", sa.String(255), nullable=True),
        sa.Column(
            "related_user_id",
            sa.Integer(),
            sa.ForeignKey("User.user_id", ondelete="SET NULL", name="fk_admin_action_log_related_user"),
            nullable=True,
        ),
        sa.Column("related_email", sa.String(255), nullable=True),
        sa.Column(
            "app_id",
            sa.Integer(),
            sa.ForeignKey("App.app_id", ondelete="SET NULL", name="fk_admin_action_log_app"),
            nullable=True,
        ),
        sa.Column("app_name", sa.String(255), nullable=True),
        sa.Column("details", postgresql.JSONB(), nullable=True),
    )
    op.create_index("ix_admin_action_log_actor_created", "admin_action_log", ["actor_user_id", "created_at"])
    op.create_index("ix_admin_action_log_target_created", "admin_action_log", ["target_user_id", "created_at"])
    op.create_index("ix_admin_action_log_related_created", "admin_action_log", ["related_user_id", "created_at"])
    op.create_index("ix_admin_action_log_app_created", "admin_action_log", ["app_id", "created_at"])


def downgrade():
    op.drop_index("ix_admin_action_log_app_created", table_name="admin_action_log")
    op.drop_index("ix_admin_action_log_related_created", table_name="admin_action_log")
    op.drop_index("ix_admin_action_log_target_created", table_name="admin_action_log")
    op.drop_index("ix_admin_action_log_actor_created", table_name="admin_action_log")
    op.drop_table("admin_action_log")
    op.drop_column("App", "block_reason")
    op.drop_column("App", "blocked_at")
    op.drop_constraint("fk_app_blocked_by_user", "App", type_="foreignkey")
    op.drop_column("App", "blocked_by_user_id")
