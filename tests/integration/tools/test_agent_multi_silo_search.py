"""An agent with several silos: its search tools, the shared budget, fixed filters and the file tool (AC-15..AC-19)."""

import asyncio
import threading
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from models.agent import Agent, AgentSilo
from models.folder import Folder
from models.repository import Repository
from models.resource import Resource
from services.agent_service import AgentConfigError, AgentService
from services.metadata_values_cache_service import MetadataValuesCacheService
from sqlalchemy import event
from tools import agentTools
from utils.service_lifecycle import ServiceRetiredError

from tests.integration.tools._agent_silo_support import (
    build,
    document,
    make_agent,
    make_silo,
    runtime,
    search,
    search_tools,
)

pytestmark = pytest.mark.integration

EU = [{"field": "region", "op": "$eq", "value": "eu"}]
EU_FILTER = {"region": {"$eq": "eu"}}
NO_DOCUMENTS = ("0 results. No documents are available from this knowledge base.", [])


@pytest.fixture
def two_silos(db, fake_app):
    """``manuals`` belongs to a repository; ``tickets`` is a plain silo without ``year``."""
    manuals = make_silo(db, fake_app, "Manuals", {"region": "str", "year": "int"})
    tickets = make_silo(db, fake_app, "Tickets", {"region": "str"}, repository=False)
    return manuals, tickets


def _by_silo(tools):
    """Search tools by silo id (their names end with it)."""
    return {int(t.name.rsplit("_", 1)[1]): t for t in search_tools(tools)}


async def test_every_silo_is_searched_directly_and_through_tool_agents(db, fake_app, two_silos):
    manuals, tickets = (silo.silo_id for silo in two_silos)
    agent = make_agent(db, fake_app, "Both", *two_silos, is_tool=True, rag_fixed_filters=EU, rag_k=3)
    middle = make_agent(db, fake_app, "Middle", tools=[agent], is_tool=True)
    boss = make_agent(db, fake_app, "Boss", tools=[middle])
    agent_id, boss_id = agent.agent_id, boss.agent_id
    off_loop_queries = []

    def watch(state):
        if threading.current_thread() is not threading.main_thread():
            off_loop_queries.append(str(state.statement))

    event.listen(db, "do_orm_execute", watch)
    try:
        with runtime(db) as rt:
            (direct,) = await build(db, rt, agent_id)
            nested, _, _ = await build(db, rt, boss_id)
            event.remove(db, "do_orm_execute", watch)

            for tools in (direct, nested):
                assert [t.name for t in search_tools(tools)] == [
                    f"search_manuals_{manuals}", f"search_tickets_{tickets}",
                ]
                first, second = search_tools(tools)
                assert first.description.startswith("Knowledge base: Manuals repository\n\n")
                assert second.description.startswith("Knowledge base: Tickets\n\n")
                rt.store.calls.clear()
                await search(first)
                await search(second)
                assert [(silo_id, sp["filter"], sp["k"]) for silo_id, sp in rt.store.calls] == [
                    (manuals, EU_FILTER, 3), (tickets, EU_FILTER, 3),
                ]
    finally:
        if event.contains(db, "do_orm_execute", watch):
            event.remove(db, "do_orm_execute", watch)
    assert off_loop_queries == []  # the worker thread never used the request's session (no lazy load)


async def test_one_budget_for_all_silos_even_with_parallel_calls(db, fake_app, two_silos):
    agent_id = make_agent(db, fake_app, "Limited", *two_silos, rag_max_retrieval_calls=3).agent_id
    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id)
        first, second = search_tools(tools)
        results = [await search(tool) for tool in (first, second, first, second)]
        assert len(rt.store.calls) == 3
        assert results[3][0].startswith("Search limit reached")

        rt.store.calls.clear()
        (tools,) = await build(db, rt, agent_id)  # a new turn starts again
        results = await asyncio.gather(*(search(tool) for tool in search_tools(tools) * 3))

    assert len(rt.store.calls) == 3
    assert sum(content.startswith("Search limit reached") for content, _ in results) == 3


async def test_a_tool_agent_has_its_own_budget(db, fake_app, two_silos):
    manuals, tickets = two_silos
    sub = make_agent(db, fake_app, "Sub", tickets, is_tool=True, rag_max_retrieval_calls=1)
    boss_id = make_agent(db, fake_app, "Boss", manuals, tools=[sub], rag_max_retrieval_calls=1).agent_id
    with runtime(db) as rt:
        sub_tools, boss_tools = await build(db, rt, boss_id)
        for tools in (sub_tools, boss_tools):
            await search(search_tools(tools)[0])

    assert len(rt.store.calls) == 2


@pytest.mark.parametrize("through_tool_agent", [False, True])
async def test_a_silo_without_the_filtered_field_returns_nothing(db, fake_app, two_silos, through_tool_agent):
    manuals, tickets = (silo.silo_id for silo in two_silos)
    year = [{"field": "year", "op": "$ne", "value": 1987}]
    agent = make_agent(db, fake_app, "Scoped", *two_silos, is_tool=True, rag_fixed_filters=year)
    agent_id = agent.agent_id
    root_id = make_agent(db, fake_app, "Boss", tools=[agent]).agent_id if through_tool_agent else agent_id

    with runtime(db) as rt, patch.object(agentTools.logger, "warning") as warning:
        tools = (await build(db, rt, root_id, search_params={"filter": {"region": "us"}}))[0]
        works, blocked = _by_silo(tools)[manuals], _by_silo(tools)[tickets]
        sampled = {c.kwargs.get("silo_id") for c in rt.values.call_args_list}
        assert await search(blocked) == NO_DOCUMENTS
        assert await search(blocked, region="eu") == NO_DOCUMENTS
        await search(works)

    assert sampled == {manuals}
    assert [silo_id for silo_id, _ in rt.store.calls] == [manuals]
    assert rt.store.calls[0][1]["filter"]["year"] == {"$ne": 1987}
    (logged,) = [c for c in warning.call_args_list if "fixed filters" in c.args[0]]
    message = logged.args[0] % logged.args[1:]
    assert f"Agent {agent_id}, silo {tickets}" in message and "year" in message
    assert "1987" not in message


@pytest.mark.parametrize("filters", [
    pytest.param([{"field": "region", "op": "$ne", "value": "a"}, {"field": "region", "op": "$ne", "value": "b"}],
                 id="two-values-for-one-operator"),
    pytest.param([{"field": "region", "op": "$gt", "value": "a"}], id="range-on-text"),
    pytest.param([{"field": "region", "op": "$eq", "value": ["a", "b"]}], id="list-without-in"),
    pytest.param([{"field": "year", "op": "$eq", "value": "soon"}], id="unconvertible"),
    pytest.param([{"field": "year", "op": "$eq", "value": 1.5}], id="fraction-on-int"),
    pytest.param([{"field": "gone", "op": "$eq", "value": "a"}], id="undeclared"),
    pytest.param([{"field": "region", "op": "$like", "value": "a"}], id="unknown-operator"),
    pytest.param([{"field": "region"}], id="malformed"),
])
async def test_a_filter_that_cannot_be_applied_is_never_weakened(db, fake_app, two_silos, filters):
    manuals = two_silos[0]
    agent = make_agent(db, fake_app, "Stored", manuals, rag_fixed_filters=EU + filters)
    agent_id = agent.agent_id
    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id, search_params={"filter": {"year": 2023}})
        (tool,) = search_tools(tools)
        assert await search(tool) == NO_DOCUMENTS
        assert await search(tool, region="us") == NO_DOCUMENTS
    assert rt.store.calls == []

    if "op" in filters[0] and filters[0]["op"] != "$like":  # the request schema refuses the other two
        agent = db.get(Agent, agent_id)
        with pytest.raises(AgentConfigError) as refused:
            AgentService.validate_fixed_filters(db, agent, {"rag_fixed_filters": filters}, agent.silo_ids)
        assert "soon" not in str(refused.value)


async def test_an_empty_retry_keeps_the_fixed_filter(db, fake_app, two_silos):
    agent_id = make_agent(db, fake_app, "Retry", *two_silos, rag_fixed_filters=EU).agent_id
    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id)
        await search(search_tools(tools)[0], year=2023)  # the store returns nothing: the tool searches again

    assert [sp["filter"] for _, sp in rt.store.calls] == [{**EU_FILTER, "year": {"$eq": 2023}}, EU_FILTER]


async def test_a_chat_filter_reaches_only_the_silos_that_declare_it(db, fake_app, two_silos):
    manuals, tickets = (silo.silo_id for silo in two_silos)
    agent_id = make_agent(db, fake_app, "Chatty", *two_silos, exposed_chat_filters=["year"]).agent_id
    with runtime(db) as rt:
        (tools,) = await build(
            db, rt, agent_id, search_params={"filter": {"year": 2023}, "k": 2, "search_type": "mmr"}
        )
        for tool in search_tools(tools):
            await search(tool)

    calls = dict(rt.store.calls)
    assert calls[manuals]["filter"] == {"year": {"$eq": 2023}}
    assert "filter" not in calls[tickets]
    assert (calls[tickets]["k"], calls[tickets]["search_type"]) == (2, "mmr")
    assert (calls[manuals]["k"], calls[manuals]["search_type"]) == (2, "mmr")


async def test_a_silo_that_fails_to_build_or_search_leaves_the_others(db, fake_app, two_silos):
    manuals, tickets = (silo.silo_id for silo in two_silos)
    agent_id = make_agent(db, fake_app, "Sturdy", *two_silos).agent_id
    real = agentTools.get_retriever_tool

    def failing(silo, *args, **kwargs):
        if silo.silo_id == manuals:
            raise RuntimeError("broken definition")
        return real(silo, *args, **kwargs)

    with runtime(db) as rt:
        with patch.object(agentTools, "get_retriever_tool", side_effect=failing):
            (tools,) = await build(db, rt, agent_id)
        assert [t.name for t in search_tools(tools)] == [f"search_tickets_{tickets}"]

        (tools,) = await build(db, rt, agent_id)
        rt.store.broken.add(manuals)
        rt.store.docs[tickets] = [document("chunk")]
        down, up = search_tools(tools)
        assert await search(down) == (agentTools._SEARCH_ERROR_MSG, [])
        assert (await search(up))[1] == rt.store.docs[tickets]


# ---------------------------------------------------------------- get_repository_file


@pytest.fixture
def two_repositories(db, fake_app, tmp_path, monkeypatch):
    """Two repository silos, each with its own ``dup.txt``; the second also has ``secret.txt``."""
    base = tmp_path / "repos"
    silos, repository_ids = [], []
    for name, files in (("Manuals", ["dup.txt"]), ("Contracts", ["dup.txt", "secret.txt"])):
        silo = make_silo(db, fake_app, name)
        repository_id = db.query(Repository).filter(Repository.silo_id == silo.silo_id).one().repository_id
        folder = Folder(name="f", repository_id=repository_id)
        db.add(folder)
        db.flush()
        (base / str(repository_id) / "f").mkdir(parents=True)
        for filename in files:
            db.add(Resource(name=filename, uri=filename, repository_id=repository_id, folder_id=folder.folder_id))
            (base / str(repository_id) / "f" / filename).write_text(f"{name} {filename}", encoding="utf-8")
        db.flush()
        silos.append(silo)
        repository_ids.append(repository_id)
    monkeypatch.setattr("services.repository_service.REPO_BASE_FOLDER", str(base))
    work = tmp_path / "work"
    work.mkdir()
    agent_id = make_agent(db, fake_app, "Files", *silos).agent_id
    return agent_id, [silo.silo_id for silo in silos], repository_ids, str(work)


async def _file_tools(db, rt, agent_id, work):
    (tools,) = await build(db, rt, agent_id, working_dir=work)
    return [t for t in tools if t.name == "get_repository_file"]


async def test_a_name_in_two_repositories_asks_which(db, two_repositories):
    agent_id, _, (first, second), work = two_repositories
    with runtime(db) as rt:
        (tool,) = await _file_tools(db, rt, agent_id, work)

        ambiguous = tool.invoke({"file": "dup.txt"})
        assert "matches several files" in ambiguous
        assert f"'Manuals repository' (ref {first}/f/dup.txt)" in ambiguous
        assert f"'Contracts repository' (ref {second}/f/dup.txt)" in ambiguous
        assert "Manuals dup.txt" in tool.invoke({"file": f"{first}/f/dup.txt"})
        assert "Contracts dup.txt" in tool.invoke({"file": f"{second}/f/dup.txt"})  # not overwritten
        assert "secret.txt" in tool.invoke({"file": "nope"})


async def test_a_repository_without_get_files_is_never_read_or_named(db, two_repositories):
    agent_id, (first_silo, second_silo), (_, second), work = two_repositories
    db.get(AgentSilo, (agent_id, second_silo)).can_get_files = False
    with runtime(db) as rt:
        (tool,) = await _file_tools(db, rt, agent_id, work)

        assert "Manuals dup.txt" in tool.invoke({"file": "dup.txt"})
        for wanted in (f"{second}/f/dup.txt", f"{second}/f/secret.txt", "secret.txt", "f/secret.txt", "nope"):
            answer = tool.invoke({"file": wanted})
            assert answer.startswith("[Error]"), wanted
            listing = answer.split("Available files:")[1]
            assert "Contracts" not in answer and "secret" not in listing
        assert "Contracts" not in tool.description

        db.get(AgentSilo, (agent_id, first_silo)).can_get_files = False
        assert await _file_tools(db, rt, agent_id, work) == []


# ---------------------------------------------------------------- chat filter values


def test_chat_filter_values_are_read_under_each_agents_fixed_filters(db, fake_app, two_silos):
    manuals, tickets = two_silos
    other = make_silo(db, fake_app, "Other", {"year": "int"})
    scoped = make_agent(db, fake_app, "Scoped", manuals, other, is_tool=True, rag_fixed_filters=EU)
    open_one = make_agent(db, fake_app, "Open", tickets, is_tool=True)
    boss = make_agent(db, fake_app, "Boss", tools=[scoped, open_one], exposed_chat_filters=["region", "year"])
    boss_id, ids = boss.agent_id, (manuals.silo_id, tickets.silo_id, other.silo_id)
    db.commit()

    with runtime(db) as rt:
        AgentService().get_chat_filter_values(db, db.get(Agent, boss_id))
        asked = [(c.args[0], c.args[1], c.kwargs.get("filter_metadata")) for c in rt.values.call_args_list]
        rt.values.reset_mock()
        only_blocked = AgentService().get_chat_filter_field_values(db, db.get(Agent, boss_id), "year")

    manuals_id, tickets_id, other_id = ids
    assert sorted(asked, key=str) == sorted(
        [(manuals_id, "region", EU_FILTER), (tickets_id, "region", None), (manuals_id, "year", EU_FILTER)], key=str
    )
    assert only_blocked == ["2023"]
    assert other_id not in {call.args[0] for call in rt.values.call_args_list}


async def test_a_silo_with_a_malformed_metadata_definition_does_not_stop_the_turn(db, fake_app, two_silos):
    """The notice about loosely written booleans reads the definition of every silo with fixed filters."""
    manuals, tickets = two_silos
    tickets.metadata_definition.fields = 5
    manuals_id = manuals.silo_id
    agent_id = make_agent(db, fake_app, "Half", *two_silos, rag_fixed_filters=EU).agent_id

    with runtime(db) as rt:
        (tools,) = await build(db, rt, agent_id)

    assert list(_by_silo(tools)) == [manuals_id]


async def test_a_retired_silo_fails_its_own_search_only(db, fake_app, two_silos):
    """Both tools are built; the retired embedding service stops the search that would use it."""
    manuals, tickets = two_silos
    tickets.embedding_service.end_of_service_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    manuals_id, tickets_id = manuals.silo_id, tickets.silo_id
    agent_id = make_agent(db, fake_app, "Retired", *two_silos).agent_id
    MetadataValuesCacheService._reset_for_testing()  # silo ids repeat across tests
    vector_store = MagicMock()
    vector_store.get_distinct_metadata_values.return_value = []
    vector_store.get_retriever.return_value.ainvoke = AsyncMock(return_value=[document("a manual")])

    with runtime(db, real_store=vector_store) as rt:
        (tools,) = await build(db, rt, agent_id)
        by_silo = _by_silo(tools)
        assert list(by_silo) == [manuals_id, tickets_id]

        _, documents = await search(by_silo[manuals_id])
        assert [d.page_content for d in documents] == ["a manual"]
        with pytest.raises(ServiceRetiredError):
            await search(by_silo[tickets_id])

    assert vector_store.get_retriever.call_count == 1  # nothing was asked of the retired silo
