"""Merge the permission-matrix and A2A client migration heads.

Both branches were developed in parallel:
  feat/user-detail-page -> permmatrix001
  develop (A2A client)  -> a2ac001_a2a_client_connections

This is a no-op merge revision that unifies the two heads so there is a single
linear head again. No schema changes.

Revision ID: merge002_permmatrix_a2a
Revises: permmatrix001, a2ac001_a2a_client_connections
Create Date: 2026-06-10
"""

# revision identifiers, used by Alembic.
revision = 'merge002_permmatrix_a2a'
down_revision = ('permmatrix001', 'a2ac001')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
