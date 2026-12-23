"""Remove MCP links and tool profiles that grant no tools; restrict tools_mode.

A link must grant at least one tool and a profile must list at least one tool.
Upgrade deletes, in this order:

1. memberships pointing at profiles with an empty (or non-list) tool list;
2. those empty profiles;
3. links in ``none`` or any unknown mode, ``custom`` links without tools and
   ``profiles`` links without memberships (their memberships cascade).

Every deleted row granted no tools (the runtime already denied them), so the
effective permissions of every agent are unchanged. It then adds
``ck_agent_mcps_tools_mode`` (``all`` | ``custom`` | ``profiles``).

Downgrade only drops the constraint; deleted rows are not restored.

Revision ID: mcptp003
Revises: mcptp002
"""

import logging

import sqlalchemy as sa

from alembic import op

revision = "mcptp003"
down_revision = "mcptp002"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_EMPTY_PROFILE = """
    CASE WHEN json_typeof(tools) = 'array' THEN json_array_length(tools) = 0 ELSE TRUE END
"""

_STEPS = (
    ("memberships of empty profiles", f"""
        DELETE FROM agent_mcp_tool_profiles AS m
        USING mcp_tool_profiles AS p
        WHERE m.config_id = p.config_id AND m.profile_id = p.profile_id AND ({_EMPTY_PROFILE})
    """),
    ("empty tool profiles", f"DELETE FROM mcp_tool_profiles WHERE {_EMPTY_PROFILE}"),
    ("links that grant no tools", """
        DELETE FROM agent_mcps AS l
        WHERE l.tools_mode NOT IN ('all', 'custom', 'profiles')
           OR (l.tools_mode = 'custom' AND CASE
                   WHEN l.allowed_tools IS NULL OR json_typeof(l.allowed_tools) <> 'array' THEN TRUE
                   ELSE json_array_length(l.allowed_tools) = 0 END)
           OR (l.tools_mode = 'profiles' AND NOT EXISTS (
                   SELECT 1 FROM agent_mcp_tool_profiles AS m
                   WHERE m.agent_id = l.agent_id AND m.config_id = l.config_id))
    """),
)


def upgrade():
    op.execute("LOCK TABLE agent_mcps, agent_mcp_tool_profiles, mcp_tool_profiles IN SHARE ROW EXCLUSIVE MODE")
    bind = op.get_bind()
    for label, statement in _STEPS:
        deleted = bind.execute(sa.text(statement)).rowcount
        logger.info("mcptp003: deleted %s %s", deleted, label)
    op.create_check_constraint(
        "ck_agent_mcps_tools_mode", "agent_mcps", "tools_mode IN ('all','custom','profiles')",
    )


def downgrade():
    op.drop_constraint("ck_agent_mcps_tools_mode", "agent_mcps", type_="check")
