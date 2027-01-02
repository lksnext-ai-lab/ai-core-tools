"""``agent_silos.can_save_files``: whether an agent may save files to the repository of an attached silo.

Off for every existing row and by default: nobody gets write access by upgrading.

Downgrade: drops the column, after printing the rows that have the setting on. Also works as a script (``--sql``).

Revision ID: agsilo003
Revises: agsilo002
Create Date: 2027-01-01
"""

import sqlalchemy as sa

from alembic import op

revision = "agsilo003"
down_revision = "agsilo002"
branch_labels = None
depends_on = None

# Nothing can turn the setting on between the report and the drop.
_LOCK = "LOCK TABLE agent_silos IN ACCESS EXCLUSIVE MODE"

_ENABLED = "SELECT agent_id, silo_id FROM agent_silos WHERE can_save_files ORDER BY agent_id, position, silo_id"

_ENABLED_MESSAGE = (
    "agsilo003 downgrade: 'save files' is on for agent_id=%s, silo_id=%s; the setting is lost and is off after "
    "upgrading again."
)


def upgrade():
    op.add_column("agent_silos", sa.Column("can_save_files", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.execute(_LOCK)
    _report_enabled()
    op.drop_column("agent_silos", "can_save_files")


def _report_enabled():
    """Print the rows that have the setting on."""
    if op.get_context().as_sql:  # offline mode (--sql) has no rows to read: the script reports them
        message = _ENABLED_MESSAGE.replace("'", "''").replace("%s", "%")
        op.execute(
            f"DO $$\nDECLARE dropped record;\nBEGIN\n    FOR dropped IN {_ENABLED} LOOP\n"
            f"        RAISE NOTICE '{message}', dropped.agent_id, dropped.silo_id;\n    END LOOP;\nEND $$"
        )
        return
    for row in op.get_bind().execute(sa.text(_ENABLED)):
        print(_ENABLED_MESSAGE % tuple(row), flush=True)
