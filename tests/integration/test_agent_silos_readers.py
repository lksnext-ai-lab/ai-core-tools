"""Usage lists, warnings, marketplace and agent lists read every attached silo (FR-11, NFR-3, AC-21, AC-24)."""

from contextlib import contextmanager

import pytest
from models.agent import Agent, AgentTool, MarketplaceVisibility
from models.agent_marketplace_profile import AgentMarketplaceProfile
from models.output_parser import OutputParser
from models.repository import Repository
from models.silo import Silo, SiloType
from repositories.agent_execution_repository import AgentExecutionRepository
from services.repository_service import RepositoryService
from services.service_lifecycle_service import ServiceLifecycleService
from sqlalchemy import event

from tests import _repository_storage as storage
from tests.integration.routers.internal._eos_helpers import (
    ai_service,
    embedding_service,
    make_agent,
    make_repository,
    make_silo,
    make_task,
    past,
)

db_repos = storage.db_repos

pytestmark = pytest.mark.integration


def _attach(db, app, *silo_ids, **kw):
    agent = make_agent(db, app, kw.pop("llm", None), **kw)
    agent.set_silo_ids(list(silo_ids))
    db.flush()
    return agent


def _publish(db, agent):
    agent.marketplace_visibility = MarketplaceVisibility.PRIVATE
    db.add(AgentMarketplaceProfile(agent_id=agent.agent_id))
    db.flush()


@contextmanager
def _statements(db):
    """The SELECTs sent inside the block."""
    connection = db.get_bind()
    statements = []

    def on_execute(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(connection, "before_cursor_execute", on_execute)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", on_execute)


@pytest.fixture
def two_silos(db, fake_app, fake_user):
    """An agent whose two silos use different embedding services, both past their end of service."""
    first = embedding_service(db, fake_app, "first-emb", eos=past(3))
    second = embedding_service(db, fake_app, "second-emb", eos=past(2))
    parser = OutputParser(name="metadata", app_id=fake_app.app_id, fields=[{"name": "region", "type": "str"}])
    db.add(parser)
    db.flush()
    a = make_silo(db, fake_app, name="A", embedding_service_id=first.service_id)
    b = make_silo(db, fake_app, name="B", embedding_service_id=second.service_id,
                  metadata_definition_id=parser.parser_id)
    agent = _attach(db, fake_app, a.silo_id, b.silo_id)
    task = make_task(db, fake_app, agent, fake_user.user_id)
    ids = {
        "agent": agent.agent_id, "a": a.silo_id, "b": b.silo_id, "first": first.service_id,
        "second": second.service_id, "task": task.id,
    }
    db.commit()
    return ids


# ==================== USED BY AND WARNINGS ====================


@pytest.mark.parametrize("service", ["first", "second"])
def test_each_embedding_service_lists_the_agent_and_its_task(client, fake_app, owner_headers, two_silos, service):
    response = client.get(
        f"/internal/apps/{fake_app.app_id}/embedding-services/{two_silos[service]}/used-by", headers=owner_headers
    )

    assert response.status_code == 200, response.text
    usage = response.json()
    assert [(a["agent_id"], a["roles"]) for a in usage["agents"]] == [(two_silos["agent"], ["silo_embedding"])]
    assert [t["task_id"] for t in usage["scheduled_tasks"]] == [two_silos["task"]]


def test_the_platform_admin_usage_reads_every_silo(db, fake_app):
    system = embedding_service(db, None, "system-emb")
    first = make_silo(db, fake_app)
    second = make_silo(db, fake_app, embedding_service_id=system.service_id)
    agent = _attach(db, fake_app, first.silo_id, second.silo_id)

    usage = ServiceLifecycleService.get_usage(db, "embedding", system.service_id, None)

    assert [(a.agent_id, a.roles) for a in usage.agents] == [(agent.agent_id, ["silo_embedding"])]


def test_the_agent_warns_about_the_service_of_every_silo(client, fake_app, owner_headers, two_silos):
    base = f"/internal/apps/{fake_app.app_id}/agents"
    listed = client.get(f"{base}/", headers=owner_headers).json()
    detail = client.get(f"{base}/{two_silos['agent']}", headers=owner_headers).json()

    for warnings in (listed[0]["lifecycle_warnings"], detail["lifecycle_warnings"]):
        assert [(w["role"], w["service_id"], w["via"]) for w in warnings] == [
            ("silo_embedding", two_silos["first"], "A"),
            ("silo_embedding", two_silos["second"], "B"),
        ]


def test_one_service_through_two_silos_gives_one_warning(client, db, fake_app, owner_headers):
    emb = embedding_service(db, fake_app, "shared-emb", eos=past(1))
    a = make_silo(db, fake_app, name="A", embedding_service_id=emb.service_id)
    b = make_silo(db, fake_app, name="B", embedding_service_id=emb.service_id)
    agent = _attach(db, fake_app, b.silo_id, a.silo_id)
    base = f"/internal/apps/{fake_app.app_id}"

    warnings = client.get(f"{base}/agents/{agent.agent_id}", headers=owner_headers).json()["lifecycle_warnings"]
    usage = client.get(f"{base}/embedding-services/{emb.service_id}/used-by", headers=owner_headers).json()

    assert [(w["role"], w["via"]) for w in warnings] == [("silo_embedding", "B")]
    assert [a["roles"] for a in usage["agents"]] == [["silo_embedding"]]


# ==================== PLAYGROUND DATA ====================


def test_the_detail_returns_every_silo_and_the_first_as_silo(client, fake_app, owner_headers, two_silos):
    detail = client.get(f"/internal/apps/{fake_app.app_id}/agents/{two_silos['agent']}", headers=owner_headers).json()

    assert [(s["silo_id"], s["name"], s["vector_db_type"], s["metadata_definition"]) for s in detail["attached_silos"]
            ] == [
        (two_silos["a"], "A", "PGVECTOR", None),
        (two_silos["b"], "B", "PGVECTOR", {"fields": [{"name": "region", "type": "str"}]}),
    ]
    assert detail["silo"] == {
        "silo_id": two_silos["a"], "name": "A", "vector_db_type": "PGVECTOR", "metadata_definition": None,
    }


def test_an_agent_without_silos_has_no_silo(client, db, fake_app, owner_headers):
    agent = _attach(db, fake_app)

    detail = client.get(f"/internal/apps/{fake_app.app_id}/agents/{agent.agent_id}", headers=owner_headers).json()

    assert (detail["silo"], detail["attached_silos"], detail["silo_ids"]) == (None, [], [])


# ==================== DELETING ONE SILO ====================


def _flags(client, headers, agent_id):
    catalogue = client.get("/internal/marketplace/agents", headers=headers).json()["agents"]
    detail = client.get(f"/internal/marketplace/agents/{agent_id}", headers=headers).json()
    return [a["has_knowledge_base"] for a in catalogue if a["agent_id"] == agent_id] + [detail["has_knowledge_base"]]


def test_deleting_the_first_silo_leaves_the_other_attached(client, db_repos, owner_headers):
    db, app = db_repos.db, db_repos.app
    emb = embedding_service(db, app, "kept-emb", eos=past(1))
    first = make_silo(db, app, name="first")
    second = make_silo(db, app, name="second", embedding_service_id=emb.service_id)
    agent_id = _attach(db, app, first.silo_id, second.silo_id).agent_id
    second_id = second.silo_id
    _publish(db, db.get(Agent, agent_id))
    db.commit()
    base = f"/internal/apps/{app.app_id}"
    assert _flags(client, owner_headers, agent_id) == [True, True]

    response = client.delete(f"{base}/silos/{first.silo_id}", headers=owner_headers)

    assert response.status_code in (200, 204), response.text
    db.expire_all()
    detail = client.get(f"{base}/agents/{agent_id}", headers=owner_headers).json()
    assert detail["silo_ids"] == [second_id]
    assert detail["silo"]["silo_id"] == second_id
    assert [w["via"] for w in detail["lifecycle_warnings"]] == ["second"]
    assert _flags(client, owner_headers, agent_id) == [True, True]
    usage = client.get(f"{base}/embedding-services/{emb.service_id}/used-by", headers=owner_headers).json()
    assert [a["agent_id"] for a in usage["agents"]] == [agent_id]


def test_deleting_the_repository_of_one_silo_leaves_the_other_attached(db_repos):
    db, app = db_repos.db, db_repos.app
    other = make_silo(db, app, name="kept")
    repository = db.get(Repository, db_repos.repository.repository_id)
    repository.silo.silo_type = SiloType.REPO.value  # its own silo, so it goes with the repository
    deleted_silo_id = repository.silo_id
    agent_id = _attach(db, app, deleted_silo_id, other.silo_id).agent_id
    other_id = other.silo_id
    db.commit()
    db_repos.allow_repository_delete()

    RepositoryService.delete_repository(repository, db)

    db.expire_all()
    assert db.get(Silo, deleted_silo_id) is None
    assert db.get(Agent, agent_id).silo_ids == [other_id]


def test_an_agent_without_silos_has_no_knowledge_base(client, db, fake_app, owner_headers):
    agent = _attach(db, fake_app)
    _publish(db, agent)
    db.commit()

    assert _flags(client, owner_headers, agent.agent_id) == [False, False]


# ==================== QUERY COUNTS ====================


def test_the_agent_lists_do_not_add_queries_per_agent_or_silo(client, db, fake_app, owner_headers, fake_api_key):
    llm = ai_service(db, fake_app, "qc-llm", eos=past(1))
    silo_ids = []
    for i in range(5):
        silo = make_silo(db, fake_app, embedding_service_id=embedding_service(db, fake_app, eos=past(1)).service_id)
        make_repository(db, fake_app, silo)
        silo_ids.append(silo.silo_id)
    app_id = fake_app.app_id
    public_headers = {"X-API-KEY": fake_api_key.key}
    lists = {
        "internal": (f"/internal/apps/{app_id}/agents/", owner_headers, lambda body: body),
        "public": (f"/public/v1/app/{app_id}/agents/", public_headers, lambda body: body["agents"]),
        "marketplace": ("/internal/marketplace/agents?page_size=100", owner_headers, lambda body: body["agents"]),
    }
    agents = []

    def add(number):
        for _ in range(number):
            agent = _attach(db, fake_app, llm=llm)
            _publish(db, agent)
            agents.append(agent.agent_id)

    def measure(silos_per_agent):
        for agent_id in agents:
            db.get(Agent, agent_id).set_silo_ids(silo_ids[:silos_per_agent])
        db.commit()
        counts = {}
        for name, (url, headers, items) in lists.items():
            db.expire_all()  # nothing cached: a lazy load would show up
            with _statements(db) as statements:
                response = client.get(url, headers=headers)
            assert response.status_code == 200, response.text
            body = items(response.json())
            assert len(body) == len(agents)
            if name == "internal":
                assert {len(a["lifecycle_warnings"]) for a in body} == {1 + silos_per_agent}
            elif name == "public":
                assert {len(a["silo_ids"]) for a in body} == {silos_per_agent}
            else:
                assert {a["has_knowledge_base"] for a in body} == {True}
            counts[name] = len(statements)
        return counts

    add(2)
    two_agents = measure(1), measure(5)
    add(18)
    twenty_agents = measure(1), measure(5)

    assert two_agents[0] == two_agents[1] == twenty_agents[0] == twenty_agents[1]


def test_the_execution_agent_comes_with_everything_of_every_silo(db, fake_app):
    app_id = fake_app.app_id
    emb = embedding_service(db, fake_app, "run-emb")
    parser = OutputParser(name="run-metadata", app_id=app_id, fields=[{"name": "region", "type": "str"}])
    db.add(parser)
    db.flush()
    emb_id, parser_id = emb.service_id, parser.parser_id
    agents = {}
    for number in (1, 5):
        silo_ids = []
        for _ in range(number):
            silo = make_silo(db, fake_app, embedding_service_id=emb_id, metadata_definition_id=parser_id)
            make_repository(db, fake_app, silo)
            silo_ids.append(silo.silo_id)
        tool = _attach(db, fake_app, *silo_ids, is_tool=True)
        agent = _attach(db, fake_app, *reversed(silo_ids))
        db.add(AgentTool(agent_id=agent.agent_id, tool_id=tool.agent_id))
        agents[number] = (agent.agent_id, silo_ids)
    db.commit()

    counts = []
    for agent_id, silo_ids in agents.values():
        db.expunge_all()
        with _statements(db) as load:
            loaded = AgentExecutionRepository.get_agent_with_relationships(db, agent_id)
        with _statements(db) as later:
            tool = loaded.tool_associations[0].tool
            assert loaded.silo is loaded.silos[0]  # what the current runtime reads
            assert (loaded.silo_ids, tool.silo_ids) == (list(reversed(silo_ids)), silo_ids)
            for silo in [*loaded.silos, *tool.silos]:
                assert silo.embedding_service.service_id == emb_id
                assert silo.metadata_definition.parser_id == parser_id
                assert len(silo.repository) == 1
        assert later == []
        counts.append(len(load))

    assert counts[0] == counts[1]

    db.expunge_all()
    with _statements(db) as chat_load:
        AgentExecutionRepository.get_agent_with_relationships(db, agents[5][0], with_silos=False)
    assert not any("agent_silos" in str(statement) for statement in chat_load)
