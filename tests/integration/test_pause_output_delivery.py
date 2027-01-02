"""
Files produced before a human-approval pause are delivered at the pause, exactly once over pause + resume.

Real turn preparation, approval records, file registry and LangGraph graph (with the human-in-the-loop
middleware); only the model and the sandbox provider are fakes.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from langchain.agents import create_agent as build_graph
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from models.hitl_approval import ApprovalChannel, ApprovalStatus, HITLApproval
from schemas.hitl_approval_schemas import ApprovalDecisionSchema
from services import agent_execution_service as execution
from services import hitl_approval_service as approvals
from services.agent_execution_service import AgentExecutionService, _LazySandboxHandle
from services.agent_streaming_service import AgentStreamingService
from services.file_management_service import FileManagementService
from services.sandbox_output_pull import FetchStatus
from services.sandbox_session_service import sandbox_session_service
from tools.sandbox.provider import SandboxHandle, SandboxProvider

pytestmark = pytest.mark.integration


class FakeSandbox(SandboxProvider):
    """Remote (file-sync) or shared-disk provider whose ``output/`` is a dict or the local working dir."""

    SUPPORTED_LANGUAGES = ["bash"]
    PROVIDER_NAME = "fake"

    def __init__(self, remote: bool):
        self.requires_file_sync = remote
        self.files: dict[str, bytes] = {}

    def create_sandbox(self, working_dir, **kwargs):
        return SandboxHandle("fake-1", working_dir, "fake")

    def destroy_sandbox(self, handle): self.files.clear()
    def run_code(self, handle, code, **kwargs): return None
    def write_file(self, handle, filename, data): ...
    def touch_sandbox(self, handle, idle_timeout_s): ...
    def read_file(self, handle, filename): return self.files[filename]
    def read_file_limited(self, handle, filename, max_bytes): return self.files[filename][: max_bytes + 1]
    def list_files(self, handle): return [f"/workspace/{p}" for p in self.files]
    def file_sizes(self, handle, rel_paths): return {p: len(self.files[p]) for p in rel_paths if p in self.files}


class Model(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def call(tool_name: str, call_id: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": tool_name, "args": args, "id": call_id}])


class World:
    """One conversation-capable agent whose graph runs the scripted model replies."""

    def __init__(self, replies, remote: bool):
        self.provider = FakeSandbox(remote)
        self.model = Model(messages=iter(replies), disable_streaming=True)
        self.checkpointer = InMemorySaver()
        self.ran_danger = 0
        self.during_danger = None  # async hook run inside the approved tool

    async def create_agent(self, agent, search_params, session_id, user_context, working_dir, **kwargs):
        handle = kwargs["sandbox_handle"]

        @tool
        async def make_file(name: str, content: str = "") -> str:
            """Produce a file with code."""
            handle.get()
            data = (content or name).encode()
            if self.provider.requires_file_sync:
                self.provider.files[f"output/{name}"] = data
            else:
                with open(os.path.join(working_dir, "output", name), "wb") as fh:
                    fh.write(data)
            return "ok"

        @tool
        async def danger() -> str:
            """Needs approval."""
            self.ran_danger += 1
            if self.during_danger is not None:
                await self.during_danger()
            return "ran"

        graph = build_graph(
            model=self.model, tools=[make_file, danger], checkpointer=self.checkpointer,
            middleware=[HumanInTheLoopMiddleware(
                interrupt_on={"danger": {"allowed_decisions": ["approve", "edit", "reject"]}},
            )],
        )
        return graph, None


HITL = SimpleNamespace(approval_timeout_seconds=600)


@pytest.fixture
def agent(db, fake_agent):
    fake_agent.has_memory = True
    fake_agent.enable_code_interpreter = True
    db.flush()
    return fake_agent


@pytest.fixture
def caller(fake_user, fake_app):
    return {"user_id": fake_user.user_id, "app_id": fake_app.app_id}


@pytest.fixture
def run_world():
    """Patch the model, the sandbox factory and the middleware lookup around one scripted world."""
    patches = []

    def start(replies, remote=True) -> World:
        world = World(replies, remote)
        for item in (
            patch("tools.agentTools.create_agent", world.create_agent),
            patch("services.agent_streaming_service.create_agent", world.create_agent),
            patch("tools.middleware.factory.human_in_the_loop_config", return_value=HITL),
            patch("services.agent_streaming_service.human_in_the_loop_config", return_value=HITL),
            patch("tools.sandbox.factory.resolve_provider_and_service_id", return_value=(world.provider, None)),
            patch("services.agent_execution_service.record_agent_execution"),
            patch("services.agent_streaming_service.record_agent_execution"),
        ):
            item.start()
            patches.append(item)
        return world

    yield start
    for item in reversed(patches):
        item.stop()
    for key in list(sandbox_session_service._sessions):
        sandbox_session_service.evict(key)
    execution._pause_deliveries.clear()


async def registered(agent, caller, conversation_id) -> list[str]:
    files = await FileManagementService().list_attached_files(agent.agent_id, caller, str(conversation_id))
    return sorted(f["filename"] for f in files)


async def sync_turn(db, agent, caller, channel=ApprovalChannel.PLAYGROUND):
    return await AgentExecutionService().execute_agent_chat_with_file_refs(
        agent_id=agent.agent_id, message="go", user_context=dict(caller), db=db, channel=channel,
    )


def approve(db, caller, approval_id):
    approval = db.get(HITLApproval, approval_id)
    return approvals.prepare_resume(
        db, approval_id,
        [ApprovalDecisionSchema(action_id=a["action_id"], type="approve") for a in approval.actions],
        approvals.Requester.from_user_context(caller),
    )


async def events_of(stream) -> list[dict]:
    return [json.loads(chunk.removeprefix("data: ")) async for chunk in stream]


def names(files) -> list[str]:
    return sorted(f["filename"] for f in files)


REPLIES = (
    call("make_file", "c1", name="before.txt"),
    call("danger", "c2"),
    call("make_file", "c3", name="after.txt"),
    AIMessage(content="done"),
)


@pytest.mark.parametrize("remote", [True, False], ids=["remote", "shared-disk"])
async def test_sync_generate_pause_approve_delivers_each_file_once(db, agent, caller, run_world, remote):
    world = run_world(REPLIES, remote=remote)

    paused = await sync_turn(db, agent, caller)
    conv_id = paused["conversation_id"]

    assert paused["status"] == "requires_approval" and paused["response"] == ""
    assert names(paused["files_data"]) == ["before.txt"]
    assert await registered(agent, caller, conv_id) == ["before.txt"]

    done = await AgentExecutionService().resume_approval(
        db, approve(db, caller, paused["pending_approval"].approval_id), dict(caller), ApprovalChannel.PLAYGROUND,
    )

    assert done["status"] == "completed" and world.ran_danger == 1
    assert names(done["files_data"]) == ["after.txt"]
    assert "before.txt" not in done["response"] and "after.txt" in done["response"]
    assert await registered(agent, caller, conv_id) == ["after.txt", "before.txt"]


@pytest.mark.parametrize("remote", [True, False], ids=["remote", "shared-disk"])
async def test_streaming_generate_pause_approve_delivers_each_file_once(db, agent, caller, run_world, remote):
    world = run_world(REPLIES, remote=remote)
    service = AgentStreamingService(db)

    events = await events_of(service.stream_agent_chat(
        agent_id=agent.agent_id, message="go", user_context=dict(caller), db=db,
    ))

    done = events[-1]["data"]
    conv_id = done["conversation_id"]
    assert done["status"] == "requires_approval" and done["response"] == ""
    assert names(done["files"]) == ["before.txt"]
    assert [e["type"] for e in events][-2:] == ["hitl_interrupt", "done"]

    events = await events_of(service.stream_agent_chat(
        agent_id=agent.agent_id, message="", user_context=dict(caller), db=db, conversation_id=conv_id,
        resume=approve(db, caller, done["approval_id"]),
    ))

    assert events[-1]["data"]["status"] == "completed" and world.ran_danger == 1
    assert names(events[-1]["data"]["files"]) == ["after.txt"]
    assert await registered(agent, caller, conv_id) == ["after.txt", "before.txt"]


@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_a_resume_that_pauses_again_delivers_what_it_produced(db, agent, caller, run_world, streaming):
    run_world((
        call("make_file", "c1", name="one.txt"), call("danger", "c2"),
        call("make_file", "c3", name="two.txt"), call("danger", "c4"),
        AIMessage(content="done"),
    ))
    execution = AgentExecutionService()

    first = await sync_turn(db, agent, caller)
    conv_id = first["conversation_id"]
    resume = approve(db, caller, first["pending_approval"].approval_id)
    if streaming:
        events = await events_of(AgentStreamingService(db).stream_agent_chat(
            agent_id=agent.agent_id, message="", user_context=dict(caller), db=db, conversation_id=conv_id,
            resume=resume,
        ))
        files, approval_id = events[-1]["data"]["files"], events[-1]["data"]["approval_id"]
    else:
        second = await execution.resume_approval(db, resume, dict(caller), ApprovalChannel.PLAYGROUND)
        files, approval_id = second["files_data"], second["pending_approval"].approval_id

    assert names(files) == ["two.txt"]
    done = await execution.resume_approval(
        db, approve(db, caller, approval_id), dict(caller), ApprovalChannel.PLAYGROUND,
    )
    assert done["files_data"] == []
    assert await registered(agent, caller, conv_id) == ["one.txt", "two.txt"]


def only_approval(db, agent) -> HITLApproval:
    return db.query(HITLApproval).filter(HITLApproval.agent_id == agent.agent_id).one()


@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_a_pause_rejected_on_the_spot_delivers_files_from_before_and_after(db, agent, caller, run_world, streaming):
    world = run_world(REPLIES)

    if streaming:
        events = await events_of(AgentStreamingService(db).stream_agent_chat(
            agent_id=agent.agent_id, message="go", user_context=dict(caller), db=db, channel=ApprovalChannel.MCP,
        ))
        assert events[-1]["type"] == "error"
    else:
        with pytest.raises(HTTPException) as refused:
            await sync_turn(db, agent, caller, channel=ApprovalChannel.MCP)
        assert refused.value.status_code == 409

    approval = only_approval(db, agent)
    assert approval.status == ApprovalStatus.CANCELLED.value and world.ran_danger == 0
    # "after.txt" is written while the agent answers the rejection.
    assert await registered(agent, caller, approval.conversation_id) == ["after.txt", "before.txt"]


@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_a_failing_delivery_still_records_the_approval(db, agent, caller, run_world, streaming):
    run_world(REPLIES)
    broken = AsyncMock(side_effect=OSError("disk full"))

    with patch.object(AgentExecutionService, "_register_new_outputs", broken):
        if streaming:
            events = await events_of(AgentStreamingService(db).stream_agent_chat(
                agent_id=agent.agent_id, message="go", user_context=dict(caller), db=db,
            ))
            done = events[-1]["data"]
            status, files, extras = done["status"], done["files"], done
        else:
            paused = await sync_turn(db, agent, caller)
            status, files, extras = paused["status"], paused["files_data"], paused["metadata"]

    broken.assert_awaited_once()
    assert status == "requires_approval" and files == []
    assert extras["outputs_skipped"] == 1
    assert only_approval(db, agent).status == ApprovalStatus.PENDING.value


def held_delivery(release: asyncio.Event):
    """The first delivery (the one at the pause) does not move any file until ``release`` is set."""
    real = AgentExecutionService._pull_outputs
    calls = []

    async def pull(service, ctx):
        calls.append(ctx)
        if len(calls) == 1:
            await release.wait()
        await real(service, ctx)

    return patch.object(AgentExecutionService, "_pull_outputs", pull)


async def deliveries_done():
    async with asyncio.timeout(10):
        while execution._pause_deliveries:
            await asyncio.sleep(0.02)


async def stream(db, agent, caller, message="go", **kwargs):
    return await events_of(AgentStreamingService(db).stream_agent_chat(
        agent_id=agent.agent_id, message=message, user_context=dict(caller), db=db, **kwargs,
    ))


@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_a_resume_waits_for_the_delivery_still_running(db, agent, caller, run_world, streaming):
    world = run_world(REPLIES)
    world.during_danger = deliveries_done  # the resumed turn ends after the pause's files have landed
    release = asyncio.Event()

    with held_delivery(release), patch.object(execution, "PAUSE_RESPONSE_WAIT_S", 0.05):
        if streaming:
            events = await stream(db, agent, caller)
            assert [e["type"] for e in events][-2:] == ["hitl_interrupt", "done"]
            data = events[-1]["data"]
            assert data["files"] == [] and data["files_pending"] is True and "outputs_skipped" not in data
            conv_id, approval_id = data["conversation_id"], data["approval_id"]
        else:
            paused = await sync_turn(db, agent, caller)
            assert paused["files_data"] == [] and paused["metadata"]["files_pending"] is True
            conv_id, approval_id = paused["conversation_id"], paused["pending_approval"].approval_id
        assert await registered(agent, caller, conv_id) == []

        async with asyncio.timeout(3):  # a conversation waiting for approval is refused without waiting
            if streaming:
                refused = await stream(db, agent, caller, conversation_id=conv_id)
                assert refused[-1]["type"] == "error"
            else:
                with pytest.raises(HTTPException) as busy:
                    await AgentExecutionService().execute_agent_chat_with_file_refs(
                        agent_id=agent.agent_id, message="again", user_context=dict(caller), db=db,
                        conversation_id=conv_id,
                    )
                assert busy.value.status_code == 409
        assert execution._pause_deliveries

        resume = approve(db, caller, approval_id)
        asyncio.get_running_loop().call_later(0.5, release.set)
        if streaming:
            events = await stream(db, agent, caller, message="", conversation_id=conv_id, resume=resume)
            files = events[-1]["data"]["files"]
        else:
            done = await AgentExecutionService().resume_approval(db, resume, dict(caller), ApprovalChannel.PLAYGROUND)
            files = done["files_data"]

    assert names(files) == ["after.txt"] and world.ran_danger == 1
    assert await registered(agent, caller, conv_id) == ["after.txt", "before.txt"]


async def fetched(world, agent, conv_id, tmp_path, name):
    """What a later turn of the conversation gets when it fetches ``name``: (status, content)."""
    handle = _LazySandboxHandle(
        session_key=f"conv_{agent.agent_id}_{conv_id}", provider=world.provider, working_dir=str(tmp_path),
    )
    result = await handle.fetch_output_file(name, str(tmp_path))
    if result.status is not FetchStatus.FETCHED:
        return result.status, None
    with open(result.path, "rb") as fh:
        return result.status, fh.read()


async def test_a_file_rewritten_after_the_pause_is_fetched_from_the_sandbox(db, agent, caller, run_world, tmp_path):
    world = run_world((
        call("make_file", "c1", name="r.txt", content="v1"), call("danger", "c2"),
        call("make_file", "c3", name="r.txt", content="v2"), AIMessage(content="done"),
    ))
    paused = await sync_turn(db, agent, caller)
    conv_id = paused["conversation_id"]
    assert await fetched(world, agent, conv_id, tmp_path, "r.txt") == (FetchStatus.FETCHED, b"v1")

    await AgentExecutionService().resume_approval(
        db, approve(db, caller, paused["pending_approval"].approval_id), dict(caller), ApprovalChannel.PLAYGROUND,
    )

    assert await fetched(world, agent, conv_id, tmp_path, "r.txt") == (FetchStatus.FETCHED, b"v2")


async def test_a_sandbox_destroyed_between_pause_and_resume(db, agent, caller, run_world, tmp_path):
    world = run_world(REPLIES)
    paused = await sync_turn(db, agent, caller)
    conv_id = paused["conversation_id"]

    sandbox_session_service.destroy(f"conv_{agent.agent_id}_{conv_id}")
    assert await fetched(world, agent, conv_id, tmp_path, "before.txt") == (FetchStatus.GONE, None)
    done = await AgentExecutionService().resume_approval(
        db, approve(db, caller, paused["pending_approval"].approval_id), dict(caller), ApprovalChannel.PLAYGROUND,
    )

    assert done["status"] == "completed" and names(done["files_data"]) == ["after.txt"]
    assert await registered(agent, caller, conv_id) == ["after.txt", "before.txt"]


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError], ids=["error", "cancelled"])
@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_a_rejection_on_the_spot_that_raises_still_delivers(db, agent, caller, run_world, streaming, error):
    run_world(REPLIES)
    failing = AsyncMock(side_effect=error("boom"))

    with patch.object(AgentExecutionService, "_reject_in_place", failing):
        try:
            if streaming:
                events = await stream(db, agent, caller, channel=ApprovalChannel.MCP)
                assert error is RuntimeError and events[-1]["type"] == "error"
            else:
                await sync_turn(db, agent, caller, channel=ApprovalChannel.MCP)
                pytest.fail("the failed rejection must surface")
        except asyncio.CancelledError:
            assert error is asyncio.CancelledError
        except Exception:  # noqa: BLE001 - however the service reports it
            assert error is RuntimeError and not streaming

    failing.assert_awaited_once()
    await deliveries_done()
    assert await registered(agent, caller, only_approval(db, agent).conversation_id) == ["before.txt"]


@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_files_not_delivered_at_a_pause_are_reported(db, agent, caller, run_world, streaming):
    run_world(REPLIES)

    with patch.object(execution.settings, "SANDBOX_PULL_MAX_FILE_BYTES", 3, create=True):
        if streaming:
            data = (await stream(db, agent, caller))[-1]["data"]
            status, files, extras = data["status"], data["files"], data
        else:
            paused = await sync_turn(db, agent, caller)
            status, files, extras = paused["status"], paused["files_data"], paused["metadata"]

    assert status == "requires_approval" and files == []
    assert extras["outputs_skipped"] == 1 and "files_pending" not in extras


@pytest.mark.parametrize("remote", [True, False], ids=["remote", "shared-disk"])
@pytest.mark.parametrize("streaming", [False, True], ids=["sync", "streaming"])
async def test_a_message_that_expires_the_approval_registers_nothing_twice(db, agent, caller, run_world, streaming,
                                                                           remote):
    """The user lists each file once, including what the inline expiry run wrote (its own registration, under the
    expiry identity, is not visible to them)."""
    run_world((*REPLIES, AIMessage(content="hello")), remote=remote)
    paused = await sync_turn(db, agent, caller)
    conv_id = paused["conversation_id"]
    approval = db.get(HITLApproval, paused["pending_approval"].approval_id)
    approval.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()

    if streaming:
        events = await stream(db, agent, caller, conversation_id=conv_id)
        files = events[-1]["data"]["files"]
    else:
        answer = await AgentExecutionService().execute_agent_chat_with_file_refs(
            agent_id=agent.agent_id, message="again", user_context=dict(caller), db=db, conversation_id=conv_id,
        )
        files = answer["files_data"]

    assert names(files) == ["after.txt"]  # "before.txt" was delivered at the pause
    assert await registered(agent, caller, conv_id) == ["after.txt", "before.txt"]


async def test_a_client_leaving_after_the_interrupt_is_not_recorded_as_an_error(db, agent, caller, run_world):
    run_world(REPLIES)
    release = asyncio.Event()

    with held_delivery(release), \
            patch("services.agent_streaming_service.record_agent_execution") as record:
        stream_ = AgentStreamingService(db).stream_agent_chat(
            agent_id=agent.agent_id, message="go", user_context=dict(caller), db=db,
        )
        async for chunk in stream_:
            if json.loads(chunk.removeprefix("data: "))["type"] == "hitl_interrupt":
                break
        await stream_.aclose()
        release.set()
        await deliveries_done()

    assert "ERROR" not in str(record.call_args_list) and record.called
    assert await registered(agent, caller, only_approval(db, agent).conversation_id) == ["before.txt"]
