from copy import deepcopy

import pytest

from schemas.export_schemas import ExportAgentSchema, ExportMCPConfigSchema
from services.mcp_config_export_service import MCPConfigExportService
from services.mcp_policy_portability import MCPPortabilityError, connection_identity, plan_mcp_bindings, profile_fingerprint


@pytest.mark.parametrize("server_keyed", [False, True], ids=["flat", "server-keyed"])
def test_sanitize_connections_removes_secrets_without_mutating_source(server_keyed: bool) -> None:
    connection = {
        "transport": "http",
        "url": "https://warehouse.example/mcp",
        "api_key": "fake-key",
        "token": "fake-token",
        "headers": {"Authorization": "Bearer fake-token", "User-Agent": "test-client"},
        "options": [[{"Client_Secret": "fake-secret", "enabled": True}], 30],
    }
    expected_connection = {
        "transport": "http",
        "url": "https://warehouse.example/mcp",
        "headers": {"User-Agent": "test-client"},
        "options": [[{"enabled": True}], 30],
    }
    source = {"warehouse": connection} if server_keyed else connection
    expected = {"warehouse": expected_connection} if server_keyed else expected_connection
    original = deepcopy(source)

    assert MCPConfigExportService.sanitize_connections(source) == expected
    assert source == original


@pytest.mark.parametrize("version", ["1.0.0", "1.1.0", "1.2.0"])
def test_profile_bundle_validates_version_and_exact_tool_set(version):
    config = ExportMCPConfigSchema(
        name="Inventory",
        config='{"stock":{"url":"https://stock.example/mcp"}}',
        tool_profiles=[{"name": "Reader", "tools": [{"server": "stock", "tool": "Read"}]}],
    )
    identity, _ = connection_identity(config.config, config.ssl_verify)
    agent = ExportAgentSchema(
        name="Reader agent",
        agent_mcp_refs=[{
            "mcp_name": config.name, "connection_fingerprint": identity, "tools_mode": "profiles",
            "profile_refs": [{"name": "Reader", "fingerprint": profile_fingerprint([{"server": "stock", "tool": "Read"}])}],
        }],
    )
    if version != "1.2.0":
        with pytest.raises(MCPPortabilityError, match="definitions require export version"):
            plan_mcp_bindings([agent], [config], version)
        return

    bindings = plan_mcp_bindings([agent], [config], version)
    assert bindings[0][0].mode == "profiles"
    assert bindings[0][0].tools is None
    tool_ref = type(config.tool_profiles[0].tools[0])
    config.tool_profiles[0].tools = [tool_ref(server="stock", tool="Write")]
    with pytest.raises(MCPPortabilityError, match="unavailable or incompatible"):
        plan_mcp_bindings([agent], [config], version)
    config.tool_profiles[0].tools = []
    with pytest.raises(MCPPortabilityError, match="has no tools"):
        plan_mcp_bindings([agent], [config], version)


@pytest.mark.parametrize("connection", [
    '{"url":"https://user:secret@stock.example/mcp"}',
    '{"url":"https://stock.example/mcp?access_token=secret"}',
    '{"headers":{"X-API-Key":"secret"}}',
])
def test_profile_bundle_rejects_credentials_outside_legacy_sanitizer(connection):
    config = ExportMCPConfigSchema(name="Inventory", config='{"stock":' + connection + '}')
    with pytest.raises(MCPPortabilityError, match="Remove embedded MCP") as error:
        plan_mcp_bindings([], [config], "1.2.0")
    assert "secret" not in str(error.value)