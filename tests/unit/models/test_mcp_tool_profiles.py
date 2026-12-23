from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import configure_mappers
from sqlalchemy.schema import CreateTable

from models import AgentMCPToolProfile, MCPConfig, MCPToolProfile
from models.agent import AgentMCP, MCP_TOOLS_MODE_PROFILES, MCP_TOOLS_MODES
from schemas.agent_schemas import AgentMcpProfileCapablePolicy, CreateUpdateAgentSchema
from schemas.mcp_config_schemas import CreateUpdateMCPToolProfileSchema, MCPToolProfileDetailSchema
from tools.mcp_tool_policy import policy_from_association


def test_profile_metadata_enforces_connection_membership_and_restricted_deletion():
    configure_mappers()
    profile_table = MCPToolProfile.__table__
    link_table = AgentMCPToolProfile.__table__
    assert profile_table.metadata.tables['mcp_tool_profiles'] is profile_table
    assert link_table.metadata.tables['agent_mcp_tool_profiles'] is link_table

    profile_ddl = str(CreateTable(profile_table).compile(dialect=postgresql.dialect()))
    link_ddl = str(CreateTable(link_table).compile(dialect=postgresql.dialect()))
    assert 'UNIQUE (config_id, name)' in profile_ddl
    assert 'UNIQUE (config_id, profile_id)' in profile_ddl
    assert 'REFERENCES "MCPConfig" (config_id) ON DELETE CASCADE' in profile_ddl
    assert 'PRIMARY KEY (agent_id, config_id, profile_id)' in link_ddl
    assert 'FOREIGN KEY(agent_id, config_id) REFERENCES agent_mcps (agent_id, config_id) ON DELETE CASCADE' in link_ddl
    assert 'FOREIGN KEY(config_id, profile_id) REFERENCES mcp_tool_profiles (config_id, profile_id) ON DELETE RESTRICT' in link_ddl

    assert not list(inspect(MCPToolProfile).relationships)
    assert set(inspect(AgentMCP).relationships.keys()) == {'agent', 'mcp'}
    assert set(inspect(MCPConfig).relationships.keys()) == {'app', 'agent_associations'}


def test_profile_definition_preserves_exact_tool_identity():
    refs = [{'server': 'secondary', 'tool': 'lookup'}, {'server': 'primary', 'tool': 'lookup'}]
    definition = CreateUpdateMCPToolProfileSchema.model_validate({'name': ' Search ', 'tools': refs + refs})
    assert definition.model_dump() == {'name': 'Search', 'tools': refs[::-1]}
    profile = MCPToolProfile(profile_id=3, config_id=1, **definition.model_dump())
    assert MCPToolProfileDetailSchema.model_validate(profile).model_dump() == {
        'profile_id': 3, 'config_id': 1, 'usage_count': 0, **definition.model_dump(),
    }
    with pytest.raises(ValidationError):
        CreateUpdateMCPToolProfileSchema(name='Empty', tools=[])
    # A legacy empty profile can still be read back so it can be fixed or deleted.
    legacy = MCPToolProfile(profile_id=4, config_id=1, name='Legacy', tools=[])
    assert MCPToolProfileDetailSchema.model_validate(legacy).tools == []

    with pytest.raises(ValidationError):
        CreateUpdateMCPToolProfileSchema.model_validate({'name': 'Missing selection'})


def test_profile_policy_requires_one_or_more_unique_ids():
    policy = TypeAdapter(AgentMcpProfileCapablePolicy)
    payload = {'config_id': 1, 'mode': 'profiles'}
    for empty in (payload, {**payload, 'profile_ids': []}):
        with pytest.raises(ValidationError):
            policy.validate_python(empty)
    assert policy.validate_python({**payload, 'profile_ids': [3, 5]}).profile_ids == [3, 5]
    with pytest.raises(ValidationError):
        policy.validate_python({**payload, 'profile_ids': [3, 3]})


@pytest.mark.parametrize('mode', ['profiles', 'custom', 'none', 'all'])
def test_policy_rejects_mixed_profile_and_tool_selections(mode):
    payload = {'config_id': 1, 'mode': mode, 'profile_ids': [3], 'tools': [{'server': 'primary', 'tool': 'lookup'}]}
    policy = TypeAdapter(AgentMcpProfileCapablePolicy)
    with pytest.raises(ValidationError):
        policy.validate_python(payload)


def test_profiles_are_a_live_write_mode_and_legacy_payload_is_unchanged():
    payload = {'name': 'Agent', 'mcp_config_ids': [1]}
    assert CreateUpdateAgentSchema.model_validate(payload).mcp_tool_policies is None
    parsed = CreateUpdateAgentSchema.model_validate({**payload, 'mcp_tool_policies': [{'config_id': 1, 'mode': 'all'}]})
    assert parsed.model_dump()['mcp_tool_policies'] == [{'config_id': 1, 'mode': 'all', 'tools': []}]
    tool = {'server': 'primary', 'tool': 'lookup'}
    parsed = CreateUpdateAgentSchema.model_validate(
        {**payload, 'mcp_tool_policies': [{'config_id': 1, 'mode': 'custom', 'tools': [tool]}]})
    assert parsed.model_dump()['mcp_tool_policies'] == [{'config_id': 1, 'mode': 'custom', 'tools': [tool]}]
    assert MCP_TOOLS_MODE_PROFILES not in MCP_TOOLS_MODES
    assert 'none' not in MCP_TOOLS_MODES
    parsed = CreateUpdateAgentSchema.model_validate({
        **payload, 'mcp_tool_policies': [{'config_id': 1, 'mode': 'profiles', 'profile_ids': [3]}],
    })
    assert parsed.mcp_tool_policies[0].profile_ids == [3]


@pytest.mark.parametrize('policy', [
    {'config_id': 1, 'mode': 'none'},
    {'config_id': 1, 'mode': 'custom'},
    {'config_id': 1, 'mode': 'custom', 'tools': []},
    {'config_id': 1, 'mode': 'profiles', 'profile_ids': []},
])
def test_policies_that_grant_no_tools_are_rejected(policy):
    with pytest.raises(ValidationError):
        CreateUpdateAgentSchema.model_validate({'name': 'Agent', 'mcp_config_ids': [1], 'mcp_tool_policies': [policy]})


def test_unresolved_profiles_deny_without_reading_associations():
    pending = SimpleNamespace(config_id=1, tools_mode=MCP_TOOLS_MODE_PROFILES)
    policy = policy_from_association(pending)
    assert policy.mode == 'none'
    assert not policy.permits('primary', 'lookup')
    assert policy_from_association(SimpleNamespace(config_id=1, tools_mode='all')).permits('primary', 'lookup')