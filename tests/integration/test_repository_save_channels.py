"""``save_file_to_repository`` through the entry point of every channel that runs an agent (FR-15, FR-16, FR-20).

Real routes (and the body of the scheduled workflow), turn preparation, ``create_agent``, file registry and save
service, on committed rows and guarded storage. Only the model, the checkpointer, the embeddings and the HTTP
download are fakes. A channel that takes attachments saves an upload; the others save a file the agent downloads
into ``output/`` during the turn.

The input channel (Teams bot) has no code in this branch yet, so it has no test here. The approval flows of the
playground and the public API are in ``test_repository_save_approval.py``.
"""

import base64
import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from db.database import SessionLocal
from langchain_core.messages import AIMessage
from models.a2a_context_link import A2AContextLink
from models.agent import Agent, AgentSilo, MarketplaceVisibility
from models.conversation import Conversation
from models.folder import Folder
from models.hitl_approval import ApprovalStatus, HITLApproval
from models.mcp_server import MCPServer, MCPServerAgent
from models.resource import Resource
from models.scheduled_task import ScheduledTask, ScheduledTaskRun
from scheduling import periodic_agent_task
from services import bulkheads
from services.a2a_server.executor import MattinAgentExecutor
from services.a2a_server.identity import owner_prefix
from services.a2a_server.runtime import build_a2a_runtime, close_runtime, set_runtime
from services.a2a_server.sdk_models import get_sdk_models
from services.file_management_service import FileManagementService

from tests.integration import test_repository_deleted_content as content
from tests.integration import test_repository_save_approval as approval

pytestmark = pytest.mark.integration

live = content.live  # committed rows on guarded storage
world = approval.world  # a memory agent with "save files" on, whose saves need approval, and its credentials
model = approval.model
client = approval.client

TOOL = approval.TOOL
DOWNLOAD = "download_url_to_workspace"
NAME, DATA = "data.csv", approval.DATA

# Channels that take attachments; MCP and scheduled tasks have no way to send a file.
UPLOADING = ("playground-sync", "playground-stream", "public-sync", "public-stream", "a2a", "marketplace")
CHANNELS = (*UPLOADING, "openai-sync", "openai-stream", "mcp", "scheduled-task")
# MCP starts a new conversation on every call, and the OpenAI-compatible API takes only agents without memory.
WITH_CONVERSATIONS = (*UPLOADING, "scheduled-task")


# ----- the channels -----


class Channel:
    """One way into the agent. ``say`` returns ``(ok, text)``: whether the channel answered normally, and what."""

    def __init__(self, name, client, world):
        self.name, self.client, self.world = name, client, world
        self.conversation = None  # the conversation id, or the A2A context id
        public = approval.Api(client, world, public=True)
        internal = approval.Api(client, world, public=False)
        self.key_headers, self.user_headers = public.headers, internal.headers
        self.chat_url = (public if name.startswith("public") else internal).chat_url

    def forget(self):
        """The next ``say`` starts another conversation."""
        self.conversation = None

    async def say(self, *files) -> tuple[bool, str]:
        if self.name.startswith(("playground", "public")):
            headers = self.key_headers if self.name.startswith("public") else self.user_headers
            ok, text = await self._chat(self.chat_url, headers, files, stream=self.name.endswith("stream"))
        else:
            ok, text = await getattr(self, "_" + self.name.replace("-", "_"))(files)
        return ok, text.split("\n\n[📎")[0]  # without the links to the files the turn produced

    async def _chat(self, url, headers, files, *, stream):
        data = {"message": "go"} | ({"conversation_id": str(self.conversation)} if self.conversation else {})
        response = await self.client.post(
            url + ("/stream" if stream else ""), data=data, headers=headers,
            files=[("files", (name, body, "application/octet-stream")) for name, body in files] or None,
        )
        if response.status_code != 200:
            return False, response.text
        if stream:
            last = approval.events(response)[-1]
            if last["type"] != "done":
                return False, json.dumps(last)
            body = last["data"]
        else:
            body = response.json()
        self.conversation = body["conversation_id"]
        return True, body["response"]

    async def _marketplace(self, files):
        base = "/internal/marketplace"
        if self.conversation is None:
            created = await self.client.post(
                f"{base}/agents/{self.world.agent_id}/conversations", headers=self.user_headers
            )
            assert created.status_code in (200, 201), created.text
            self.conversation = created.json()["conversation_id"]
        return await self._chat(
            f"{base}/conversations/{self.conversation}/chat", self.user_headers, files, stream=False
        )

    async def openai_completion(self, files, *, stream: bool):
        parts = [{"type": "text", "text": "go"}] + [
            {"type": "file", "file": {"filename": name, "file_data": base64.b64encode(body).decode()}}
            for name, body in files
        ]
        return await self.client.post(
            f"/public/v1/app/{self.world.ids.app}/openai/v1/chat/completions",
            json={
                "model": str(self.world.agent_id), "messages": [{"role": "user", "content": parts}],
                "stream": stream,
            },
            headers={"Authorization": f"Bearer {approval.RAW_KEY}"},
        )

    async def _openai_sync(self, files):
        response = await self.openai_completion(files, stream=False)
        if response.status_code != 200:
            return False, response.text
        return True, response.json()["choices"][0]["message"]["content"].removesuffix(f"\n\n{NAME}")

    async def _openai_stream(self, files):
        response = await self.openai_completion(files, stream=True)
        if response.status_code != 200:
            return False, response.text
        lines = [line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")]
        assert lines[-1] == "[DONE]", response.text
        text = "".join(json.loads(line)["choices"][0]["delta"].get("content", "") for line in lines[:-1])
        return "[Error:" not in text, text

    async def _mcp(self, files):
        response = await self.client.post(
            f"/mcp/v1/id/{self.world.ids.app}/{self.mcp_server_id}", headers=self.key_headers,
            json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "writer", "arguments": {"message": "go"}},
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        if "error" in body:
            return False, body["error"]["message"]
        return not body["result"]["isError"], body["result"]["content"][0]["text"]

    async def _a2a(self, files):
        message = {
            "messageId": f"m-{datetime.now(UTC).timestamp()}", "role": "ROLE_USER",
            "parts": [{"text": "go"}] + [
                {"raw": base64.b64encode(body).decode(), "filename": name, "mediaType": "text/csv"}
                for name, body in files
            ],
        }
        if self.conversation:
            message["contextId"] = self.conversation
        response = await self.client.post(
            f"/a2a/v1/apps/{self.slug}/agents/{self.world.agent_id}",
            json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": message}},
            headers=self.key_headers | {"A2A-Version": "1.0"},
        )
        assert response.status_code == 200, response.text
        task = response.json()["result"]["task"]
        self.conversation = task["contextId"]
        state = task["status"]["state"]
        if state != "TASK_STATE_COMPLETED":
            return False, json.dumps(task["status"])
        return True, "".join(p.get("text", "") for a in task["artifacts"] for p in a["parts"])

    async def _scheduled_task(self, files):
        """The body of the DBOS workflow: the run, its conversation and the agent step."""
        result = await periodic_agent_task._run_scheduled_task(datetime.now(UTC), self.task_id)
        with SessionLocal() as db:
            run = (
                db.query(ScheduledTaskRun).filter(ScheduledTaskRun.scheduled_task_id == self.task_id)
                .order_by(ScheduledTaskRun.id.desc()).first()
            )
            assert (run.status, run.output_text) == ("succeeded", result["response"]), run.error_summary
            self.conversation = run.conversation_id
        return True, result["response"]


@pytest.fixture
async def channel(client, world):
    """``await channel(name)`` sets up what the channel needs and returns it; everything is removed afterwards."""
    runtime = False

    async def open_channel(name) -> Channel:
        nonlocal runtime
        made = Channel(name, client, world)
        db = world.db
        agent = db.get(Agent, world.agent_id)
        if name == "marketplace":
            agent.marketplace_visibility = MarketplaceVisibility.PRIVATE
        elif name.startswith("openai"):
            agent.has_memory = False
            agent.app.enable_openai_api = True
        elif name == "mcp":
            agent.is_tool = True
            server = MCPServer(name="save", slug="save", app_id=world.ids.app, is_active=True)
            server.agent_associations = [MCPServerAgent(agent_id=world.agent_id)]
            db.add(server)
        elif name == "a2a":
            agent.a2a_enabled, agent.a2a_card_visibility = True, "api_key"
            agent.app.slug = made.slug = f"save-channels-{world.ids.app}"
        elif name == "scheduled-task":
            task = ScheduledTask(
                name="save", app_id=world.ids.app, agent_id=world.agent_id, created_by=world.ids.owner.user_id,
                orchestrator_schedule_name=f"save-channels-{world.agent_id}", cron_expression="0 0 * * *",
                input={"message": "go"}, conversation_mode="continuous",
            )
            db.add(task)
        db.commit()
        if name == "mcp":
            made.mcp_server_id = server.server_id
        elif name == "scheduled-task":
            made.task_id = task.id
        elif name == "a2a":
            set_runtime(build_a2a_runtime(MattinAgentExecutor()))  # as the application's lifespan does
            runtime = True
        return made

    yield open_channel

    if runtime:
        await close_runtime()
    with SessionLocal() as db:
        sdk = get_sdk_models()
        for table in (sdk.version, sdk.event, sdk.task):
            db.query(table).filter(table.owner.like(f"{owner_prefix(world.ids.app)}%")).delete(
                synchronize_session=False
            )
        db.query(A2AContextLink).filter(A2AContextLink.agent_id == world.agent_id).delete()
        tasks = db.query(ScheduledTask).filter(ScheduledTask.app_id == world.ids.app)
        for task in tasks:
            task.persistent_conversation_id = None
        db.flush()
        db.query(ScheduledTaskRun).filter(ScheduledTaskRun.scheduled_task_id.in_([t.id for t in tasks])).delete()
        db.query(Conversation).filter(Conversation.agent_id == world.agent_id).delete()
        tasks.delete()
        db.query(MCPServerAgent).filter(MCPServerAgent.agent_id == world.agent_id).delete()
        db.query(MCPServer).filter(MCPServer.app_id == world.ids.app).delete()
        db.commit()


@pytest.fixture(autouse=True)
def no_slot_left_taken():
    yield
    assert (bulkheads.UPLOADS.in_use, bulkheads.UPLOADS.waiting, bulkheads.INDEXING.in_use) == (0, 0, 0)


@pytest.fixture
def downloads(mocker):
    """``download_url_to_workspace`` gets ``DATA`` from any URL."""
    response = MagicMock()
    response.is_redirect = False
    response.headers = {"Content-Length": str(len(DATA))}
    response.iter_content.return_value = [DATA]
    response.__enter__.return_value = response
    mocker.patch("tools.ai.workspaceTools.validate_url", return_value=None)
    mocker.patch("tools.ai.workspaceTools.requests.get", return_value=response)


@pytest.fixture
def offered(mocker):
    """``offered()``: the names of the tools the model was given, in any of its calls."""
    spy = mocker.spy(approval.Model, "bind_tools")

    def names() -> set[str]:
        return {tool.name for call in spy.call_args_list for tool in call.args[1]}

    return names


def download(call_id: str, filename: str = NAME) -> AIMessage:
    return approval.call(call_id, name=DOWNLOAD, url="https://example.com/file", filename=filename)


def save(call_id: str, file: str = NAME) -> AIMessage:
    return approval.call(call_id, file=file)


def answer(text: str = "done") -> AIMessage:
    return AIMessage(content=text)


def one_turn(name: str) -> tuple[list[AIMessage], list[tuple[str, bytes]]]:
    """The model's replies and the attachments of a turn that saves ``data.csv``."""
    if name in UPLOADING:
        return [save("c1"), answer()], [(NAME, DATA)]
    return [download("d1"), save("c1"), answer()], []


def set_saving(world, value: bool) -> None:
    world.db.get(AgentSilo, (world.agent_id, world.silo_id)).can_save_files = value
    world.db.commit()


def agent_output(world) -> dict[str, bytes]:
    """The files on disk under ``agent-output/``, each of which must have its row in the agent's folder."""
    root = world.own / "agent-output"
    found = {p.relative_to(world.own).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with SessionLocal() as db:
        rows = db.query(Resource).filter(Resource.repository_id == world.ids.repository).all()
        paths = {
            f"agent-output/{db.get(Folder, row.folder_id).name}/{row.uri}" for row in rows if row.folder_id
        }
        assert len(rows) == len(paths) and paths == set(found), (rows, found)
    return found


def in_agent_folder(world, **files: bytes) -> dict[str, bytes]:
    return {f"agent-output/{world.agent_id}-Writer/{name}.csv": body for name, body in files.items()}


# ----- offered, and saves -----


@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
@pytest.mark.parametrize("name", CHANNELS)
async def test_the_channel_saves_only_with_the_setting_on(
    world, model, channel, downloads, offered, name, enabled
):
    approval.stop_asking(world)
    set_saving(world, enabled)
    replies, files = one_turn(name)
    model(*replies)
    made = await channel(name)

    assert await made.say(*files) == (True, "done")

    assert DOWNLOAD in offered(), "the model was given this turn's tools"
    assert (TOOL in offered()) is enabled
    assert agent_output(world) == (in_agent_folder(world, data=DATA) if enabled else {}), model.tool_replies()


@pytest.mark.parametrize("name", WITH_CONVERSATIONS)
async def test_a_file_generated_in_one_turn_is_saved_in_the_next(world, model, channel, downloads, name):
    approval.stop_asking(world)
    model(download("d1"), answer("ready"), save("c1"), answer())
    made = await channel(name)

    assert await made.say() == (True, "ready")
    first_conversation = made.conversation
    assert agent_output(world) == {}
    assert await made.say() == (True, "done")

    assert made.conversation == first_conversation
    assert agent_output(world) == in_agent_folder(world, data=DATA), model.tool_replies()


@pytest.mark.parametrize("name", ["playground-sync", "public-sync", "a2a"])
async def test_files_of_another_conversation_cannot_be_saved(world, model, channel, downloads, name):
    approval.stop_asking(world)
    model(
        download("d1"), answer("ready"), answer("received"),
        save("c1"), save("c2", "mine.csv"), answer("refused"),
        save("c3"), save("c4", "mine.csv"), answer(),
    )
    made = await channel(name)
    assert await made.say() == (True, "ready")
    # The upload goes in a later message: one sent with the message that opens a conversation is not kept.
    assert await made.say(("mine.csv", b"mine")) == (True, "received")
    owner = made.conversation

    made.forget()
    assert await made.say() == (True, "refused")

    assert made.conversation != owner
    refusals = [reply for reply in model.tool_replies() if "No file with that name or id" in reply]
    assert len(refusals) == 2, model.tool_replies()
    assert agent_output(world) == {}
    # The positive control: the same names are saved from the conversation that has them.
    made.conversation = owner
    assert await made.say() == (True, "done")
    assert agent_output(world) == in_agent_folder(world, data=DATA, mine=b"mine"), model.tool_replies()


# ----- approval where nobody can answer -----
# The OpenAI-compatible API takes only agents without memory, and those cannot have approval rules.


@pytest.mark.parametrize("name, ok, says", [
    ("mcp", False, "this channel cannot provide"),
    ("a2a", False, "TASK_STATE_FAILED"),
    ("scheduled-task", True, "this channel cannot provide"),
])
async def test_a_channel_with_nobody_to_ask_saves_nothing(world, model, channel, downloads, name, ok, says):
    replies, files = one_turn(name)
    model(*replies)
    made = await channel(name)

    answered, text = await made.say(*files)

    assert (answered, says in text) == (ok, True), text
    with SessionLocal() as db:
        approvals = db.query(HITLApproval).filter(HITLApproval.agent_id == world.agent_id).all()
        assert [(row.status, row.resolution_reason) for row in approvals] == [
            (ApprovalStatus.CANCELLED.value, "channel_not_interactive")
        ], "the save paused, and was refused on the spot"
    assert agent_output(world) == {}


# ----- found afterwards -----


def docx(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buffer.getvalue()


async def test_a_saved_docx_is_listed_downloaded_and_found_by_search(world, model, channel):
    approval.stop_asking(world)
    model(save("c1", "contract.docx"), answer())
    made = await channel("public-sync")
    data = docx("words of the signed contract")
    assert content.search(world) == []

    assert await made.say(("contract.docx", data)) == (True, "done")

    resources = f"/public/v1/app/{world.ids.app}/resources/{world.ids.repository}"
    listed = (await made.client.get(resources, headers=made.key_headers)).json()["resources"]
    assert [(r["uri"], r["status"]) for r in listed] == [("contract.docx", "indexed")], model.tool_replies()
    downloaded = await made.client.get(f"{resources}/{listed[0]['resource_id']}/download", headers=made.key_headers)
    assert (downloaded.status_code, downloaded.content) == (200, data)
    assert content.search(world) == ["words of the signed contract"]


# ----- not in the App Chat -----


async def test_the_app_chat_does_not_offer_it_with_the_same_silo(world, model, client, downloads, offered):
    approval.stop_asking(world)
    model(download("d1"), save("c1"), answer())
    headers = approval.Api(client, world, public=False).headers
    try:
        response = await client.post(
            f"/internal/apps/{world.ids.app}/chat/messages", headers=headers,
            data={
                "message": "save it",
                "selection": json.dumps({"ai_service_id": world.ai_service_id, "silo_id": world.silo_id}),
            },
        )

        assert response.status_code == 200, response.text
        assert response.json()["response"].startswith("done")
        assert response.json()["turn"]["silo_id"] == world.silo_id
        assert DOWNLOAD in offered() and TOOL not in offered(), offered()
        assert agent_output(world) == {}
    finally:
        # The hidden agent of the App and its conversation are not removed by the other fixtures.
        with SessionLocal() as db:
            hidden = db.query(Agent).filter(Agent.app_id == world.ids.app, Agent.kind == "internal_chat").all()
            for agent in hidden:
                db.query(Conversation).filter(Conversation.agent_id == agent.agent_id).delete()
                db.delete(agent)
            db.commit()


# ----- the OpenAI-compatible API -----


async def test_without_streaming_the_openai_compatible_api_names_the_files_it_made(world, model, channel, downloads):
    approval.stop_asking(world)
    link = "[plan](file://server/plan.pdf)"  # the model's own, left as it is
    model(download("d1"), answer(link))
    made = await channel("openai-sync")

    response = await made.openai_completion((), stream=False)

    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == f"{link}\n\n{NAME}"


@pytest.mark.parametrize("name", ["openai-sync", "openai-stream"])
async def test_a_file_sent_through_the_openai_compatible_api_is_saved_and_not_kept(world, model, channel, name):
    approval.stop_asking(world)
    model(save("c1"), answer())
    made = await channel(name)

    assert await made.say((NAME, DATA)) == (True, "done")

    assert agent_output(world) == in_agent_folder(world, data=DATA)
    session = Path(FileManagementService().tmp_base_folder) / "ephemeral"
    assert [p for p in session.rglob("*") if p.is_file() and f"agent_{world.agent_id}_" in str(p)] == []
