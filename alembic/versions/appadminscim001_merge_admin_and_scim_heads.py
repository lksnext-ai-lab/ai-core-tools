"""Merge administrative app management and SCIM migration heads.

Revision ID: appadminscim001
Revises: appadmin001, 9c7cea039bb7
Create Date: 2026-12-01
"""

revision = "appadminscim001"
down_revision = ("appadmin001", "9c7cea039bb7")
branch_labels = None
depends_on = None


def upgrade():
    # The merged branch migrations already contain all schema operations.
    pass


def downgrade():
    # Alembic merge nodes have no independent schema state to reverse.
    pass
