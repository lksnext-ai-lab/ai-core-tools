"""Agent <-> A2A connection linking and deletion cascades (step_010: FR-5, FR-12, AC-6, AC-28, AC-45)."""

from __future__ import annotations

import pytest
from models.a2a_connection import (
    A2AConnection,
    A2AConnectionContext,
    AgentA2AConnection,
)
from models.agent import AGENT_KIND_INTERNAL_CHAT, Agent
from models.app import App
from models.conversation import Conversation
from models.ocr_agent import OCRAgent
from repositories.a2a_connection_repository import A2AConnectionRepository as Repo
from services.a2a_client.errors import A2AClientAppError
from services.agent_service import AgentService
from services.app_service import AppService
from sqlalchemy import func, select

from tests.factories import (
    AgentFactory,
    AIServiceFactory,
    AppFactory,
    configure_factories,
)

pytestmark = pytest.mark.integration


def make_connection(db, app, name):
    conn = A2AConnection(
        app_id=app.app_id,
        name=name,
        tool_name=f"a2a_{name}",
        card_url="https://a.example/card.json",
        rpc_url="https://a.example/rpc",
        rpc_binding="JSONRPC",
    )
    Repo.create(db, conn)
    db.flush()
    return conn


def payload(**overrides) -> dict:
    data = {
        "name": "Linked Agent",
        "description": "d",
        "system_prompt": "p",
        "prompt_template": "",
        "type": "agent",
        "is_tool": False,
        "has_memory": False,
        "temperature": 0.7,
        "tool_ids": [],
        "mcp_config_ids": [],
        "skill_ids": [],
    }
    data.update(overrides)
    return data


def links(db, agent_id) -> list[int]:
    db.expire_all()
    return Repo.links_for_agent(db, agent_id)


@pytest.fixture
def world(db, fake_app, fake_user, owner_headers):
    configure_factories(db)
    # The global require_editor_for_writes guard needs platform_role >= editor; these tests target app RBAC.
    fake_user.platform_role = "editor"
    other_app = AppFactory()
    agent = AgentFactory(app=fake_app, name="mine")
    conn_a = make_connection(db, fake_app, "a")
    conn_b = make_connection(db, fake_app, "b")
    foreign = make_connection(db, other_app, "foreign")
    db.flush()
    return {
        "app": fake_app,
        "other_app": other_app,
        "agent": agent,
        "a": conn_a,
        "b": conn_b,
        "foreign": foreign,
        "headers": owner_headers,
    }


def url(w, agent_id=None) -> str:
    return f"/internal/apps/{w['app'].app_id}/agents/{agent_id if agent_id is not None else w['agent'].agent_id}"


# ------------------------------------------------------------ internal router


def test_update_links_unlinks_and_omitted_keeps(client, db, world):
    w = world
    r = client.post(
        url(w),
        json=payload(a2a_connection_ids=[w["a"].id, w["b"].id, w["a"].id]),
        headers=w["headers"],
    )
    assert r.status_code == 200, r.text
    assert r.json()["a2a_connection_ids"] == sorted([w["a"].id, w["b"].id])

    # Omitted field (an old client): links untouched.
    r = client.post(url(w), json=payload(name="renamed"), headers=w["headers"])
    assert r.status_code == 200
    assert links(db, w["agent"].agent_id) == sorted([w["a"].id, w["b"].id])

    # Explicit null is also "unchanged"; a list replaces; [] unlinks.
    client.post(url(w), json=payload(a2a_connection_ids=None), headers=w["headers"])
    assert len(links(db, w["agent"].agent_id)) == 2
    r = client.post(
        url(w), json=payload(a2a_connection_ids=[w["b"].id]), headers=w["headers"]
    )
    assert r.json()["a2a_connection_ids"] == [w["b"].id]
    r = client.post(url(w), json=payload(a2a_connection_ids=[]), headers=w["headers"])
    assert r.json()["a2a_connection_ids"] == []

    # The agent read returns them too.
    client.post(
        url(w), json=payload(a2a_connection_ids=[w["a"].id]), headers=w["headers"]
    )
    assert client.get(url(w), headers=w["headers"]).json()["a2a_connection_ids"] == [
        w["a"].id
    ]


def test_create_agent_with_links(client, db, world):
    w = world
    r = client.post(
        url(w, 0),
        json=payload(name="brand new", a2a_connection_ids=[w["a"].id]),
        headers=w["headers"],
    )
    assert r.status_code == 200, r.text
    assert r.json()["a2a_connection_ids"] == [w["a"].id]


@pytest.mark.parametrize("bad", ["foreign", "unknown"])
def test_unknown_or_foreign_id_rejected_and_nothing_saved(client, db, world, bad):
    w = world
    client.post(
        url(w), json=payload(a2a_connection_ids=[w["a"].id]), headers=w["headers"]
    )
    bad_id = w["foreign"].id if bad == "foreign" else 999_999
    before = db.execute(
        select(func.count()).select_from(Agent).where(Agent.app_id == w["app"].app_id)
    ).scalar()

    r = client.post(
        url(w),
        json=payload(name="must not persist", a2a_connection_ids=[w["a"].id, bad_id]),
        headers=w["headers"],
    )
    assert r.status_code == 400
    assert r.json()["error_code"] == "A2A_CONNECTION_NOT_FOUND"
    db.expire_all()
    assert db.get(Agent, w["agent"].agent_id).name == "Linked Agent"
    assert links(db, w["agent"].agent_id) == [w["a"].id]

    # Create path: no agent row is written either.
    r = client.post(
        url(w, 0),
        json=payload(name="ghost", a2a_connection_ids=[bad_id]),
        headers=w["headers"],
    )
    assert r.status_code == 400
    after = db.execute(
        select(func.count()).select_from(Agent).where(Agent.app_id == w["app"].app_id)
    ).scalar()
    assert after == before


def test_viewer_cannot_link(client, db, world, fake_app):
    from models.app_collaborator import CollaborationRole

    from tests.integration.routers.internal._eos_helpers import member_headers

    w = world
    headers = member_headers(db, fake_app, CollaborationRole.VIEWER)
    r = client.post(
        url(w), json=payload(a2a_connection_ids=[w["a"].id]), headers=headers
    )
    assert r.status_code == 403
    assert links(db, w["agent"].agent_id) == []


def test_editor_can_link(client, db, world, fake_app):
    from models.app_collaborator import CollaborationRole

    from tests.integration.routers.internal._eos_helpers import member_headers

    w = world
    headers = member_headers(db, fake_app, CollaborationRole.EDITOR)
    r = client.post(
        url(w), json=payload(a2a_connection_ids=[w["a"].id]), headers=headers
    )
    assert r.status_code == 200, r.text
    assert links(db, w["agent"].agent_id) == [w["a"].id]


# -------------------------------------------------------------- internal chat


@pytest.fixture
def internal_agent(db, world):
    return AgentFactory(
        app=world["app"],
        ai_service=AIServiceFactory(app=world["app"]),
        name="__internal_chat__",
        kind=AGENT_KIND_INTERNAL_CHAT,
    )


def test_internal_chat_agent_cannot_be_linked_service(db, world, internal_agent):
    w = world
    with pytest.raises(ValueError, match="Agent not found"):
        AgentService().update_agent_a2a_connections(
            db, internal_agent.agent_id, [w["a"].id]
        )
    assert links(db, internal_agent.agent_id) == []


def test_internal_chat_agent_cannot_be_linked_internal_route(
    client, db, world, internal_agent
):
    w = world
    r = client.post(
        url(w, internal_agent.agent_id),
        json=payload(a2a_connection_ids=[w["a"].id]),
        headers=w["headers"],
    )
    assert r.status_code == 404
    assert links(db, internal_agent.agent_id) == []


def test_internal_chat_agent_cannot_be_linked_public_route(
    client, db, world, internal_agent, fake_api_key
):
    w = world
    r = client.put(
        f"/public/v1/app/{w['app'].app_id}/agents/{internal_agent.agent_id}",
        json={"a2a_connection_ids": [w["a"].id]},
        headers={"X-API-KEY": fake_api_key.key},
    )
    assert r.status_code == 404
    assert links(db, internal_agent.agent_id) == []


# -------------------------------------------------------------- public router


def pub(w, agent_id=None) -> str:
    base = f"/public/v1/app/{w['app'].app_id}/agents"
    return base if agent_id is None else f"{base}/{agent_id}"


def test_public_update_links_and_omitted_keeps(client, db, world, fake_api_key):
    w = world
    h = {"X-API-KEY": fake_api_key.key}
    r = client.put(
        pub(w, w["agent"].agent_id),
        json={"name": "mine", "a2a_connection_ids": [w["a"].id]},
        headers=h,
    )
    assert r.status_code == 200, r.text
    assert links(db, w["agent"].agent_id) == [w["a"].id]

    r = client.put(
        pub(w, w["agent"].agent_id),
        json={"name": "mine", "description": "x"},
        headers=h,
    )
    assert r.status_code == 200
    assert links(db, w["agent"].agent_id) == [w["a"].id]

    r = client.put(
        pub(w, w["agent"].agent_id),
        json={"a2a_connection_ids": [w["foreign"].id]},
        headers=h,
    )
    assert r.status_code == 400
    assert r.json()["error_code"] == "A2A_CONNECTION_NOT_FOUND"
    assert links(db, w["agent"].agent_id) == [w["a"].id]


def test_public_create_links_and_rejects_foreign(client, db, world, fake_api_key):
    w = world
    h = {"X-API-KEY": fake_api_key.key}
    body = {"name": "pub new", "a2a_connection_ids": [w["foreign"].id]}
    r = client.post(pub(w) + "/", json=body, headers=h)
    assert r.status_code == 400
    assert (
        db.execute(
            select(func.count()).select_from(Agent).where(Agent.name == "pub new")
        ).scalar()
        == 0
    )

    body["a2a_connection_ids"] = [w["a"].id]
    r = client.post(pub(w) + "/", json=body, headers=h)
    assert r.status_code == 201, r.text
    new_id = r.json()["agent"]["agent_id"]
    assert links(db, new_id) == [w["a"].id]


# ------------------------------------------------------------------ deletion


def _conversation(db, agent, sid):
    conv = Conversation(agent_id=agent.agent_id, session_id=sid)
    db.add(conv)
    db.flush()
    return conv


def _count(db, model, **flt):
    stmt = select(func.count()).select_from(model)
    for k, v in flt.items():
        stmt = stmt.where(getattr(model, k) == v)
    return db.execute(stmt).scalar()


def _context(db, conv, conn):
    db.add(
        A2AConnectionContext(
            conversation_id=conv.conversation_id,
            connection_id=conn.id,
            remote_context_id="ctx",
        )
    )
    db.flush()


def test_deleting_connection_unlinks_and_drops_context_agent_intact(db, world):
    w = world
    agent = w["agent"]
    conv = _conversation(db, agent, "sess-del-conn")
    AgentService().update_agent_a2a_connections(
        db, agent.agent_id, [w["a"].id, w["b"].id]
    )
    _context(db, conv, w["a"])
    conv_id, agent_id, a_id = conv.conversation_id, agent.agent_id, w["a"].id

    from services.a2a_client.connection_service import A2AConnectionService
    from utils.a2a_client_config import get_a2a_client_config

    A2AConnectionService.without_network(db, get_a2a_client_config()).delete(
        w["app"].app_id, a_id
    )
    db.expire_all()

    assert links(db, agent_id) == [w["b"].id]
    assert _count(db, A2AConnectionContext, connection_id=a_id) == 0
    assert db.get(Agent, agent_id) is not None
    assert db.get(Conversation, conv_id) is not None


def test_deleting_agent_removes_links_but_not_connections(db, world):
    w = world
    agent = w["agent"]
    conv = _conversation(db, agent, "sess-del-agent")
    AgentService().update_agent_a2a_connections(db, agent.agent_id, [w["a"].id])
    _context(db, conv, w["a"])
    agent_id = agent.agent_id

    assert AgentService().delete_agent(db, agent_id)
    db.expire_all()

    assert _count(db, AgentA2AConnection, agent_id=agent_id) == 0
    assert _count(db, A2AConnectionContext, connection_id=w["a"].id) == 0
    assert db.get(A2AConnection, w["a"].id) is not None


def test_delete_app_leaves_no_orphans(db, world):
    w = world
    app_id = w["app"].app_id
    agent = w["agent"]
    conv = _conversation(db, agent, "sess-del-app")
    AgentService().update_agent_a2a_connections(
        db, agent.agent_id, [w["a"].id, w["b"].id]
    )
    _context(db, conv, w["a"])
    conn_ids = [w["a"].id, w["b"].id]
    agent_id = agent.agent_id
    foreign_id = w["foreign"].id

    assert AppService(db).delete_app(app_id) is True
    db.expire_all()

    assert db.get(App, app_id) is None
    assert _count(db, A2AConnection, app_id=app_id) == 0
    assert (
        db.execute(
            select(func.count())
            .select_from(A2AConnection)
            .where(A2AConnection.id.in_(conn_ids))
        ).scalar()
        == 0
    )
    assert _count(db, AgentA2AConnection, agent_id=agent_id) == 0
    assert (
        db.execute(
            select(func.count())
            .select_from(A2AConnectionContext)
            .where(A2AConnectionContext.connection_id.in_(conn_ids))
        ).scalar()
        == 0
    )
    # Another App's connection is untouched.
    assert db.get(A2AConnection, foreign_id) is not None


def test_link_validation_is_delegated_to_connection_service(db, world):
    w = world
    assert AgentService.validate_a2a_connection_ids(
        db, w["app"].app_id, [w["a"].id, w["a"].id]
    ) == [w["a"].id]
    with pytest.raises(A2AClientAppError) as exc:
        AgentService.validate_a2a_connection_ids(db, w["app"].app_id, [w["foreign"].id])
    assert exc.value.status_code == 400


# ------------------------------------------------------- review round 1 additions


@pytest.mark.parametrize("bad", ["foreign", "unknown"])
def test_public_ocr_create_and_update_reject_bad_ids(
    client, db, world, fake_api_key, bad
):
    w = world
    h = {"X-API-KEY": fake_api_key.key}
    bad_id = w["foreign"].id if bad == "foreign" else 999_999
    ocr_ai = AIServiceFactory(app=w["app"])
    db.flush()

    before = _count(db, Agent, app_id=w["app"].app_id)
    r = client.post(
        pub(w) + "/ocr",
        json={
            "name": "ocr new",
            "service_id": ocr_ai.service_id,
            "vision_service_id": ocr_ai.service_id,
            "a2a_connection_ids": [bad_id],
        },
        headers=h,
    )
    assert r.status_code == 400, r.text
    assert r.json()["error_code"] == "A2A_CONNECTION_NOT_FOUND"
    assert _count(db, Agent, app_id=w["app"].app_id) == before

    ocr = OCRAgent(
        name="ocr",
        description="",
        app_id=w["app"].app_id,
        service_id=ocr_ai.service_id,
        vision_service_id=ocr_ai.service_id,
        system_prompt="",
        has_memory=False,
        temperature=0.7,
    )
    db.add(ocr)
    db.flush()
    r = client.put(
        pub(w) + f"/ocr/{ocr.agent_id}",
        json={"name": "renamed", "a2a_connection_ids": [bad_id]},
        headers=h,
    )
    assert r.status_code == 400, r.text
    assert r.json()["error_code"] == "A2A_CONNECTION_NOT_FOUND"
    db.expire_all()
    assert db.get(Agent, ocr.agent_id).name == "ocr"


def test_other_app_api_key_cannot_touch_this_apps_agents(
    client, db, world, fake_api_key
):
    w = world
    r = client.put(
        pub({"app": w["other_app"]}, w["agent"].agent_id),
        json={"name": "x", "a2a_connection_ids": [w["foreign"].id]},
        headers={"X-API-KEY": fake_api_key.key},
    )
    assert r.status_code == 401
    assert links(db, w["agent"].agent_id) == []


def test_link_conflict_maps_to_409_on_both_route_families(
    client, db, world, fake_api_key, monkeypatch
):
    w = world

    class _Unique(Exception):
        sqlstate = "23505"
        pgcode = "23505"

    def boom(*_a, **_k):
        from sqlalchemy.exc import DBAPIError

        raise DBAPIError("stmt", {}, _Unique())

    monkeypatch.setattr(Repo, "replace_links_for_agent", staticmethod(boom))
    monkeypatch.setattr(
        "services.a2a_client.connection_service.is_unique_violation", lambda _e: True
    )

    r = client.post(
        url(w),
        json=payload(name="saved-before-conflict", a2a_connection_ids=[w["a"].id]),
        headers=w["headers"],
    )
    assert r.status_code == 409, r.text
    assert r.json()["error_code"] == "A2A_LINK_CONFLICT"
    # Documented non-atomic behaviour: the agent save is already committed when the link step fails.
    db.expire_all()
    assert db.get(Agent, w["agent"].agent_id).name == "saved-before-conflict"

    r = client.put(
        pub(w, w["agent"].agent_id),
        json={"name": "public-saved", "a2a_connection_ids": [w["a"].id]},
        headers={"X-API-KEY": fake_api_key.key},
    )
    assert r.status_code == 409, r.text
    assert r.json()["error_code"] == "A2A_LINK_CONFLICT"
    db.expire_all()
    assert db.get(Agent, w["agent"].agent_id).name == "public-saved"


def test_agent_delete_with_loaded_links_emits_no_sa_warning(db, world):
    import warnings

    from sqlalchemy.exc import SAWarning

    w = world
    agent = w["agent"]
    AgentService().update_agent_a2a_connections(db, agent.agent_id, [w["a"].id])
    db.expire_all()
    loaded = db.get(Agent, agent.agent_id)
    assert len(loaded.a2a_associations) == 1  # links loaded into the session
    with warnings.catch_warnings():
        warnings.simplefilter("error", SAWarning)
        assert AgentService().delete_agent(db, agent.agent_id)
    assert _count(db, AgentA2AConnection, agent_id=agent.agent_id) == 0


def test_execution_loader_eager_loads_a2a_associations_including_tool_subagents(
    db, world
):
    from models.agent import AgentTool
    from repositories.agent_execution_repository import AgentExecutionRepository
    from sqlalchemy import inspect as sa_inspect

    w = world
    sub = AgentFactory(app=w["app"], name="sub", is_tool=True)
    db.flush()
    db.add(AgentTool(agent_id=w["agent"].agent_id, tool_id=sub.agent_id))
    db.flush()
    svc = AgentService()
    svc.update_agent_a2a_connections(db, w["agent"].agent_id, [w["a"].id])
    svc.update_agent_a2a_connections(db, sub.agent_id, [w["b"].id])
    db.expire_all()

    agent = AgentExecutionRepository.get_agent_with_relationships(
        db, w["agent"].agent_id
    )
    assert "a2a_associations" not in sa_inspect(agent).unloaded
    assert "connection" not in sa_inspect(agent.a2a_associations[0]).unloaded
    tool = agent.tool_associations[0].tool
    assert "a2a_associations" not in sa_inspect(tool).unloaded
    assert "connection" not in sa_inspect(tool.a2a_associations[0]).unloaded
