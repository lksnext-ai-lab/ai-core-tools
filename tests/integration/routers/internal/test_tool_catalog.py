"""Integration tests for GET .../tool-catalog and GET .../agents/{id}/effective-tools (needs the test DB).

Covers AC-20 (catalog isolation / access) and AC-21 (effective tools scope and statuses).
"""
import pytest

from models.agent import Agent, AgentTool
from models.app import App
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.silo import Silo


def catalog_url(app_id: int) -> str:
    return f"/internal/apps/{app_id}/tool-catalog"


def effective_url(app_id: int, agent_id: int) -> str:
    return f"/internal/apps/{app_id}/agents/{agent_id}/effective-tools"


@pytest.fixture
def other_app(db, fake_user):
    app_obj = App(name="Other Workspace", slug="other-tool-catalog", owner_id=fake_user.user_id,
                  agent_rate_limit=0, max_file_size_mb=10)
    db.add(app_obj)
    db.flush()
    return app_obj


@pytest.fixture
def outsider_headers(db):
    from models.user import User
    from utils.local_auth_tokens import mint_access_token

    user = User(email="outsider-catalog@mattin-test.com", name="Outsider", is_active=True, platform_role="editor")
    db.add(user)
    db.flush()
    token, _ = mint_access_token(user.user_id, user.email, user.name)
    return {"Authorization": f"Bearer {token}"}


def _silo(db, app, name):
    silo = Silo(name=name, app_id=app.app_id)
    db.add(silo)
    db.flush()
    return silo


def _attach(db, agent, config, mw_type=MiddlewareType.TOOL_AUTHORIZATION, name="Policy"):
    mw = Middleware(name=f"{name}-{agent.agent_id}", middleware_type=mw_type, config=config, app_id=agent.app_id)
    db.add(mw)
    db.flush()
    db.add(AgentMiddleware(agent_id=agent.agent_id, middleware_id=mw.middleware_id, order=0))
    db.flush()
    db.expire(agent)
    return mw


def _sub_agent(db, parent, name):
    sub = Agent(name=name, description="d", system_prompt="s", app_id=parent.app_id,
                service_id=parent.service_id, has_memory=False, temperature=0.5, is_tool=True)
    db.add(sub)
    db.flush()
    db.add(AgentTool(agent_id=parent.agent_id, tool_id=sub.agent_id))
    db.flush()
    db.expire(parent)
    return sub


class TestToolCatalog:
    def test_catalog_has_own_silo_not_other_apps_nor_temp_silos(self, client, fake_app, other_app, owner_headers, db):
        mine = _silo(db, fake_app, "Manuals")
        theirs = _silo(db, other_app, "Secrets")
        temp = _silo(db, fake_app, "Hidden Temp")
        db.add(Repository(name="_playground_1_conv_1_0", type=PLAYGROUND_MEDIA_REPO_TYPE, app_id=fake_app.app_id,
                          silo_id=temp.silo_id))
        db.flush()

        r = client.get(catalog_url(fake_app.app_id), headers=owner_headers)

        assert r.status_code == 200
        names = {t["name"] for t in r.json()["tools"]}
        assert f"search_manuals_{mine.silo_id}" in names
        assert f"search_secrets_{theirs.silo_id}" not in names
        assert f"search_hidden_temp_{temp.silo_id}" not in names
        assert {"Bash", "load_skill", "download_url_to_workspace", "server:web_search"} <= names

    def test_a_user_without_access_to_the_app_is_rejected(self, client, fake_app, outsider_headers, db):
        db.flush()
        assert client.get(catalog_url(fake_app.app_id), headers=outsider_headers).status_code in (403, 404)

    def test_requires_authentication(self, client, fake_app, db):
        db.flush()
        assert client.get(catalog_url(fake_app.app_id)).status_code in (401, 403)

    def test_viewer_can_read(self, client, fake_app, app_viewer_headers, db):
        db.flush()
        assert client.get(catalog_url(fake_app.app_id), headers=app_viewer_headers).status_code == 200


class TestEffectiveTools:
    def test_deny_policy_with_hitl_on_a_denied_tool(self, client, fake_app, fake_agent, owner_headers, db):
        _sub_agent(db, fake_agent, "Helper")
        _sub_agent(db, fake_agent, "Dangerous")
        _attach(db, fake_agent, {"default": "deny", "mode": "enforce", "tools": {"Helper": {}}})
        _attach(db, fake_agent, {"interrupt_on": {"Dangerous": {"allowed_decisions": ["approve", "reject"]}}},
                MiddlewareType.HUMAN_IN_THE_LOOP, name="Approvals")

        r = client.get(effective_url(fake_app.app_id, fake_agent.agent_id), headers=owner_headers)

        assert r.status_code == 200
        body = r.json()
        tools = {t["name"]: t for t in body["tools"]}
        assert body["policy_status"] == "valid" and body["policy"]["mode"] == "enforce"
        assert tools["Dangerous"]["status"] == "denied" and tools["Dangerous"]["hitl"] is True
        assert tools["Helper"]["status"] == "allowed" and tools["Helper"]["hitl"] is False

    def test_tool_with_argument_rules_is_restricted(self, client, fake_app, fake_agent, owner_headers, db):
        _attach(db, fake_agent, {"default": "deny", "mode": "enforce", "tools": {
            "download_url_to_workspace": {"args": {"url": {"type": "pattern", "pattern": "^https://"}}}}})
        body = client.get(effective_url(fake_app.app_id, fake_agent.agent_id), headers=owner_headers).json()
        assert {t["name"]: t["status"] for t in body["tools"]}["download_url_to_workspace"] == "restricted"

    def test_renamed_agent_leaves_an_orphan_rule(self, client, fake_app, fake_agent, owner_headers, db):
        sub = _sub_agent(db, fake_agent, "Helper")
        _attach(db, fake_agent, {"default": "deny", "mode": "observe", "tools": {"Helper": {}}})
        sub.name = "Helper Renamed"  # renamed without the policy hot-rename
        db.flush()
        body = client.get(effective_url(fake_app.app_id, fake_agent.agent_id), headers=owner_headers).json()
        assert body["orphan_rules"] == ["Helper"]
        assert "Helper_Renamed" in {t["name"] for t in body["tools"]}

    def test_agent_of_another_app_is_404(self, client, fake_app, other_app, fake_agent, owner_headers, db):
        assert client.get(effective_url(other_app.app_id, fake_agent.agent_id), headers=owner_headers).status_code == 404

    def test_unknown_agent_is_404(self, client, fake_app, owner_headers, db):
        db.flush()
        assert client.get(effective_url(fake_app.app_id, 99999999), headers=owner_headers).status_code == 404

    def test_internal_chat_agent_is_404(self, client, fake_app, fake_agent, owner_headers, db):
        fake_agent.kind = "internal_chat"
        fake_agent.has_memory = True
        db.flush()
        assert client.get(effective_url(fake_app.app_id, fake_agent.agent_id), headers=owner_headers).status_code == 404

    def test_viewer_can_read_and_outsider_cannot(self, client, fake_app, fake_agent, app_viewer_headers,
                                                 outsider_headers, db):
        url = effective_url(fake_app.app_id, fake_agent.agent_id)
        assert client.get(url, headers=app_viewer_headers).status_code == 200
        assert client.get(url, headers=outsider_headers).status_code in (403, 404)
