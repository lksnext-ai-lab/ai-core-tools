"""``save_file_to_repository`` behind a human approval, through the chat and approval routers (AC-34).

Real routers, turn preparation, ``create_agent``, human-in-the-loop middleware row, approval records, file registry
and save service, on committed rows and guarded storage; only the model and the checkpointer are fakes.

The case that matters is a first message without ``conversation_id``: its upload is removed when the request ends,
also when the run paused for approval, and the approved save still has to find it.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from db.database import SessionLocal
from models.agent import Agent, AgentSilo
from models.api_key import APIKey
from models.app import App
from models.app_collaborator import AppCollaborator, CollaborationRole, CollaborationStatus
from models.conversation import Conversation
from models.hitl_approval import ApprovalStatus, HITLApproval
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.resource import Resource
from services import agent_execution_service as execution
from services import hitl_approval_service as approvals
from services.agent_execution_service import AgentExecutionService
from services.sandbox_session_service import sandbox_session_service
from tests.factories import AgentFactory, AIServiceFactory, build_api_key, configure_factories
from tests.integration import test_repository_deleted_content as content
from tests.integration.test_pause_output_delivery import FakeSandbox

pytestmark = pytest.mark.integration

live = content.live  # committed rows on guarded storage

TOOL = "save_file_to_repository"
RAW_KEY = "save-approval-test-key-0123456789"  # pragma: allowlist secret
DATA = b"a;b\n1;2\n"


class Model(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def call(call_id: str, name: str = TOOL, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


@pytest.fixture
def world(live, monkeypatch):
    """A memory agent with "save files" on, whose saves need approval, and its owner's credentials."""
    monkeypatch.setenv("TMP_BASE_FOLDER", str(live.scratch / "tmp"))
    db = live.db
    configure_factories(db)
    app = db.get(App, live.ids.app)
    agent = AgentFactory(app=app, ai_service=AIServiceFactory(app=app), has_memory=True, name="Writer")
    db.add(AgentSilo(agent_id=agent.agent_id, silo_id=live.silo_id, can_save_files=True))
    middleware = Middleware(
        name="approve saves", app_id=app.app_id, middleware_type=MiddlewareType.HUMAN_IN_THE_LOOP,
        config={"interrupt_on": {TOOL: {"allowed_decisions": ["approve", "edit", "reject"]}}},
    )
    db.add(middleware)
    db.flush()
    db.add(AgentMiddleware(agent_id=agent.agent_id, middleware_id=middleware.middleware_id))
    db.add(AppCollaborator(
        app_id=app.app_id, user_id=live.ids.owner.user_id, role=CollaborationRole.OWNER,
        status=CollaborationStatus.ACCEPTED, invited_by=live.ids.owner.user_id,
    ))
    key = build_api_key(
        RAW_KEY, name="save", app_id=app.app_id, user_id=live.ids.owner.user_id, is_active=True,
        created_at=datetime.now(),
    )
    db.add(key)
    db.commit()
    live.agent_id, live.middleware_id = agent.agent_id, middleware.middleware_id
    live.ai_service_id = agent.service_id
    yield live
    db.rollback()
    db.query(HITLApproval).filter(HITLApproval.agent_id == live.agent_id).delete()
    db.query(Conversation).filter(Conversation.agent_id == live.agent_id).delete()
    db.query(AgentMiddleware).filter(AgentMiddleware.agent_id == live.agent_id).delete()
    db.query(Middleware).filter(Middleware.middleware_id == live.middleware_id).delete()
    db.query(AgentSilo).filter(AgentSilo.agent_id == live.agent_id).delete()
    db.query(Agent).filter(Agent.agent_id == live.agent_id).delete()
    db.query(APIKey).filter(APIKey.app_id == live.ids.app).delete()
    db.query(AppCollaborator).filter(AppCollaborator.app_id == live.ids.app).delete()
    from models.ai_service import AIService

    db.query(AIService).filter(AIService.service_id == live.ai_service_id).delete()
    db.commit()


@pytest.fixture
def model():
    """``model(*replies)`` is what the agent's LLM answers, over the pause and the resumed turn."""
    saver = InMemorySaver()
    patches = []

    def start(*replies):
        fake = Model(messages=iter(replies), disable_streaming=True)
        for item in (
            patch("tools.agentTools.get_llm", return_value=fake),
            patch(
                "services.agent_cache_service.CheckpointerCacheService.get_async_checkpointer",
                AsyncMock(return_value=saver),
            ),
            patch("services.agent_execution_service.record_agent_execution"),
            patch("services.agent_streaming_service.record_agent_execution"),
        ):
            item.start()
            patches.append(item)
        return fake

    def tool_replies() -> list[str]:
        """The tool messages of every thread, as last checkpointed."""
        replies = []
        for thread_id in saver.storage:
            latest = saver.get_tuple({"configurable": {"thread_id": thread_id}})
            replies += [m.content for m in latest.checkpoint["channel_values"]["messages"] if m.type == "tool"]
        return replies

    start.tool_replies = tool_replies
    yield start
    for item in reversed(patches):
        item.stop()


class Api:
    """One of the two chat APIs, with its approval endpoint."""

    def __init__(self, client, world, public: bool):
        self.client, self.public = client, public
        if public:
            self.headers = {"X-API-KEY": RAW_KEY}
            base = f"/public/v1/app/{world.ids.app}"
            self.chat_url = f"{base}/chat/{world.agent_id}/call"
            self.approvals = f"{base}/approvals"
        else:
            from utils.local_auth_tokens import mint_access_token

            owner = world.ids.owner
            token, _ = mint_access_token(owner.user_id, owner.email, owner.name)
            self.headers = {"Authorization": f"Bearer {token}"}
            self.chat_url = f"/internal/apps/{world.ids.app}/agents/{world.agent_id}/chat"
            self.approvals = "/internal/approvals"

    async def first_message(self, stream: bool, files):
        """Send a message without ``conversation_id``; returns ``(approval_id, conversation_id)`` of its pause."""
        url = self.chat_url + ("/stream" if stream else "")
        response = await self.client.post(
            url, data={"message": "save it"}, files=[("files", f) for f in files], headers=self.headers
        )
        assert response.status_code == 200, response.text
        if stream:
            done = events(response)[-1]["data"]
            assert done["status"] == "requires_approval", events(response)
            return done["approval_id"], done["conversation_id"]
        body = response.json()
        pending = body["pending_approval"]
        assert pending, body
        return pending["approval_id"], body["conversation_id"]

    async def decide(self, approval_id: str, decision: str, args=None):
        entry = {"action_id": "c1", "type": decision}
        if args is not None:
            entry["args"] = args
        # The internal API answers an approval by streaming (or by cancelling it).
        url = f"{self.approvals}/{approval_id}/decisions" + ("" if self.public else "/stream")
        response = await self.client.post(url, json={"decisions": [entry]}, headers=self.headers)
        assert response.status_code == 200, response.text
        if not self.public:
            assert events(response)[-1]["type"] == "done", events(response)
        return response


def events(response) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")
    ]


@pytest.fixture
async def client(world):
    from main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as made:
        yield made


def saved(world) -> list[tuple[str, bytes]]:
    with SessionLocal() as db:
        rows = db.query(Resource).filter(Resource.repository_id == world.ids.repository).all()
        names = [row.uri for row in rows]
    return [(name, next(world.own.rglob(name)).read_bytes()) for name in sorted(names)]


def held_files(world) -> list[str]:
    """The uploads kept for a pending approval: each in a folder of its own, never among other files."""
    return [path for path in session_files(world) if "/held/" in path]


def approval_status(approval_id: str) -> str:
    with SessionLocal() as db:
        return db.get(HITLApproval, approval_id).status


def session_files(world) -> list[str]:
    """Every temporary file of the agent's sessions and of the conversation, as relative paths."""
    base = world.scratch / "tmp"
    found = []
    for directory, _, names in os.walk(base):
        for name in names:
            relative = os.path.relpath(os.path.join(directory, name), base)
            if relative.startswith(("ephemeral", "persistent")) and "/.saves/" not in relative:
                found.append(relative)
            elif relative.startswith("conversations") and "/input/" not in relative and "/output/" not in relative:
                found.append(relative)
    return sorted(found)


# The internal sync /chat route cannot ask anyone, so the playground is its streaming route.
MATRIX = pytest.mark.parametrize(
    "public, stream", [(False, True), (True, False), (True, True)],
    ids=["playground-stream", "public-sync", "public-stream"],
)
FILE = ("data.csv", DATA, "text/csv")


@MATRIX
async def test_a_first_message_upload_can_be_saved_after_its_approval(world, model, client, public, stream):
    model(call("c1", file="data.csv"), AIMessage(content="saved"))
    api = Api(client, world, public)

    approval_id, _ = await api.first_message(stream, [FILE])
    assert saved(world) == [], "nothing is saved before the approval"
    assert held_files(world), "the upload is kept while the approval is pending"

    await api.decide(approval_id, "approve")

    assert saved(world) == [("data.csv", DATA)], model.tool_replies()
    assert approval_status(approval_id) == ApprovalStatus.APPROVED.value
    assert session_files(world) == [], "the upload is removed once the approval is answered"


@MATRIX
async def test_a_rejected_save_saves_nothing_and_removes_the_upload(world, model, client, public, stream):
    model(call("c1", file="data.csv"), AIMessage(content="not saved"))
    api = Api(client, world, public)

    approval_id, _ = await api.first_message(stream, [FILE])
    await api.decide(approval_id, "reject")

    assert saved(world) == []
    assert approval_status(approval_id) == ApprovalStatus.REJECTED.value
    assert session_files(world) == []


@MATRIX
async def test_an_expired_save_saves_nothing_and_removes_the_upload(world, model, client, public, stream):
    model(call("c1", file="data.csv"), AIMessage(content="not saved"))
    approval_id, _ = await Api(client, world, public).first_message(stream, [FILE])

    with SessionLocal() as db:
        db.get(HITLApproval, approval_id).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        assert await AgentExecutionService().expire_approval(db, approval_id)

    assert saved(world) == []
    assert approval_status(approval_id) == ApprovalStatus.EXPIRED.value
    assert session_files(world) == []


async def test_edited_arguments_are_checked_again(world, model, client):
    """An approver's extra arguments cannot set what the server sets, and the file is looked for again."""
    model(call("c1", file="data.csv"), AIMessage(content="saved"))
    api = Api(client, world, public=True)
    approval_id, _ = await api.first_message(False, [FILE, ("other.csv", b"other", "text/csv")])

    await api.decide(approval_id, "edit", args={
        "file": "other.csv", "app_id": 999_999, "agent_id": 999_999, "fetched_path": "/etc/passwd",
        "working_dir": "/", "local_copies": "current", "turn_upload_ids": ["x"], "tool_call_id": "forged",
    })

    assert saved(world) == [("other.csv", b"other")], model.tool_replies()
    assert session_files(world) == []


async def test_edited_arguments_with_a_path_are_refused(world, model, client):
    model(call("c1", file="data.csv"), AIMessage(content="refused"))
    api = Api(client, world, public=True)
    approval_id, _ = await api.first_message(False, [FILE])

    await api.decide(approval_id, "edit", args={"file": "../../etc/passwd"})

    assert saved(world) == []
    assert any("never a path or URL" in reply for reply in model.tool_replies())


async def test_cancelling_removes_the_upload(world, model, client):
    model(call("c1", file="data.csv"), AIMessage(content="not saved"))
    api = Api(client, world, public=False)
    approval_id, _ = await api.first_message(True, [FILE])

    response = await client.post(f"{api.approvals}/{approval_id}/cancel", headers=api.headers)

    assert response.status_code == 200, response.text
    assert saved(world) == []
    assert session_files(world) == []


@pytest.mark.parametrize("public, stream", [(False, True), (True, False)], ids=["playground", "public"])
async def test_a_second_pause_of_the_same_turn_still_has_the_uploads(world, model, client, public, stream):
    model(
        call("c1", file="data.csv"), call("c1", file="other.csv"), AIMessage(content="saved both"),
    )
    api = Api(client, world, public)
    approval_id, _ = await api.first_message(stream, [FILE, ("other.csv", b"other", "text/csv")])

    response = await api.decide(approval_id, "approve")

    assert saved(world) == [("data.csv", DATA)]
    assert held_files(world), "the second approval still needs the uploads"
    second = (
        response.json()["pending_approval"]["approval_id"] if public else events(response)[-1]["data"]["approval_id"]
    )
    await api.decide(second, "approve")

    assert saved(world) == [("data.csv", DATA), ("other.csv", b"other")], model.tool_replies()
    assert session_files(world) == []


async def test_changing_the_approval_rules_removes_the_upload(world, model, client):
    model(call("c1", file="data.csv"))
    approval_id, _ = await Api(client, world, public=True).first_message(False, [FILE])

    with SessionLocal() as db:
        assert approvals.cancel_pending_for_agents(db, [world.agent_id], reason="approval_rules_changed") == 1
        db.commit()

    assert approval_status(approval_id) == ApprovalStatus.CANCELLED.value
    assert session_files(world) == []


async def test_a_change_of_rules_that_is_not_committed_keeps_the_upload(world, model, client):
    model(call("c1", file="data.csv"))
    approval_id, _ = await Api(client, world, public=True).first_message(False, [FILE])

    with SessionLocal() as db:
        assert approvals.cancel_pending_for_agents(db, [world.agent_id], reason="approval_rules_changed") == 1
        assert held_files(world), "nothing is removed before the caller commits"
        db.rollback()
        db.commit()

    assert approval_status(approval_id) == ApprovalStatus.PENDING.value
    assert held_files(world)


async def test_releasing_a_savepoint_removes_nothing_until_the_commit(world, model, client):
    model(call("c1", file="data.csv"))
    approval_id, _ = await Api(client, world, public=True).first_message(False, [FILE])

    with SessionLocal() as db:
        savepoint = db.begin_nested()
        with db.begin_nested():  # a savepoint within it, as a caller may open
            assert approvals.cancel_pending_for_agents(db, [world.agent_id], reason="approval_rules_changed") == 1
        savepoint.commit()
        assert held_files(world), "a released savepoint commits nothing"
        db.rollback()
        db.commit()

    assert approval_status(approval_id) == ApprovalStatus.PENDING.value
    assert held_files(world)


async def test_a_session_closed_without_a_commit_forgets_the_removal(world, model, client):
    model(call("c1", file="data.csv"))
    approval_id, _ = await Api(client, world, public=True).first_message(False, [FILE])

    db = SessionLocal()
    assert approvals.cancel_pending_for_agents(db, [world.agent_id], reason="approval_rules_changed") == 1
    db.close()
    assert not db.info.get("hitl_release_held_uploads")
    db.commit()  # the same object, used again
    db.close()

    assert approval_status(approval_id) == ApprovalStatus.PENDING.value
    assert held_files(world)


async def test_a_change_of_rules_leaves_an_approval_being_resolved_alone(world, model, client, monkeypatch):
    model(call("c1", file="data.csv"))
    approval_id, _ = await Api(client, world, public=True).first_message(False, [FILE])
    with SessionLocal() as db:
        db.get(HITLApproval, approval_id).status = ApprovalStatus.DECIDING.value
        db.commit()
    # As when the decision was taken between the listing and the cancellation.
    monkeypatch.setattr(
        approvals.HITLApprovalRepository, "list_open_ids_for_agents", staticmethod(lambda db, ids: [approval_id])
    )

    with SessionLocal() as db:
        assert approvals.cancel_pending_for_agents(db, [world.agent_id], reason="approval_rules_changed") == 0
        db.commit()

    assert approval_status(approval_id) == ApprovalStatus.DECIDING.value
    assert held_files(world)


async def test_deleting_the_conversation_removes_the_upload(world, model, client):
    model(call("c1", file="data.csv"))
    api = Api(client, world, public=False)
    _, conversation_id = await api.first_message(True, [FILE])
    assert held_files(world)

    response = await client.delete(f"/internal/conversations/{conversation_id}", headers=api.headers)

    assert response.status_code == 200, response.text
    assert held_files(world) == []


async def test_a_failed_resume_keeps_the_upload_for_the_next_answer(world, model, client, mocker):
    model(call("c1", file="data.csv"), AIMessage(content="saved"))
    api = Api(client, world, public=True)
    approval_id, _ = await api.first_message(False, [FILE])
    broken = mocker.patch.object(AgentExecutionService, "_execute_agent_async", side_effect=RuntimeError("boom"))

    failed = await client.post(
        f"{api.approvals}/{approval_id}/decisions",
        json={"decisions": [{"action_id": "c1", "type": "approve"}]}, headers=api.headers,
    )
    mocker.stop(broken)

    assert failed.status_code >= 500 and saved(world) == []
    assert approval_status(approval_id) == ApprovalStatus.PENDING.value
    assert held_files(world)
    await api.decide(approval_id, "approve")
    assert saved(world) == [("data.csv", DATA)], model.tool_replies()


async def test_uploads_are_not_kept_for_an_agent_that_cannot_save(world, model, client):
    """Nothing changes for other approvals: the upload still goes with its request."""
    with SessionLocal() as db:
        db.get(AgentSilo, (world.agent_id, world.silo_id)).can_save_files = False
        db.commit()
    # The rule names a tool the agent does not have, so the graph still pauses on the call.
    model(call("c1", file="data.csv"), AIMessage(content="done"))

    await Api(client, world, public=True).first_message(False, [FILE])

    assert session_files(world) == []


async def test_a_channel_that_cannot_ask_saves_nothing(world, model, client):
    model(call("c1", file="data.csv"), AIMessage(content="not saved"))
    api = Api(client, world, public=False)

    response = await client.post(
        api.chat_url, data={"message": "save it"}, files=[("files", FILE)], headers=api.headers
    )

    assert response.status_code == 409, response.text
    assert saved(world) == []
    assert session_files(world) == []


# ----- files of the code interpreter (FR-22) -----


class Interpreter(FakeSandbox):
    """``write <name> <content>`` puts a file in ``output/``; also answers the "is it really absent?" probe."""

    def run_code(self, handle, code, **kwargs):
        if "find . -name" in code:
            name = code.split("-name ", 1)[1].split(" -print", 1)[0].strip("'")
            marker = code.rsplit(" absent )", 1)[0].rsplit(" ", 1)[1]
            return "" if f"output/{name}" in self.files else f"{marker}-absent"
        _, name, data = code.split(" ", 2)
        self.put(handle, name, data.encode())
        return "written"

    def put(self, handle, name: str, data: bytes) -> None:
        if self.requires_file_sync:
            self.files[f"output/{name}"] = data
        else:
            with open(os.path.join(handle.working_dir, "output", name), "wb") as fh:
                fh.write(data)


def run(call_id: str, content: str) -> AIMessage:
    return call(call_id, name="bash_repl", code=f"write report.csv {content}")


@pytest.fixture
def interpreter(world):
    """``interpreter(remote)`` switches the agent's code interpreter on with a fake provider."""
    patches = []

    def start(remote: bool) -> Interpreter:
        provider = Interpreter(remote)
        world.db.get(Agent, world.agent_id).enable_code_interpreter = True
        world.db.commit()
        item = patch(
            "tools.sandbox.factory.resolve_provider_and_service_id", return_value=(provider, None)
        )
        item.start()
        patches.append(item)
        return provider

    yield start
    for item in reversed(patches):
        item.stop()
    for key in list(sandbox_session_service._sessions):
        sandbox_session_service.evict(key)
    execution._pause_deliveries.clear()


PROVIDERS = pytest.mark.parametrize("remote", [True, False], ids=["remote", "shared-disk"])


def stop_asking(world) -> None:
    world.db.query(AgentMiddleware).filter(AgentMiddleware.agent_id == world.agent_id).delete()
    world.db.commit()


async def say(api, conversation_id=None) -> dict:
    data = {"message": "go"} | ({"conversation_id": conversation_id} if conversation_id else {})
    response = await api.client.post(api.chat_url, data=data, headers=api.headers)
    assert response.status_code == 200, response.text
    return response.json()


@PROVIDERS
async def test_a_file_made_in_the_same_turn_is_saved_and_still_delivered(
    world, model, client, interpreter, remote
):
    interpreter(remote)
    stop_asking(world)
    model(run("r1", "v1"), call("c1", file="output/report.csv"), AIMessage(content="saved"))

    body = await say(Api(client, world, public=True))

    assert saved(world) == [("report.csv", b"v1")], model.tool_replies()
    assert "report.csv" in json.dumps(body), "the user still gets the file"


@PROVIDERS
async def test_a_rewritten_file_is_saved_in_its_new_version(world, model, client, interpreter, remote):
    """v1 was delivered, v2 is written later: "save it" stores v2, before any new delivery."""
    interpreter(remote)
    stop_asking(world)
    model(
        run("r1", "v1"), AIMessage(content="here it is"),
        run("r2", "v2"), call("c1", file="report.csv"), AIMessage(content="saved"),
    )
    api = Api(client, world, public=True)

    first = await say(api)
    await say(api, first["conversation_id"])

    assert saved(world) == [("report.csv", b"v2")], model.tool_replies()


async def test_after_an_approval_the_current_sandbox_version_is_saved(world, model, client, interpreter):
    """The file changes in the sandbox while the approval waits: neither delivered copy is the one to save."""
    provider = interpreter(True)
    model(
        run("r1", "v1"), AIMessage(content="here it is"),
        run("r2", "v2"), call("c1", file="report.csv"), AIMessage(content="saved"),
    )
    api = Api(client, world, public=True)
    first = await say(api)
    paused = await say(api, first["conversation_id"])
    assert saved(world) == []
    provider.files["output/report.csv"] = b"v3"

    await api.decide(paused["pending_approval"]["approval_id"], "approve")

    assert saved(world) == [("report.csv", b"v3")], model.tool_replies()


async def test_a_download_does_not_hide_behind_the_sandboxs_file_of_the_same_name(
    world, model, client, interpreter, mocker
):
    """The sandbox has report.csv; a download of that name gets another one, and that is what gets saved."""
    interpreter(True)
    stop_asking(world)
    response = MagicMock()
    response.is_redirect = False
    response.headers = {"Content-Length": "10"}
    response.iter_content.return_value = [b"downloaded"]
    response.__enter__.return_value = response
    mocker.patch("tools.ai.workspaceTools.validate_url", return_value=None)
    mocker.patch("tools.ai.workspaceTools.requests.get", return_value=response)
    model(
        run("r1", "v1"),
        call("d1", name="download_url_to_workspace", url="https://example.com/r", filename="report.csv"),
        call("c1", file="report-2.csv"), AIMessage(content="saved"),
    )

    await say(Api(client, world, public=True))

    assert saved(world) == [("report-2.csv", b"downloaded")], model.tool_replies()
