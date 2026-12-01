from copy import deepcopy

import pytest

from services.mcp_config_export_service import MCPConfigExportService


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