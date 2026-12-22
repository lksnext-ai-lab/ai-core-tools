"""tool authorization metrics: DENIED tool-call status + policy columns

Adds the ``DENIED`` value to ``agent_tool_call_status`` and two columns to
``agent_tool_call``: ``policy_reason`` (closed vocabulary of denial reasons,
nullable) and ``policy_would_deny`` (observe mode: the call would have been
denied under enforce; NOT NULL, defaults to false so existing rows are valid).

``ALTER TYPE ... ADD VALUE`` cannot be *used* in the same transaction that adds
it (PostgreSQL restriction); this migration only adds the value and never
inserts or compares against it, so it is safe inside the migration transaction.
``IF NOT EXISTS`` makes re-running upgrade after a downgrade idempotent.

The downgrade DELETES the ``DENIED`` rows (converting them to ERROR would skew
the error rate seen by the old code), then drops both columns. PostgreSQL cannot
remove an enum value, so ``DENIED`` stays in the type (harmless).

Revision ID: tauth001
Revises: a2ac001
Create Date: 2026-12-22 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'tauth001'
down_revision = 'a2ac001'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TYPE agent_tool_call_status ADD VALUE IF NOT EXISTS 'DENIED'")
    op.add_column('agent_tool_call', sa.Column('policy_reason', sa.String(32), nullable=True))
    op.add_column(
        'agent_tool_call',
        sa.Column('policy_would_deny', sa.Boolean(), nullable=False, server_default=sa.text('false')),
    )


def downgrade():
    # PostgreSQL cannot drop an enum value; 'DENIED' stays in agent_tool_call_status (harmless).
    # Compare as text so the statement never depends on the enum value being committed.
    op.execute("DELETE FROM agent_tool_call WHERE status::text = 'DENIED'")
    op.drop_column('agent_tool_call', 'policy_would_deny')
    op.drop_column('agent_tool_call', 'policy_reason')
