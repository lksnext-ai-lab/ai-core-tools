"""Per-link MCP tool policy and published tool catalog.

"agent_mcps" gets ``tools_mode`` (``all`` | ``none`` | ``custom``) and ``allowed_tools``
(JSON list of ``{"server": str, "tool": str}``, only read when ``tools_mode = 'custom'``).
Existing links get ``tools_mode = 'all'``, so agents keep every tool they had. No CHECK
constraint: the valid values are enforced by the application.

"MCPConfig" gets ``tools_catalog`` (JSON) and ``tools_catalog_updated_at``, both nullable.

Downgrade drops the four columns. Any link with ``tools_mode <> 'all'`` would silently go back
to exposing ALL the tools of its MCP connection, so the downgrade REFUSES (RuntimeError) while
such links exist. Set MCP_TOOL_POLICY_ALLOW_LOSSY_DOWNGRADE=1 to accept that loss.

Revision ID: mcptp001
Revises: siloidx001
"""

import logging
import os

import sqlalchemy as sa

from alembic import op

revision = "mcptp001"
down_revision = "siloidx001"
branch_labels = None
depends_on = None

_ALLOW_LOSSY_ENV = "MCP_TOOL_POLICY_ALLOW_LOSSY_DOWNGRADE"

logger = logging.getLogger("alembic.runtime.migration")


def upgrade():
    op.add_column(
        "agent_mcps",
        sa.Column("tools_mode", sa.String(length=16), nullable=False, server_default="all"),
    )
    op.add_column("agent_mcps", sa.Column("allowed_tools", sa.JSON(), nullable=True))
    op.add_column("MCPConfig", sa.Column("tools_catalog", sa.JSON(), nullable=True))
    op.add_column("MCPConfig", sa.Column("tools_catalog_updated_at", sa.DateTime(), nullable=True))


def downgrade():
    bind = op.get_bind()
    restricted = bind.execute(
        sa.text("SELECT COUNT(*) FROM agent_mcps WHERE tools_mode <> 'all'")
    ).scalar()
    if restricted:
        if os.environ.get(_ALLOW_LOSSY_ENV) != "1":
            raise RuntimeError(
                f"mcptp001 downgrade refused: {restricted} agent MCP link(s) restrict their tools "
                "(tools_mode is 'none' or 'custom'). Dropping the column would make those agents "
                "expose ALL the tools of their MCP connections again. Set "
                f"{_ALLOW_LOSSY_ENV}=1 to downgrade anyway."
            )
        logger.warning(
            "mcptp001 downgrade: %s agent MCP link(s) lose their tool restrictions and will "
            "expose all tools (%s=1).",
            restricted,
            _ALLOW_LOSSY_ENV,
        )

    op.drop_column("MCPConfig", "tools_catalog_updated_at")
    op.drop_column("MCPConfig", "tools_catalog")
    op.drop_column("agent_mcps", "allowed_tools")
    op.drop_column("agent_mcps", "tools_mode")
