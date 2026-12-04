"""Add timestamps for platform role changes and app ADMINISTRATOR grants.

Used by the 24-hour downgrade window in docs/guides/permissions-matrix.md.
Existing rows are left NULL on purpose (no backfill): they are outside the window.

Revision ID: permmatrix001
Revises: appadminscim001
Create Date: 2026-12-02
"""

import sqlalchemy as sa

from alembic import op

revision = "permmatrix001"
down_revision = "appadminscim001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "User",
        sa.Column("platform_role_changed_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "AppCollaborator",
        sa.Column("role_granted_at", sa.DateTime(), nullable=True),
    )


def downgrade():
    op.drop_column("AppCollaborator", "role_granted_at")
    op.drop_column("User", "platform_role_changed_at")
