"""Drop Agent.silo_id: ``agent_silos`` is the only record of an agent's silos.

Stop every backend process before upgrading: code that still maps ``Agent.silo_id`` fails once the column
is gone. The upgrade locks ``Agent``, ``agent_silos`` and ``Silo`` until it commits, so nothing changes
between the check and the drop.

Upgrade, in this order:

1. Stops, changing nothing, if an agent has attached silos but its ``silo_id`` is not one of them, and
   lists those agents: attaching it could bring back a silo the user removed.
2. Attaches ``silo_id`` to the agents that have it and no attached silo at all.
3. Drops the column, and its foreign key with it.

A null ``silo_id`` with attached silos is not a conflict: deleting the first silo also set it to null.

Downgrade: adds the column and the foreign key back and stores in it the attached silo with the lowest
position. It prints every row of ``agent_silos`` that the column cannot hold as it is: the silos after the first,
and a first silo with "get files" off. The rows are only lost when ``agsilo001`` is downgraded too.

Both directions also work as a script (``--sql``).

Revision ID: agsilo002
Revises: agsilo001
Create Date: 2027-01-01
"""

import sqlalchemy as sa

from alembic import op

revision = "agsilo002"
down_revision = "agsilo001"
branch_labels = None
depends_on = None

# The name Postgres gave it in 7fa5273b160e, which created it unnamed. The column has no index.
_FOREIGN_KEY = "Agent_silo_id_fkey"

_LOCK = 'LOCK TABLE "Agent", agent_silos, "Silo" IN ACCESS EXCLUSIVE MODE'

# A block of SQL, so that the check also runs from a --sql script.
_STOP_ON_CONFLICTS = """
DO $$
DECLARE conflicts text;
BEGIN
    SELECT string_agg(
               format('agent %s (app %s): silo_id %s, attached silos %s', a.agent_id, a.app_id, a.silo_id, s.ids),
               '; ' ORDER BY a.agent_id)
      INTO conflicts
      FROM "Agent" a
      JOIN (SELECT agent_id, string_agg(silo_id::text, ', ' ORDER BY position, silo_id) AS ids,
                   array_agg(silo_id) AS silo_ids
              FROM agent_silos GROUP BY agent_id) s ON s.agent_id = a.agent_id
     WHERE a.silo_id IS NOT NULL AND NOT (a.silo_id = ANY (s.silo_ids));

    IF conflicts IS NOT NULL THEN
        RAISE EXCEPTION
            'agsilo002 stopped and changed nothing. The silo_id of these agents is not one of their attached silos: %',
            conflicts
            USING HINT = 'For each agent listed, run one of these and upgrade again. '
                'To keep only the attached silos: UPDATE "Agent" SET silo_id = NULL WHERE agent_id = <agent_id>; '
                'To attach silo_id as well (the agent can then also get its files): INSERT INTO agent_silos (agent_id, silo_id, position) '
                'SELECT <agent_id>, <silo_id>, max(position) + 1 FROM agent_silos WHERE agent_id = <agent_id>;';
    END IF;
END $$
"""

# The rows that Agent.silo_id cannot hold as they are.
_NOT_KEPT = """
SELECT agent_id, silo_id, position, CAST(can_get_files AS text) AS can_get_files
  FROM (SELECT agent_id, silo_id, position, can_get_files,
               row_number() OVER (PARTITION BY agent_id ORDER BY position, silo_id) AS place
          FROM agent_silos) ordered
 WHERE place > 1 OR NOT can_get_files
 ORDER BY agent_id, position, silo_id
"""

_NOT_KEPT_MESSAGE = (
    "agsilo002 downgrade: Agent.silo_id cannot hold all of (agent_id=%s, silo_id=%s, position=%s, can_get_files=%s); "
    "downgrading agsilo001 loses it."
)


def upgrade():
    op.execute(_LOCK)
    op.execute(_STOP_ON_CONFLICTS)

    agent = sa.table("Agent", sa.column("agent_id", sa.Integer), sa.column("silo_id", sa.Integer))
    agent_silos = sa.table(
        "agent_silos",
        sa.column("agent_id", sa.Integer),
        sa.column("silo_id", sa.Integer),
        sa.column("position", sa.Integer),
    )
    attached = sa.select(agent_silos.c.agent_id).where(agent_silos.c.agent_id == agent.c.agent_id)
    missing = sa.select(agent.c.agent_id, agent.c.silo_id, sa.literal(0)).where(
        agent.c.silo_id.is_not(None), ~attached.exists()
    )
    op.execute(agent_silos.insert().from_select(["agent_id", "silo_id", "position"], missing))

    op.drop_column("Agent", "silo_id")


def downgrade():
    op.execute(_LOCK)
    _report_not_kept()

    op.add_column("Agent", sa.Column("silo_id", sa.Integer(), nullable=True))
    op.execute(
        'UPDATE "Agent" a SET silo_id = (SELECT s.silo_id FROM agent_silos s WHERE s.agent_id = a.agent_id '
        "ORDER BY s.position, s.silo_id LIMIT 1)"
    )
    op.create_foreign_key(_FOREIGN_KEY, "Agent", "Silo", ["silo_id"], ["silo_id"])


def _report_not_kept():
    """Print the rows that ``Agent.silo_id`` cannot hold as they are."""
    if op.get_context().as_sql:  # offline mode (--sql) has no rows to read: the script reports them
        message = _NOT_KEPT_MESSAGE.replace("%s", "%")
        op.execute(
            f"DO $$\nDECLARE dropped record;\nBEGIN\n    FOR dropped IN {_NOT_KEPT} LOOP\n"
            f"        RAISE NOTICE '{message}', dropped.agent_id, dropped.silo_id, "
            f"dropped.position, dropped.can_get_files;\n    END LOOP;\nEND $$"
        )
        return
    for row in op.get_bind().execute(sa.text(_NOT_KEPT)):
        print(_NOT_KEPT_MESSAGE % tuple(row), flush=True)
