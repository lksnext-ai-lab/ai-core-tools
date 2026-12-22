"""Add MCP tool profiles and their per-link memberships.

Existing link policies are unchanged. Downgrade requires no saved profiles and
no links in profiles mode, including links that have no memberships.

Revision ID: mcptp002
Revises: mcptp001
"""

import sqlalchemy as sa

from alembic import op

revision = "mcptp002"
down_revision = "mcptp001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_tool_profiles",
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("tools", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("profile_id"),
        sa.ForeignKeyConstraint(
            ["config_id"], ["MCPConfig.config_id"],
            name="fk_mcp_tool_profiles_config", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("config_id", "name", name="uq_mcp_tool_profiles_config_name"),
        sa.UniqueConstraint("config_id", "profile_id", name="uq_mcp_tool_profiles_config_profile"),
    )
    op.create_table(
        "agent_mcp_tool_profiles",
        sa.Column("agent_id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("agent_id", "config_id", "profile_id"),
        sa.ForeignKeyConstraint(
            ["agent_id", "config_id"], ["agent_mcps.agent_id", "agent_mcps.config_id"],
            name="fk_agent_mcp_tool_profiles_link", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["config_id", "profile_id"], ["mcp_tool_profiles.config_id", "mcp_tool_profiles.profile_id"],
            name="fk_agent_mcp_tool_profiles_profile", ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_agent_mcp_tool_profiles_config_profile", "agent_mcp_tool_profiles", ["config_id", "profile_id"],
    )


def downgrade():
    op.execute("LOCK TABLE agent_mcps IN SHARE ROW EXCLUSIVE MODE")
    op.execute("LOCK TABLE agent_mcp_tool_profiles, mcp_tool_profiles IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $guard$
        BEGIN
            IF EXISTS (SELECT 1 FROM agent_mcps WHERE tools_mode = 'profiles') THEN
                RAISE EXCEPTION 'mcptp002 downgrade refused: links still use profiles mode';
            END IF;
            IF EXISTS (SELECT 1 FROM mcp_tool_profiles) THEN
                RAISE EXCEPTION 'mcptp002 downgrade refused: saved MCP tool profiles still exist';
            END IF;
        END;
        $guard$;
    """)
    op.drop_table("agent_mcp_tool_profiles")
    op.drop_table("mcp_tool_profiles")