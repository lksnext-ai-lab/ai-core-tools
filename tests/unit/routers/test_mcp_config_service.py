import pytest
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from models.mcp_config import MCPConfig
from services import mcp_config_service
from services.mcp_config_service import MCPConfigService
from utils.mcp_ssl_utils import create_insecure_httpx_client


@pytest.mark.asyncio
async def test_connection_with_config_empty():
    result = await MCPConfigService.test_connection_with_config({})
    assert result["status"] == "error"
    assert "at least one mcp server" in result["message"].lower()


@pytest.mark.asyncio
async def test_connection_with_config_not_dict():
    # non-empty lists are invalid — empty list is caught by the "no config" check
    result = await MCPConfigService.test_connection_with_config(["not-a-dict"])  # type: ignore
    assert result["status"] == "error"
    assert "json object" in result["message"].lower()


@pytest.mark.asyncio
async def test_connection_missing_url_or_command():
    config = {"server1": {}}
    result = await MCPConfigService.test_connection_with_config(config)
    assert result["status"] == "error"
    assert "missing required" in result["message"].lower()
    assert "url" in result["message"].lower()


@pytest.mark.asyncio
async def test_client_instantiation_failure(monkeypatch):
    # simulate the underlying client raising during construction
    import services.mcp_config_service as svc

    class FakeClient:
        def __init__(self, connections):
            raise ValueError("boom!! invalid syntax")

    monkeypatch.setattr(svc, "MultiServerMCPClient", FakeClient)
    config = {"server1": {"url": "http://example.com"}}
    result = await MCPConfigService.test_connection_with_config(config)
    assert result["status"] == "error"
    assert "invalid mcp configuration" in result["message"].lower()
    assert "boom!!" in result["message"]


@pytest.mark.asyncio
async def test_tool_registration_error_unwrapped(monkeypatch):
    # simulate a failure while getting tools that mentions register/action
    import services.mcp_config_service as svc

    class FakeClient:
        def __init__(self, connections):
            pass

        async def get_tools(self):
            raise Exception("failed to register action 'do_something' because foo")

    monkeypatch.setattr(svc, "MultiServerMCPClient", FakeClient)
    config = {"server1": {"url": "http://example.com"}}
    result = await MCPConfigService.test_connection_with_config(config)
    assert result["status"] == "error"
    assert "failed to register action" in result["message"].lower()


@pytest.mark.asyncio
async def test_exception_group_unwrapped_to_http_401(monkeypatch):
    """ExceptionGroup wrapping httpx.HTTPStatusError should surface the HTTP status."""
    import httpx
    import services.mcp_config_service as svc

    class FakeClient:
        def __init__(self, connections):
            pass

        async def get_tools(self):
            req = httpx.Request("POST", "http://example.com/mcp")
            resp = httpx.Response(401, request=req)
            inner = httpx.HTTPStatusError("401", request=req, response=resp)
            raise ExceptionGroup("unhandled errors in a TaskGroup", [inner])

    monkeypatch.setattr(svc, "MultiServerMCPClient", FakeClient)
    config = {"server1": {"url": "http://example.com"}}
    result = await MCPConfigService.test_connection_with_config(config)
    assert result["status"] == "error"
    assert "401" in result["message"]
    assert "authentication required" in result["message"].lower()


@pytest.mark.asyncio
async def test_exception_group_unwrapped_connect_error(monkeypatch):
    """ExceptionGroup wrapping httpx.ConnectError should give a friendly message."""
    import httpx
    import services.mcp_config_service as svc

    class FakeClient:
        def __init__(self, connections):
            pass

        async def get_tools(self):
            req = httpx.Request("POST", "http://unreachable.example.com/mcp")
            inner = httpx.ConnectError("Connection refused", request=req)
            raise ExceptionGroup("unhandled errors in a TaskGroup", [inner])

    monkeypatch.setattr(svc, "MultiServerMCPClient", FakeClient)
    config = {"server1": {"url": "http://unreachable.example.com"}}
    result = await MCPConfigService.test_connection_with_config(config)
    assert result["status"] == "error"
    assert "unable to reach mcp server" in result["message"].lower()


@pytest.mark.asyncio
async def test_mcp_error_session_terminated(monkeypatch):
    """McpError 'Session terminated' (caused by HTTP 404) should give a clear hint."""
    import services.mcp_config_service as svc
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData

    class FakeClient:
        def __init__(self, connections):
            pass

        async def get_tools(self):
            raise McpError(ErrorData(code=32600, message="Session terminated"))

    monkeypatch.setattr(svc, "MultiServerMCPClient", FakeClient)
    config = {"server1": {"url": "http://example.com/wrong-path"}}
    result = await MCPConfigService.test_connection_with_config(config)
    assert result["status"] == "error"
    assert "404" in result["message"] or "endpoint url" in result["message"].lower()


def _saved_catalog_config(monkeypatch, connections, *, ssl_verify=True):
    config = MCPConfig(config_id=7, app_id=2, config=connections, ssl_verify=ssl_verify)
    lookup = Mock(return_value=config)
    monkeypatch.setattr(mcp_config_service.MCPConfigRepository, "get_by_id_and_app_id", lookup)
    return config, lookup


@pytest.mark.asyncio
async def test_catalog_partial_results_use_saved_tls_and_only_expose_tool_metadata(monkeypatch, caplog):
    connections = {
        "healthy": {
            "transport": "streamable-http", "url": "https://example.test/mcp?token=query-secret",
            "headers": {"Authorization": "Bearer saved-credential"},
        },
        "broken": {"transport": "sse", "url": "https://broken.test/sse"},
        "empty": {"transport": "http", "url": "https://empty.test/mcp"},
        "local": {"transport": "stdio", "command": "local-command", "args": []},
    }
    config, lookup = _saved_catalog_config(monkeypatch, connections, ssl_verify=False)
    db = Mock()
    contacted = {}

    class FakeClient:
        def __init__(self, connections):
            self.connections = connections

        async def get_tools(self, *, server_name):
            assert list(self.connections) == [server_name]
            contacted[server_name] = self.connections[server_name]
            if server_name == "broken":
                raise RuntimeError("remote-error-secret")
            if server_name == "empty":
                return []
            return [
                SimpleNamespace(name="search", description="Search documents", args_schema={"secret": "args-secret"}),
                SimpleNamespace(name="find", description="saved-credential and query-secret"),
                SimpleNamespace(name="saved-credential", description="Sensitive name"),
            ]

    monkeypatch.setattr(mcp_config_service, "MultiServerMCPClient", FakeClient)
    result = await MCPConfigService.get_tools_catalog(db, 2, 7)

    lookup.assert_called_once_with(db, 7, 2)
    db.commit.assert_not_called()
    assert result.status == "partial"
    assert [(server.server, server.status) for server in result.servers] == [
        ("healthy", "complete"), ("broken", "failed"), ("empty", "empty"), ("local", "unpublished"),
    ]
    assert [tool.model_dump() for tool in result.servers[0].tools] == [
        {"name": "search", "description": "Search documents"}, {"name": "find", "description": ""},
    ]
    assert set(contacted) == {"healthy", "broken", "empty"}
    assert contacted["healthy"]["headers"] == connections["healthy"]["headers"]
    assert contacted["healthy"]["httpx_client_factory"] is create_insecure_httpx_client
    assert "httpx_client_factory" not in config.config["healthy"]
    for secret in ("saved-credential", "query-secret", "args-secret", "remote-error-secret", "local-command"):
        assert secret not in result.model_dump_json()
        assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["empty", "failed"])
async def test_catalog_distinguishes_empty_from_failure(monkeypatch, outcome):
    _saved_catalog_config(monkeypatch, {"remote": {"transport": "http", "url": "https://example.test/mcp"}})

    class FakeClient:
        def __init__(self, connections):
            pass

        async def get_tools(self, *, server_name):
            if outcome == "failed":
                raise RuntimeError("not exposed")
            return []

    monkeypatch.setattr(mcp_config_service, "MultiServerMCPClient", FakeClient)
    result = await MCPConfigService.get_tools_catalog(Mock(), 2, 7)
    assert result.status == result.servers[0].status == outcome
    assert result.servers[0].tools == []


@pytest.mark.asyncio
async def test_catalog_bounds_concurrency_and_times_out_pending_servers(monkeypatch):
    _saved_catalog_config(monkeypatch, {
        f"remote-{index}": {"transport": "http", "url": "https://example.test/mcp"}
        for index in range(8)
    })
    monkeypatch.setattr(mcp_config_service, "_DISCOVERY_TIMEOUT", 0.05)
    running = peak = 0

    class FakeClient:
        def __init__(self, connections):
            pass

        async def get_tools(self, *, server_name):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.Event().wait()
            finally:
                running -= 1

    monkeypatch.setattr(mcp_config_service, "MultiServerMCPClient", FakeClient)
    results = await asyncio.wait_for(asyncio.gather(
        MCPConfigService.get_tools_catalog(Mock(), 2, 7),
        MCPConfigService.get_tools_catalog(Mock(), 2, 7),
    ), timeout=1)
    assert peak == mcp_config_service._CATALOG_CONCURRENCY
    assert running == 0
    assert [result.status for result in results] == ["failed", "failed"]


@pytest.mark.asyncio
async def test_catalog_refuses_to_publish_after_connection_changes(monkeypatch):
    config, _ = _saved_catalog_config(monkeypatch, {
        "local": {"transport": "stdio", "command": "old-command", "args": []},
    })
    current = MCPConfig(config_id=7, app_id=2, ssl_verify=True, config={
        "local": {"transport": "stdio", "command": "new-command", "args": []},
    })
    lock = Mock(return_value=current)
    monkeypatch.setattr(mcp_config_service.MCPConfigRepository, "lock_for_catalog_publish", lock)

    class FakeClient:
        def __init__(self, connections):
            assert connections == config.config

        async def get_tools(self, *, server_name):
            return [SimpleNamespace(name="search", description="Search documents")]

    monkeypatch.setattr(mcp_config_service, "MultiServerMCPClient", FakeClient)
    db = Mock()
    with pytest.raises(mcp_config_service.MCPCatalogConfigChangedError):
        await MCPConfigService.get_tools_catalog(db, 2, 7, publish=True)
    lock.assert_called_once_with(db, 2, 7)
    db.commit.assert_not_called()
    assert current.tools_catalog is None
