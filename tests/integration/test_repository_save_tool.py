"""The ``save_file_to_repository`` tool (FR-15, FR-16, FR-18, FR-19).

The real tool over the real service, on the committed rows and guarded storage of the service's tests. The
behaviour behind a human approval, through the routers, is in ``test_repository_save_approval.py``.
"""

import asyncio
import os
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain.agents import create_agent as build_graph
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool, tool

from models.agent import Agent, AgentSilo, AgentTool
from models.ai_service import AIService
from models.resource import Resource
from repositories.agent_execution_repository import AgentExecutionRepository
from services import agent_file_save_service as service
from services.agent_metrics_collector import METRICS_TOOL_TYPE_KEY
from services import bulkheads
from services.sandbox_output_pull import FetchResult, FetchStatus, Retry
from services.sandbox_session_service import SandboxSessionService, sandbox_session_service
from tests.factories import AgentFactory, AIServiceFactory, configure_factories
from tests.integration import test_agent_file_save_service as saving
from tools import agentTools
from tools import repository_save_tool as save_tool_module
from tools.repository_save_tool import TOOL_NAME, build_repository_save_tool, create_repository_save_tool

pytestmark = pytest.mark.integration

live = saving.live
world = saving.world

CONVERSATION = saving.CONVERSATION


class Model(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class Handle:
    """What the tool uses of the turn's sandbox handle, answering every fetch the same way."""

    def __init__(
        self, status: FetchStatus, data: bytes = b"version two", reason: str = "", remote=(), retry=Retry.NOW
    ):
        self.status, self.data, self.reason, self.retry = status, data, reason, retry
        self.pre_existing_remote_files = set(remote)
        self.fetched: list[tuple[str, str]] = []

    async def fetch_output_file(self, name, dest_dir):
        self.fetched.append((name, dest_dir))
        if self.status != FetchStatus.FETCHED:
            return FetchResult(self.status, reason=self.reason, retry=self.retry)
        path = os.path.join(dest_dir, name)
        with open(path, "wb") as fh:
            fh.write(self.data)
        return FetchResult(self.status, path=path, size=len(self.data))


def targets(world):
    return service.list_save_targets(world.agent_id, world.live.ids.app)


def make(world, **overrides):
    values = {
        "agent_id": world.agent_id, "app_id": world.live.ids.app, "repositories": targets(world),
        "user_context": world.user, "conversation_id": CONVERSATION,
        "working_dir": str(saving.working_dir(world, overrides.get("conversation_id", CONVERSATION))),
    }
    values.update(overrides)
    return create_repository_save_tool(**values)


async def invoke(made, call_id="call-1", **args):
    return await made.ainvoke({"name": made.name, "args": args, "id": call_id, "type": "tool_call"})


def staging_left(world) -> list[str]:
    uploads = world.tmp / "uploads"
    return sorted(p.name for p in uploads.iterdir() if p.name.startswith("save-")) if uploads.exists() else []


def saved_files(world) -> dict[str, bytes]:
    return {os.path.basename(path): data for path, data in saving.stored(world)[0].items() if "agent-output" in path}


async def generated(world, name, data=b"generated", conversation=CONVERSATION):
    return await asyncio.to_thread(saving.generated, world, name, data, conversation)


async def upload(world, name, data=b"uploaded", **kwargs):
    return await asyncio.to_thread(saving.upload, world, name, data, **kwargs)


# ----- what the model sees -----


async def test_the_model_can_only_give_a_file_and_a_repository(world):
    made = make(world)

    assert set(made.tool_call_schema.model_json_schema()["properties"]) == {"file", "repository"}
    assert "ONLY when the user or your instructions explicitly ask" in made.description
    assert "never a path or URL" in made.description and "never replaced" in made.description
    assert "Repository: 'repo'." in made.description and "Several" not in made.description


async def test_the_description_names_the_repositories_when_there_are_several(world):
    other = saving.add_target(world, "Archive")

    description = make(world).description

    assert f"'repo' (id {world.live.ids.repository})" in description
    assert f"'Archive' (id {other})" in description and "`repository`" in description


async def test_a_repository_is_chosen_by_id_or_name(world):
    other = saving.add_target(world, "Archive")
    await generated(world, "a.csv")
    made = make(world)

    unsaid = await invoke(made, file="a.csv")
    by_number = await invoke(made, call_id="call-2", file="a.csv", repository=other)

    assert unsaid.status == "error" and "'Archive'" in unsaid.content and "'repo'" in unsaid.content
    assert by_number.status == "success" and "repository 'Archive'" in by_number.content


async def test_the_result_says_where_it_is_without_server_paths(world):
    await generated(world, "notes.txt", saving.WORDS)

    reply = await invoke(make(world), file="output/notes.txt")

    assert reply.status == "success"
    assert f"'agent-output/{world.agent_id}-Writer/notes.txt'" in reply.content
    assert "It is searchable in the knowledge base." in reply.content
    assert "last version delivered" not in reply.content
    assert str(world.tmp) not in reply.content and str(world.live.base) not in reply.content


@pytest.mark.parametrize("outcome, words", [
    (service.SaveOutcome.SEARCHABLE, "It is searchable"),
    (service.SaveOutcome.NOT_SEARCHABLE_TYPE, "not searchable: files of this type are not indexed"),
    (service.SaveOutcome.NOT_SEARCHABLE_YET, "not searchable yet"),
    (service.SaveOutcome.INDEXING_FAILED, "indexing failed with an error"),
    (service.SaveOutcome.NOT_INDEXED_BUSY, "not indexed because too many files were being indexed"),
])
async def test_every_outcome_is_told_in_plain_words(world, mocker, outcome, words):
    result = service.SaveResult(outcome, 1, "Docs", "agent-output/1-a/x.txt", 5, last_delivered_version=True)
    mocker.patch.object(save_tool_module, "save_file", AsyncMock(return_value=result))

    reply = await invoke(make(world), file="x.txt")

    assert words in reply.content and "the platform's copy was saved" in reply.content


async def test_server_facts_given_by_the_model_are_ignored(world):
    await generated(world, "a.csv", b"mine")
    await generated(world, "theirs.csv", b"theirs", conversation=saving.OTHER_CONVERSATION)
    theirs = saving.working_dir(world, saving.OTHER_CONVERSATION)

    reply = await invoke(
        make(world), file="a.csv", app_id=999_999, agent_id=999_999, working_dir=str(theirs),
        fetched_path=str(theirs / "output" / "theirs.csv"), conversation_id=saving.OTHER_CONVERSATION,
        local_copies="current", user_context={"user_id": 1}, turn_upload_ids=["x"],
        preexisting_output_files=[], tool_call_id="forged",
    )

    assert reply.status == "success" and reply.tool_call_id == "call-1"
    assert saved_files(world) == {"a.csv": b"mine"}


async def test_an_unexpected_failure_is_a_tool_message(world, mocker):
    mocker.patch.object(save_tool_module, "save_file", AsyncMock(side_effect=RuntimeError("secret /srv/data")))

    reply = await invoke(make(world), file="a.csv")

    assert reply.status == "error" and "could not be saved" in reply.content and "secret" not in reply.content


# ----- files of the code sandbox -----


@pytest.mark.parametrize("status, data, last_delivered", [
    (FetchStatus.FETCHED, b"version two", False),
    (FetchStatus.LOCAL, b"version one", False),
    (FetchStatus.NOT_FOUND, b"version one", True),
    (FetchStatus.GONE, b"version one", True),
])
async def test_what_the_fetch_says_decides_the_version_saved(world, status, data, last_delivered):
    await generated(world, "a.csv", b"version one")
    handle = Handle(status)

    reply = await invoke(make(world, sandbox_handle=handle, has_code_interpreter=True), file="output/a.csv")

    assert reply.status == "success", reply.content
    assert saved_files(world) == {"a.csv": data}
    assert ("the platform's copy was saved" in reply.content) is last_delivered
    assert [name for name, _ in handle.fetched] == ["a.csv"]
    assert staging_left(world) == []
    output = str(saving.working_dir(world) / "output")
    assert not handle.fetched[0][1].startswith(output), "fetched outside output/, or it would be delivered twice"


@pytest.mark.parametrize("status, reason, retry, says", [
    (FetchStatus.OVER_LIMIT, "the file is over the size limit", Retry.NEVER, "This file cannot be saved"),
    (FetchStatus.FAILED, "it is not a regular file", Retry.NEVER, "This file cannot be saved"),
    (FetchStatus.OVER_LIMIT, "too many sandbox files fetched in this turn", Retry.NEXT_TURN,
     "asks again in a new message"),
    (FetchStatus.FAILED, "the sandbox expired during this turn", Retry.NEXT_TURN, "asks again in a new message"),
    (FetchStatus.FAILED, "the sandbox is busy delivering files", Retry.NOW, "Try again."),
], ids=["size", "not-regular", "turn-limit", "expired", "busy"])
async def test_a_failed_fetch_never_falls_back_to_the_older_copy(world, status, reason, retry, says):
    await generated(world, "a.csv", b"version one")

    reply = await invoke(make(
        world, sandbox_handle=Handle(status, reason=reason, retry=retry), has_code_interpreter=True,
    ), file="a.csv")

    assert reply.status == "error" and reason in reply.content and "Nothing was saved" in reply.content
    assert says in reply.content
    assert ("Try again." in reply.content) is (retry is Retry.NOW)
    assert saved_files(world) == {} and staging_left(world) == []


async def test_a_fetch_that_raises_is_a_failed_fetch(world):
    await generated(world, "a.csv")
    handle = Handle(FetchStatus.FETCHED)
    handle.fetch_output_file = AsyncMock(side_effect=RuntimeError("boom"))

    reply = await invoke(make(world, sandbox_handle=handle, has_code_interpreter=True), file="a.csv")

    assert reply.status == "error" and "could not be checked" in reply.content
    assert saved_files(world) == {} and staging_left(world) == []


async def test_after_a_failed_fetch_an_upload_is_saved_only_by_id(world):
    file_id = await upload(world, "a.csv", b"uploaded")
    handle = Handle(FetchStatus.FAILED, reason="the sandbox could not be checked")
    made = make(world, sandbox_handle=handle, has_code_interpreter=True)

    by_name = await invoke(made, file="a.csv")
    by_id = await invoke(made, call_id="call-2", file=file_id)

    assert by_name.status == "error" and file_id in by_name.content
    assert by_id.status == "success", by_id.content
    assert [name for name, _ in handle.fetched] == ["a.csv"], "an upload asked for by id needs no fetch"


async def test_a_generated_file_asked_for_by_id_is_fetched_by_its_name(world):
    await generated(world, "a.csv", b"version one")
    ids = await asyncio.to_thread(saving.register_outputs, world)
    handle = Handle(FetchStatus.FETCHED)

    reply = await invoke(make(world, sandbox_handle=handle, has_code_interpreter=True), file=ids["a.csv"])

    assert reply.status == "success", reply.content
    assert [name for name, _ in handle.fetched] == ["a.csv"]
    assert saved_files(world) == {"a.csv": b"version two"}


async def test_without_a_code_interpreter_the_local_files_are_the_current_ones(world):
    """Nothing else holds a newer version of what URL downloads or remote agents wrote to output/."""
    await generated(world, "downloaded.csv", b"downloaded")

    reply = await invoke(make(world), file="downloaded.csv")

    assert reply.status == "success" and "platform's copy" not in reply.content
    assert saved_files(world) == {"downloaded.csv": b"downloaded"}


async def test_an_unavailable_interpreter_with_no_sandbox_saves_the_platforms_copy(world):
    await generated(world, "a.csv")

    reply = await invoke(make(world, sandbox_handle=None, has_code_interpreter=True), file="a.csv")

    assert reply.status == "success" and "the platform's copy was saved" in reply.content


@pytest.fixture
def left_sandbox(world):
    """A sandbox an earlier turn of the conversation left in this process."""
    key = SandboxSessionService.session_key(world.agent_id, CONVERSATION)
    sandbox_session_service._sessions[key] = object()
    yield
    sandbox_session_service._sessions.pop(key, None)


@pytest.mark.parametrize("has_code_interpreter", [True, False], ids=["unavailable", "switched-off"])
async def test_a_sandbox_that_cannot_be_checked_leaves_local_copies_unverified(
    world, left_sandbox, has_code_interpreter
):
    await generated(world, "a.csv")
    file_id = await upload(world, "mine.csv")
    made = make(world, sandbox_handle=None, has_code_interpreter=has_code_interpreter)

    refused = await invoke(made, file="a.csv")
    by_name = await invoke(made, call_id="call-2", file="mine.csv")
    by_id = await invoke(made, call_id="call-3", file=file_id)

    assert refused.status == "error" and "code sandbox is not available" in refused.content
    assert "Try again." not in refused.content
    assert by_name.status == "error" and file_id in by_name.content, "the upload is still offered by its id"
    assert by_id.status == "success"
    assert saved_files(world) == {"mine.csv": b"uploaded"}


async def test_the_repositories_name_cannot_break_out_of_the_description(world):
    other = saving.add_target(world, "O'Brien \"team\"\ndocs\u2019")
    await generated(world, "a.csv")
    made = make(world)

    by_its_listed_name = await invoke(made, file="a.csv", repository="OBrien team docs")

    assert f"'OBrien team docs' (id {other})" in made.description and "\n" not in made.description
    assert by_its_listed_name.status == "success", by_its_listed_name.content


@pytest.mark.parametrize("name", ["old.csv", "older.csv"], ids=["local", "sandbox"])
async def test_without_a_conversation_files_of_earlier_turns_are_refused(world, name):
    (saving.working_dir(world, None) / "output").mkdir(parents=True)
    saving.generated(world, name, conversation=None)
    handle = Handle(FetchStatus.FETCHED, remote={"output/older.csv"})
    made = make(world, conversation_id=None, sandbox_handle=handle, has_code_interpreter=True)

    reply = await invoke(made, file=name)

    assert reply.status == "error"
    assert handle.fetched == [] and saved_files(world) == {}


@pytest.mark.parametrize("blocked", ["fetch", "save"])
async def test_a_cancelled_turn_removes_the_staging_directory(world, mocker, blocked):
    await generated(world, "a.csv")
    reached = asyncio.Event()

    async def hang(*_args):
        reached.set()
        await asyncio.Event().wait()

    handle = Handle(FetchStatus.FETCHED)
    if blocked == "fetch":
        handle.fetch_output_file = hang
    else:
        mocker.patch.object(save_tool_module, "save_file", hang)
    task = asyncio.create_task(
        invoke(make(world, sandbox_handle=handle, has_code_interpreter=True), file="a.csv")
    )
    await asyncio.wait_for(reached.wait(), 10)
    assert len(staging_left(world)) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert staging_left(world) == []


# ----- several calls in one turn -----


def graph_of(made, *calls, extra=()):
    messages = iter((AIMessage(content="", tool_calls=list(calls)), AIMessage(content="done")))
    return build_graph(model=Model(messages=messages, disable_streaming=True), tools=[made, *extra])


def call(call_id, **args):
    return {"name": TOOL_NAME, "args": args, "id": call_id}


async def tool_messages(graph):
    state = await graph.ainvoke({"messages": [("user", "save them")]})
    return [m for m in state["messages"] if m.type == "tool"]


async def test_ten_files_asked_for_at_once_are_saved_one_after_the_other(world, mocker):
    names = [f"file{n}.csv" for n in range(10)]
    for name in names:
        await generated(world, name, name.encode())
    running, most = 0, 0
    real_save = service.save_file

    async def counting(request, indexing):
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            return await real_save(request, indexing)
        finally:
            running -= 1

    mocker.patch.object(save_tool_module, "save_file", counting)

    replies = await tool_messages(graph_of(make(world), *(call(f"c{i}", file=n) for i, n in enumerate(names))))

    assert [r.status for r in replies] == ["success"] * 10, [r.content for r in replies]
    assert saved_files(world) == {name: name.encode() for name in names}
    assert most == 1


@pytest.fixture
def slow_indexing(world, monkeypatch):
    """Each file takes 0.4 s to embed, a turn waits 1 s in all, and the App has two indexing shares."""
    monkeypatch.setattr(service, "INDEXING_WAIT_SECONDS", 1.0)
    monkeypatch.setattr(bulkheads, "INDEXING", bulkheads.Bulkhead("busy", 10, per_app=2))
    embed = world.live.embeddings.embed_documents

    def slow(texts):
        assert "broken" not in " ".join(texts), "the provider refuses this one"
        time.sleep(0.4)
        return embed(texts)

    monkeypatch.setattr(world.live.embeddings, "embed_documents", slow)
    yield bulkheads.INDEXING
    wait_for_indexing()


def wait_for_indexing():
    deadline = time.monotonic() + 30
    while bulkheads.INDEXING.in_use:
        assert time.monotonic() < deadline, "indexing did not finish"
        time.sleep(0.05)


def statuses(world) -> dict[str, str]:
    world.db.rollback()
    rows = world.db.query(Resource).filter(Resource.repository_id == world.live.ids.repository)
    return {row.uri: row.status for row in rows}


async def test_ten_slow_files_are_all_stored_and_indexed_within_one_wait(world, slow_indexing):
    names = [f"file{n}.txt" for n in range(10)]
    for name in names:
        await generated(world, name, f"the words that make up {name}".encode())
    most_shares = 0

    async def watch():
        nonlocal most_shares
        while True:
            most_shares = max(most_shares, slow_indexing.in_use)
            await asyncio.sleep(0.02)

    watching = asyncio.create_task(watch())
    started = time.monotonic()
    replies = await tool_messages(graph_of(make(world), *(call(f"c{i}", file=n) for i, n in enumerate(names))))
    waited = time.monotonic() - started
    watching.cancel()

    assert [r.status for r in replies] == ["success"] * 10, [r.content for r in replies]
    assert waited < 3.5, "ten files of 0.4 s each would be 4 s if each were waited for"
    assert "not searchable yet" in replies[-1].content
    await asyncio.to_thread(wait_for_indexing)
    assert statuses(world) == {name: "indexed" for name in names}
    assert most_shares == 1


async def test_the_indexing_job_outlives_a_cancelled_turn(world, slow_indexing, monkeypatch):
    monkeypatch.setattr(service, "INDEXING_WAIT_SECONDS", 0.05)
    names = [f"file{n}.txt" for n in range(4)]
    for name in names:
        await generated(world, name, f"the words that make up {name}".encode())

    async def never_ends() -> str:
        """Keeps the turn running."""
        await asyncio.Event().wait()

    graph = graph_of(
        make(world), *(call(f"c{i}", file=n) for i, n in enumerate(names)),
        {"name": "never_ends", "args": {}, "id": "c-hang"}, extra=[never_ends],
    )
    turn = asyncio.create_task(tool_messages(graph))
    while len(statuses(world)) < 4:
        await asyncio.sleep(0.02)
    assert "indexed" not in list(statuses(world).values())[1:], "cancelled before the job is done"

    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn

    await asyncio.to_thread(wait_for_indexing)
    assert statuses(world) == {name: "indexed" for name in names}


async def test_one_file_that_fails_to_index_does_not_stop_the_others(world, slow_indexing):
    for name, text in (
        ("a.txt", b"fine words in the first file"),
        ("b.txt", b"broken words in the second file"),
        ("c.txt", b"fine words in the third file"),
    ):
        await generated(world, name, text)

    await tool_messages(graph_of(
        make(world), call("c1", file="a.txt"), call("c2", file="b.txt"), call("c3", file="c.txt"),
    ))

    await asyncio.to_thread(wait_for_indexing)
    assert statuses(world) == {"a.txt": "indexed", "b.txt": "error", "c.txt": "indexed"}


async def test_a_waiting_save_does_not_block_other_tools(world, mocker):
    other_ran = asyncio.Event()
    real_save = service.save_file

    async def after_the_other_tool(request, indexing):
        await asyncio.wait_for(other_ran.wait(), 10)
        return await real_save(request, indexing)

    @tool
    async def other() -> str:
        """Another tool."""
        other_ran.set()
        return "ran"

    mocker.patch.object(save_tool_module, "save_file", after_the_other_tool)
    await generated(world, "a.csv")

    replies = await tool_messages(graph_of(
        make(world), call("c1", file="a.csv"), call("c2", file="a.csv"),
        {"name": "other", "args": {}, "id": "c3"}, extra=(other,),
    ))

    assert [r.status for r in replies] == ["success"] * 3, [r.content for r in replies]
    assert set(saved_files(world)) == {"a.csv", "a-2.csv"}


async def test_a_replayed_call_returns_the_first_result(world):
    await generated(world, "a.csv")

    first = await invoke(make(world), file="a.csv")
    again = await invoke(make(world), file="a.csv")

    assert "already saved it" in again.content and "already saved it" not in first.content
    assert list(saved_files(world)) == ["a.csv"]


# ----- where the tool is offered -----


@contextmanager
def assembled(mcp_names=(), middleware=()):
    """Run the real ``create_agent``; yields the tool lists of every graph it (and its sub-agents) builds."""
    graphs = []

    class FakeMCP:
        async def get_tools(self):
            return [StructuredTool.from_function(func=lambda: "x", name=n, description=n) for n in mcp_names]

    def graph(**kwargs):
        graphs.append(kwargs["tools"])
        return MagicMock()

    with (
        patch.object(agentTools, "get_llm", return_value=MagicMock()),
        patch.object(agentTools, "create_langchain_agent", side_effect=graph),
        patch.object(
            agentTools.MCPClientManager, "get_client", AsyncMock(return_value=FakeMCP() if mcp_names else None)
        ),
        patch.object(
            agentTools.CheckpointerCacheService, "get_async_checkpointer", AsyncMock(return_value=MagicMock())
        ),
        patch("tools.middleware.factory.build_agent_middlewares", return_value=list(middleware)),
    ):
        yield graphs


async def build_agent(world, agent_id=None, **kwargs):
    world.db.expire_all()
    agent = AgentExecutionRepository().get_agent_with_relationships(world.db, agent_id or world.agent_id)
    await agentTools.create_agent(
        agent, user_context=world.user, working_dir=str(saving.working_dir(world)),
        conversation_id=CONVERSATION, **kwargs,
    )


def named(tools, name=TOOL_NAME):
    return [t for t in tools if getattr(t, "name", None) == name]


async def test_the_tool_is_offered_with_the_setting_on(world):
    with assembled() as graphs:
        await build_agent(world)

    made = named(graphs[-1])
    assert len(made) == 1 and made[0].metadata[METRICS_TOOL_TYPE_KEY] == "BUILTIN"


async def test_the_tool_is_absent_with_the_setting_off(world):
    saving.set_saving(world, False)

    with assembled() as graphs:
        await build_agent(world)

    assert named(graphs[-1]) == []


async def test_an_ocr_agent_does_not_get_it(world):
    world.db.get(Agent, world.agent_id).type = "ocr_agent"
    world.db.commit()
    try:
        with assembled() as graphs:
            agent = world.db.get(Agent, world.agent_id)
            with patch.object(AgentExecutionRepository, "get_agent_with_relationships", return_value=agent):
                await build_agent(world)
        assert named(graphs[-1]) == []
    finally:
        world.db.rollback()
        world.db.execute(Agent.__table__.update().where(Agent.agent_id == world.agent_id).values(type="agent"))
        world.db.commit()


def attach_as_tool(world, parent_saves: bool, sub_name="helper"):
    """A sub-agent with "save files" on, used as a tool by the agent of ``world``."""
    configure_factories(world.db)
    app = world.db.get(Agent, world.agent_id).app
    service_row = AIServiceFactory(app=app)
    sub = AgentFactory(app=app, ai_service=service_row, name=sub_name, is_tool=True)
    world.ai_services.append(service_row.service_id)
    world.agents.append(sub.agent_id)
    world.db.add(AgentSilo(agent_id=sub.agent_id, silo_id=world.live.silo_id, can_save_files=True))
    world.db.add(AgentTool(agent_id=world.agent_id, tool_id=sub.agent_id))
    world.db.commit()
    saving.set_saving(world, parent_saves)
    return sub


@pytest.fixture
def detach(world):
    """Remove what ``attach_as_tool`` committed, before ``world`` is torn down."""
    world.ai_services = []
    yield
    world.db.rollback()
    world.db.query(AgentTool).filter(AgentTool.agent_id == world.agent_id).delete()
    world.db.query(AgentSilo).filter(AgentSilo.agent_id.in_(world.agents)).delete()
    world.db.query(Agent).filter(Agent.agent_id.in_(world.agents)).delete()
    # A committed service left behind would outlive the app and pass for a platform service in later tests.
    world.db.query(AIService).filter(AIService.service_id.in_(world.ai_services)).delete()
    world.db.commit()


async def test_an_agent_used_as_a_tool_does_not_get_it(world, detach):
    attach_as_tool(world, parent_saves=False)

    with assembled() as graphs:
        await build_agent(world)

    assert len(graphs) == 2, "the sub-agent's graph and the parent's"
    assert [named(tools) for tools in graphs] == [[], []]


async def test_an_agent_tool_of_the_same_name_is_renamed(world, detach):
    attach_as_tool(world, parent_saves=True, sub_name=TOOL_NAME)

    with assembled() as graphs:
        await build_agent(world)

    tools = graphs[-1]
    assert [type(t).__name__ for t in named(tools)] == ["StructuredTool"]
    assert [type(t).__name__ for t in named(tools, f"{TOOL_NAME}_2")] == ["IACTTool"]


async def test_the_renamed_agent_tool_is_gated_like_the_platform_tool(world, detach):
    attach_as_tool(world, parent_saves=True, sub_name=TOOL_NAME)
    gate = HumanInTheLoopMiddleware(interrupt_on={TOOL_NAME: {"allowed_decisions": ["approve", "reject"]}})

    with assembled(middleware=[gate]) as graphs:
        await build_agent(world)

    assert [type(t).__name__ for t in named(graphs[-1])] == ["StructuredTool"]
    assert gate.interrupt_on[f"{TOOL_NAME}_2"] == gate.interrupt_on[TOOL_NAME]


async def test_an_mcp_tool_cannot_take_its_place(world):
    with assembled(mcp_names=(TOOL_NAME, "search_web")) as graphs:
        await build_agent(world)

    tools = graphs[-1]
    assert len(named(tools)) == 1 and named(tools)[0].metadata[METRICS_TOOL_TYPE_KEY] == "BUILTIN"
    assert len(named(tools, "search_web")) == 1


async def test_only_this_turns_uploads_are_passed_on(world, mocker):
    spy = mocker.spy(save_tool_module, "build_repository_save_tool")
    files = [{"file_id": "new", "uploaded_this_turn": True}, {"file_id": "old", "uploaded_this_turn": False}]

    with assembled():
        await build_agent(world, attached_files=files)

    assert spy.call_args.kwargs["turn_upload_ids"] == ["new"]
    assert spy.call_args.kwargs["has_code_interpreter"] is False


async def test_the_chats_silo_never_has_the_setting():
    from tests.unit.tools._create_agent_harness import _agent, _config

    surface = agentTools._effective_surface(_agent(), _config("A"))

    assert [attached.can_save_files for attached in surface.silos] == [False]


async def test_repositories_that_cannot_be_listed_do_not_remove_the_tool(world, mocker):
    mocker.patch.object(save_tool_module, "list_save_targets", side_effect=RuntimeError("db down"))
    await generated(world, "a.csv")

    made = await build_repository_save_tool(
        agent_id=world.agent_id, app_id=world.live.ids.app, user_context=world.user,
        conversation_id=CONVERSATION, working_dir=str(saving.working_dir(world)),
    )

    assert "say which one with `repository`" in made.description and "'repo'" not in made.description
    assert (await invoke(made, file="a.csv")).status == "success"


async def test_an_agent_that_may_save_nowhere_does_not_get_it(world):
    saving.set_saving(world, False)

    made = await build_repository_save_tool(
        agent_id=world.agent_id, app_id=world.live.ids.app, user_context=world.user,
        conversation_id=CONVERSATION, working_dir=str(saving.working_dir(world)),
    )

    assert made is None
