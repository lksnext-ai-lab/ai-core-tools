"""Agent <-> Silo many-to-many.

Creates ``agent_silos`` and attaches to each agent, at position 0, the silo it has in ``Agent.silo_id``.
That column stays until ``agsilo002``.

The downgrade drops the table. ``Agent.silo_id`` still holds the first silo of each agent; any other
attached silo is lost.

Revision ID: agsilo001
Revises: apikeyhash002
Create Date: 2026-12-31
"""

import sqlalchemy as sa

from alembic import op

revision = "agsilo001"
down_revision = "apikeyhash002"
branch_labels = None
depends_on = None


def upgrade():
    agent_silos = op.create_table(
        "agent_silos",
        sa.Column("agent_id", sa.Integer(), sa.ForeignKey("Agent.agent_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("silo_id", sa.Integer(), sa.ForeignKey("Silo.silo_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("can_get_files", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_index("ix_agent_silos_silo_id", "agent_silos", ["silo_id"])

    agent = sa.table("Agent", sa.column("agent_id", sa.Integer), sa.column("silo_id", sa.Integer))
    with_silo = sa.select(agent.c.agent_id, agent.c.silo_id, sa.literal(0)).where(agent.c.silo_id.is_not(None))
    op.execute(agent_silos.insert().from_select(["agent_id", "silo_id", "position"], with_silo))

    if op.get_context().as_sql:  # offline mode (--sql) has no data to count
        return
    bind = op.get_bind()
    expected = bind.scalar(sa.select(sa.func.count()).select_from(agent).where(agent.c.silo_id.is_not(None)))
    copied = bind.scalar(sa.select(sa.func.count()).select_from(agent_silos))
    if copied != expected:
        raise RuntimeError(f"agent_silos has {copied} rows, but {expected} agents have a silo. Nothing was changed.")


def downgrade():
    op.drop_index("ix_agent_silos_silo_id", table_name="agent_silos")
    op.drop_table("agent_silos")
