import json
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError

from models.agent import AgentMCP, AgentMCPToolProfile
from models.app_collaborator import CollaborationRole
from models.mcp_config import MCPConfig, MCPToolProfile
from services import mcp_config_service
from tests.factories import AgentFactory, AppFactory, configure_factories
from tests.integration.routers.internal._eos_helpers import member_headers
from tools.agentTools import _links_from_agent


def _save_config(db, app_id, connections, name="catalog config"):
    config = MCPConfig(app_id=app_id, name=name, config=connections)
    db.add(config)
    db.flush()
    return config


def _catalog_url(app_id, config_id):
    return f"/internal/apps/{app_id}/mcp-configs/{config_id}/tools-catalog"


def test_runtime_profile_snapshot_reads_only_current_link_and_app(db, fake_app, fake_agent):
    configure_factories(db)
    other_app = AppFactory()
    other_agent = AgentFactory(app=fake_app)
    connections = {"main": {"transport": "http", "url": "https://saved.test/mcp"}}
    current = _save_config(db, fake_app.app_id, connections)
    independent = _save_config(db, fake_app.app_id, connections, "independent")
    unselected = _save_config(db, fake_app.app_id, connections, "unselected")
    foreign = _save_config(db, other_app.app_id, connections)

    def add_profile(agent, config, name, *tool_names):
        profile = MCPToolProfile(
            config_id=config.config_id, name=name,
            tools=[{"server": "main", "tool": tool_name} for tool_name in tool_names],
        )
        db.add(profile)
        db.flush()
        db.add(AgentMCPToolProfile(
            agent_id=agent.agent_id, config_id=config.config_id, profile_id=profile.profile_id,
        ))
        return profile

    db.add_all(AgentMCP(agent_id=agent.agent_id, config_id=config.config_id, tools_mode="profiles")
               for agent, config in ((fake_agent, current), (other_agent, current),
                                     (fake_agent, independent),
                                     (fake_agent, unselected), (fake_agent, foreign)))
    db.flush()
    edited = add_profile(fake_agent, current, "shared", "read", "edit")
    add_profile(fake_agent, current, "overlap", "read")
    add_profile(other_agent, current, "other agent", "not_selected")
    add_profile(fake_agent, independent, "other connection", "independent")
    add_profile(fake_agent, foreign, "wrong App", "foreign")
    db.flush()

    original = {policy.config_id: policy.allowed for _, policy in _links_from_agent(fake_agent)}
    assert original == {
        current.config_id: {("main", "read"), ("main", "edit")},
        independent.config_id: {("main", "independent")},
    }

    edited.tools = [{"server": "main", "tool": "new"}]
    db.flush()
    fresh = {policy.config_id: policy.allowed for _, policy in _links_from_agent(fake_agent)}
    assert fresh == {**original, current.config_id: {("main", "read"), ("main", "new")}}
    assert original[current.config_id] == {("main", "read"), ("main", "edit")}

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


def _profiles_url(app_id, config_id):
    return f"/internal/apps/{app_id}/mcp-configs/{config_id}/tool-profiles"


def test_profiles_require_current_exact_catalog_and_scoped_permissions(client, db, fake_app, contacted_servers):
    configure_factories(db)
    other_app = AppFactory()
    connections = {"remote": {"transport": "http", "url": "https://saved.test/mcp?token=private-value"}}
    config = _save_config(db, fake_app.app_id, connections)
    foreign = _save_config(db, other_app.app_id, connections)
    administrator = member_headers(db, fake_app, CollaborationRole.ADMINISTRATOR)
    editor = member_headers(db, fake_app, CollaborationRole.EDITOR)
    viewer = member_headers(db, fake_app, CollaborationRole.VIEWER)
    url = _profiles_url(fake_app.app_id, config.config_id)
    foreign_url = _profiles_url(fake_app.app_id, foreign.config_id)
    data = {"name": "Lookup", "tools": [{"server": "remote", "tool": "lookup"}]}
    assert client.get(url, headers=viewer).status_code == 403
    assert client.post(url, json=data, headers=editor).status_code == 403
    assert client.get(foreign_url, headers=editor).status_code == 404
    assert client.post(foreign_url, json=data, headers=administrator).status_code == 404
    assert contacted_servers == []

    assert client.post(url, json={**data, "tools": []}, headers=administrator).status_code == 422
    for invalid in ({"server": "other", "tool": "lookup"}, {"server": "remote", "tool": "Lookup"}):
        response = client.post(url, json={**data, "tools": [invalid]}, headers=administrator)
        assert response.status_code == 400
        assert "private-value" not in response.text
    created = client.post(url, json=data, headers=administrator)
    assert created.status_code == 201, created.text
    assert "private-value" not in created.text
    assert created.json()["usage_count"] == 0
    assert client.post(url, json=data, headers=administrator).status_code == 409
    assert client.get(url, headers=editor).json() == [created.json()]

    connection_url = url.removesuffix("/tool-profiles")
    replacement = {"name": config.name, "config": json.dumps({"remote": {
        "transport": "http", "url": "https://replacement.test/mcp",
    }})}
    blocked = client.post(connection_url, json=replacement, headers=administrator)
    assert blocked.status_code == 409
    assert "private-value" not in blocked.text
    profile_url = f"{url}/{created.json()['profile_id']}"
    assert client.put(profile_url, json={**data, "tools": []}, headers=administrator).status_code == 422
    assert client.delete(profile_url, headers=administrator).status_code == 204
    assert client.post(connection_url, json=replacement, headers=administrator).status_code == 200


def test_agent_profile_assignment_is_atomic_and_blocks_deletion(client, db, fake_app, fake_agent, contacted_servers):
    config = _save_config(db, fake_app.app_id, {"remote": {"transport": "http", "url": "https://saved.test/mcp"}})
    other = _save_config(db, fake_app.app_id, {"remote": {"transport": "http", "url": "https://other.test/mcp"}}, "other")
    administrator = member_headers(db, fake_app, CollaborationRole.ADMINISTRATOR)
    editor = member_headers(db, fake_app, CollaborationRole.EDITOR)
    url = _profiles_url(fake_app.app_id, config.config_id)
    other_url = _profiles_url(fake_app.app_id, other.config_id)
    data = {"name": "Lookup", "tools": [{"server": "remote", "tool": "lookup"}]}
    first = client.post(url, json=data, headers=administrator).json()["profile_id"]
    second = client.post(url, json={**data, "name": "Second"}, headers=administrator).json()["profile_id"]
    wrong = client.post(other_url, json=data, headers=administrator).json()["profile_id"]
    assert client.get(f"{other_url}/{first}", headers=editor).status_code == 404
    profile_url = f"{url}/{first}"
    agent_url = f"/internal/apps/{fake_app.app_id}/agents/{fake_agent.agent_id}"
    agent_data = {"name": fake_agent.name, "service_id": fake_agent.service_id}

    def assign(ids, **changes):
        policy = {"config_id": config.config_id, "mode": "profiles", "profile_ids": ids}
        return client.post(agent_url, json={**agent_data, **changes, "mcp_tool_policies": [policy]}, headers=editor)

    assert assign([first, wrong], name="must not persist", mcp_config_ids=[config.config_id]).status_code == 400
    unchanged = client.get(agent_url, headers=editor).json()
    assert unchanged["name"] == agent_data["name"]
    assert unchanged["mcp_config_ids"] == []
    assigned = assign([first, second], mcp_config_ids=[config.config_id])
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["mcp_tool_policies"][0]["profile_ids"] == [first, second]
    assert client.get(profile_url, headers=editor).json()["usage_count"] == 1
    assert client.delete(profile_url, headers=administrator).status_code == 409
    stmt = delete(MCPToolProfile).where(MCPToolProfile.profile_id == first)
    with pytest.raises(IntegrityError, match="fk_agent_mcp_tool_profiles_profile"), db.begin_nested():
        db.execute(stmt)
    tools = [{"server": "remote", "tool": "lookup"}]
    edited = client.put(profile_url, headers=administrator, json={"name": "Renamed", "tools": tools})
    assert edited.status_code == 200, edited.text
    assert edited.json()["usage_count"] == 1
    assert edited.json()["tools"] == tools
    assert {server for server, _ in contacted_servers} == {"remote"}

    retained = client.post(agent_url, json=agent_data, headers=editor).json()
    assert retained["mcp_tool_policies"][0]["profile_ids"] == [first, second]
    assert assign([]).status_code == 422
    kept = client.get(agent_url, headers=editor).json()
    assert kept["mcp_tool_policies"][0]["profile_ids"] == [first, second]
    unlinked = client.post(agent_url, json={**agent_data, "mcp_config_ids": []}, headers=editor)
    assert unlinked.status_code == 200, unlinked.text
    assert client.delete(profile_url, headers=administrator).status_code == 204

def test_agent_detail_reads_legacy_links_that_grant_no_tools(client, db, fake_app, fake_agent):
    legacy_none = _save_config(db, fake_app.app_id, {"remote": {"transport": "http", "url": "https://a.test/mcp"}}, "a")
    legacy_empty = _save_config(db, fake_app.app_id, {"remote": {"transport": "http", "url": "https://b.test/mcp"}}, "b")
    # Simulate a database written before mcptp003 restricted tools_mode.
    db.execute(text("ALTER TABLE agent_mcps DROP CONSTRAINT ck_agent_mcps_tools_mode"))
    db.add_all([
        AgentMCP(agent_id=fake_agent.agent_id, config_id=legacy_none.config_id, tools_mode="none"),
        AgentMCP(agent_id=fake_agent.agent_id, config_id=legacy_empty.config_id, tools_mode="custom", allowed_tools=[]),
    ])
    db.flush()
    editor = member_headers(db, fake_app, CollaborationRole.EDITOR)

    response = client.get(f"/internal/apps/{fake_app.app_id}/agents/{fake_agent.agent_id}", headers=editor)

    assert response.status_code == 200, response.text
    policies = {policy["config_id"]: policy for policy in response.json()["mcp_tool_policies"]}
    assert (policies[legacy_none.config_id]["mode"], policies[legacy_none.config_id]["tools"]) == ("none", [])
    assert (policies[legacy_empty.config_id]["mode"], policies[legacy_empty.config_id]["tools"]) == ("custom", [])
