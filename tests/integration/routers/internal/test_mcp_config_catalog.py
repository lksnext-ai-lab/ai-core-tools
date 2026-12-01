from types import SimpleNamespace

import pytest

from models.agent import AgentMCP
from models.app_collaborator import CollaborationRole
from models.mcp_config import MCPConfig
from services import mcp_config_service
from tests.factories import AppFactory, configure_factories
from tests.integration.routers.internal._eos_helpers import member_headers


def _save_config(db, app_id, connections, name="catalog config"):
    config = MCPConfig(app_id=app_id, name=name, config=connections)
    db.add(config)
    db.flush()
    return config


def _catalog_url(app_id, config_id):
    return f"/internal/apps/{app_id}/mcp-configs/{config_id}/tools-catalog"


@pytest.fixture
def contacted_servers(monkeypatch):
    contacted = []

    class FakeClient:
        def __init__(self, connections):
            self.connections = connections

        async def get_tools(self, *, server_name):
            contacted.append((server_name, self.connections[server_name]))
            if server_name == "broken":
                raise RuntimeError("private subprocess failure")
            if server_name == "empty":
                return []
            return [SimpleNamespace(name="lookup", description="Find a record")]

    monkeypatch.setattr(mcp_config_service, "MultiServerMCPClient", FakeClient)
    return contacted


def test_catalog_requires_editor_and_is_scoped_to_app(client, db, fake_app, contacted_servers):
    configure_factories(db)
    other_app = AppFactory()
    connections = {"remote": {"transport": "http", "url": "https://saved.test/mcp"}}
    config = _save_config(db, fake_app.app_id, connections)
    other_config = _save_config(db, other_app.app_id, connections)
    viewer = member_headers(db, fake_app, CollaborationRole.VIEWER)
    editor = member_headers(db, fake_app, CollaborationRole.EDITOR)
    administrator = member_headers(db, fake_app, CollaborationRole.ADMINISTRATOR)
    url = _catalog_url(fake_app.app_id, config.config_id)
    foreign_url = _catalog_url(fake_app.app_id, other_config.config_id)

    assert client.get(url, headers=viewer).status_code == 403
    assert client.post(f"{url}/refresh", headers=editor).status_code == 403
    assert client.post(url.removesuffix("/tools-catalog") + "/test", headers=editor).status_code == 403
    assert client.get(foreign_url, headers=editor).status_code == 404
    assert client.post(f"{foreign_url}/refresh", headers=administrator).status_code == 404
    assert client.get(_catalog_url(other_app.app_id, other_config.config_id), headers=editor).status_code == 403
    assert contacted_servers == []

    response = client.get(url, headers=editor, params={"url": "https://not-saved.test/mcp"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["status"] == "complete"
    assert contacted_servers == [("remote", connections["remote"])]


def test_catalog_admin_publishes_stdio_and_editor_reads_without_starting_it(
    client, db, fake_app, fake_agent, contacted_servers,
):
    local = {"transport": "stdio", "command": "saved-command", "args": ["--mode=server"]}
    connections = {"local": local, "empty": local, "broken": local}
    config = _save_config(db, fake_app.app_id, connections)
    other_config = _save_config(db, fake_app.app_id, connections, "other config")
    allowed = [{"server": "local", "tool": "lookup"}]
    policy = AgentMCP(agent_id=fake_agent.agent_id, config_id=config.config_id, tools_mode="custom", allowed_tools=allowed)
    db.add(policy)
    db.flush()
    editor = member_headers(db, fake_app, CollaborationRole.EDITOR)
    administrator = member_headers(db, fake_app, CollaborationRole.ADMINISTRATOR)
    url = _catalog_url(fake_app.app_id, config.config_id)
    unpublished = client.get(url, headers=editor)
    assert unpublished.status_code == 200
    assert unpublished.json()["status"] == "unpublished"
    assert contacted_servers == []

    refresh = client.post(f"{url}/refresh", headers=administrator, json={"command": "not-saved"})
    assert refresh.status_code == 200, refresh.text
    assert refresh.json()["status"] == "partial"
    assert refresh.json()["published_at"]
    assert [(item["server"], item["source"], item["status"]) for item in refresh.json()["servers"]] == [
        ("local", "published", "complete"), ("empty", "published", "empty"), ("broken", "published", "failed"),
    ]
    assert "saved-command" not in refresh.text
    assert "private subprocess failure" not in refresh.text
    assert sorted(contacted_servers) == [("broken", local), ("empty", local), ("local", local)]
    contacted_servers.clear()

    read = client.get(url, headers=editor)
    assert read.json() == refresh.json()
    other_url = _catalog_url(fake_app.app_id, other_config.config_id)
    assert client.get(other_url, headers=editor).json()["status"] == "unpublished"
    config.config = {**connections, "local": {**local, "command": "new-command"}}
    db.flush()
    changed = client.get(url, headers=editor).json()
    assert changed["status"] == "unpublished"
    assert changed["published_at"] is None
    assert contacted_servers == []
    db.refresh(policy)
    assert (policy.tools_mode, policy.allowed_tools) == ("custom", allowed)