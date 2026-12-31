"""Add administrative app blocking and API-key restoration state.

Revision ID: appadmin001
Revises: 0cfc09dbc8df
Create Date: 2026-11-30
"""
from alembic import op
import sqlalchemy as sa


revision = "appadmin001"
down_revision = "0cfc09dbc8df"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "App",
        sa.Column(
            "is_admin_blocked",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "APIKey",
        sa.Column(
            "disabled_by_app",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade():
    op.drop_column("APIKey", "disabled_by_app")
    op.drop_column("App", "is_admin_blocked")
