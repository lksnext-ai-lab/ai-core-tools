"""Merge the System One branch (sysone004) with develop's A2A client connections (a2ac001).

No schema changes: the two branches touch different tables.

Revision ID: sysonemerge001
Revises: sysone004, a2ac001
Create Date: 2026-12-22
"""

revision = "sysonemerge001"
down_revision = ("sysone004", "a2ac001")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
