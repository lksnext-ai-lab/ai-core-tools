"""Behavioural half of the a2a-sdk client contract suite for ``services/a2a_client`` (NFR-10, FR-4, AC-49).

``sdk_adapter.py`` drives the *installed* SDK client against a real in-process SDK server
(``DefaultRequestHandlerV2`` + ``InMemoryTaskStore`` + the SDK JSON-RPC routes) through
``httpx.ASGITransport``: nothing about the SDK is mocked. No database is needed.

Every assertion message says the contract changed and points at the adapter to review before the
``a2a-sdk`` pin is bumped. The static half lives in
``tests/unit/services/a2a_client/test_sdk_client_contract_static.py``.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.default_request_handler_v2 import (
    DefaultRequestHandlerV2,
)
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import TaskNotFoundError
from google.protobuf.json_format import MessageToDict
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.sdk_adapter import A2ASdkAdapter, parse_card
from services.a2a_client.types import (
    A2AConnectionSpec,
    AuthScheme,
    ConnectionAuth,
    OutgoingFile,
    OutgoingMessage,
    RemoteState,
)
from starlette.applications import Starlette
from utils.a2a_client_config import get_a2a_client_config
from utils.a2a_hops import A2A_HOP_METADATA_KEY

pytestmark = pytest.mark.integration

_MSG = "a2a-sdk client contract changed; review services/a2a_client/sdk_adapter.py before bumping the pin"
BASE = "http://remote.test"
RPC_URL = f"{BASE}/rpc"
CFG = get_a2a_client_config()


# ------------------------------------------------------------------ server side


class ScriptedExecutor(AgentExecutor):
    """Behaviour chosen by the first word of the user's text."""

    def __init__(self) -> None:
        self.received: list[pb.Message] = []
        self.cancelled = asyncio.Event()

    async def execute(self, context, event_queue) -> None:
        message = context.message
        self.received.append(message)
        text = message.parts[0].text if message.parts else ""
        if context.current_task is None:
            await event_queue.enqueue_event(
                pb.Task(
                    id=context.task_id,
                    context_id=context.context_id,
                    status=pb.TaskStatus(state=pb.TASK_STATE_SUBMITTED),
                )
            )
        up = TaskUpdater(event_queue, context.task_id, context.context_id)
        await up.start_work()
        command = text.split(" ", 1)[0]
        if command == "chunks":
            await up.add_artifact([pb.Part(text="hel")], artifact_id="a1")
            await up.add_artifact(
                [pb.Part(text="lo")], artifact_id="a1", append=True, last_chunk=True
            )
            await up.complete()
        elif command == "files":
            await up.add_artifact(
                [
                    pb.Part(text="see files"),
                    pb.Part(
                        raw=b"\x00\x01raw",
                        filename="a.bin",
                        media_type="application/octet-stream",
                    ),
                    pb.Part(
                        url="https://files.example.test/b.txt",
                        filename="b.txt",
                        media_type="text/plain",
                    ),
                ],
                artifact_id="files",
            )
            await up.complete()
        elif command == "fail":
            await up.failed(up.new_agent_message([pb.Part(text="boom")]))
        elif command == "authreq":
            await up.requires_auth(up.new_agent_message([pb.Part(text="login")]))
        elif command == "reject":
            await up.reject(up.new_agent_message([pb.Part(text="no")]))
        elif command == "ask":
            await up.requires_input(up.new_agent_message([pb.Part(text="need more")]))
        elif command == "hang":
            try:
                await asyncio.sleep(60)
            finally:
                self.cancelled.set()
        else:  # continuation or default
            await up.add_artifact([pb.Part(text=f"echo:{text}")], artifact_id="e")
            await up.complete()

    async def cancel(self, context, event_queue) -> None:
        up = TaskUpdater(event_queue, context.task_id, context.context_id)
        await up.cancel()


def _server_card(*, version: str = "1.0", extended: bool = False) -> pb.AgentCard:
    return pb.AgentCard(
        name="Public Card",
        description="d",
        version="1",
        supported_interfaces=[
            pb.AgentInterface(
                url=RPC_URL, protocol_binding="JSONRPC", protocol_version=version
            )
        ],
        capabilities=pb.AgentCapabilities(streaming=True, extended_agent_card=extended),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[pb.AgentSkill(id="s", name="S", description="d", tags=["t"])],
    )


class Remote:
    """The in-process SDK server plus a recorder of the HTTP requests it saw."""

    def __init__(self, *, compat_v03: bool = False, extended: bool = False) -> None:
        self.executor = ScriptedExecutor()
        card = _server_card(extended=extended)
        extended_card = _server_card(extended=True)
        extended_card.name = "Extended Card"
        self.handler = DefaultRequestHandlerV2(
            agent_executor=self.executor,
            task_store=InMemoryTaskStore(),
            agent_card=card,
            extended_agent_card=extended_card if extended else None,
        )
        self.app = Starlette(
            routes=create_jsonrpc_routes(
                self.handler, "/rpc", enable_v0_3_compat=compat_v03
            )
        )
        self.requests: list[tuple[str, dict[str, str]]] = []
        # When set, every HTTP request is answered with this (status, body) instead of the SDK app.
        self.fault: tuple[int, bytes] | None = None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            self.requests.append((scope["path"], headers))
            if self.fault is not None:
                status, body = self.fault
                await send(
                    {
                        "type": "http.response.start",
                        "status": status,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)

    def adapter(self, *, real_socket: bool = False) -> A2ASdkAdapter:
        """``real_socket``: plain TCP client. ``httpx.ASGITransport`` buffers whole bodies, so a
        stream that must be observed incrementally (task id before completion) needs a real server."""
        remote = self

        class _Factory:
            def create(self, spec, *, timeout_s):
                transport = None if real_socket else httpx.ASGITransport(app=remote)
                return httpx.AsyncClient(
                    transport=transport, timeout=httpx.Timeout(timeout_s)
                )

        return A2ASdkAdapter(_Factory(), CFG)

    async def task(self, task_id: str) -> pb.Task:
        return await self.handler.on_get_task(
            pb.GetTaskRequest(id=task_id), ServerCallContext()
        )


@asynccontextmanager
async def _serve(remote: Remote):
    """Serve ``remote`` on an ephemeral 127.0.0.1 port; yields its base URL."""
    server = uvicorn.Server(
        uvicorn.Config(
            remote,
            host="127.0.0.1",
            port=0,
            log_level="error",
            lifespan="off",
            timeout_graceful_shutdown=2,
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=10)
        except BaseException:  # noqa: BLE001 - never mask the test's own failure
            task.cancel()


def _spec(
    *, streaming=True, extended=False, auth=None, version="1.0", base=BASE
) -> A2AConnectionSpec:
    card = MessageToDict(_server_card(version=version, extended=extended))
    card["supportedInterfaces"][0]["url"] = f"{base}/rpc"
    card["capabilities"]["streaming"] = streaming
    info, raw = parse_card(card)
    return A2AConnectionSpec(
        connection_id=1,
        app_id=1,
        name="remote",
        tool_name="remote",
        card_info=info,
        raw_card=raw,
        rpc_url=f"{base}/rpc",
        rpc_binding="JSONRPC",
        rpc_protocol_version=version,
        auth=auth or ConnectionAuth(),
        verified=True,
    )


@pytest.fixture
async def make_remote():
    """Factory of in-process remotes; their handlers (background tasks) are closed at teardown."""
    made: list[Remote] = []

    def build(**kwargs) -> Remote:
        remote = Remote(**kwargs)
        made.append(remote)
        return remote

    yield build
    for remote in made:
        await remote.handler.aclose()


# ------------------------------------------------------------------------ tests


class TestSend:
    @pytest.mark.parametrize("streaming", [True, False])
    async def test_chunked_artifact_is_assembled(self, make_remote, streaming):
        remote = make_remote()
        out = await remote.adapter().send(
            _spec(streaming=streaming), OutgoingMessage(text="chunks"), deadline_s=10
        )
        assert out.error_code is None, _MSG
        assert out.state == RemoteState.COMPLETED, _MSG
        assert "".join(out.texts) == "hello", _MSG
        assert out.task_id and out.context_id, _MSG

    async def test_request_carries_hop_metadata_and_files(self, make_remote):
        remote = make_remote()
        msg = OutgoingMessage(
            text="plain",
            hop=3,
            files=(
                OutgoingFile(name="in.txt", media_type="text/plain", data=b"payload"),
            ),
        )
        await remote.adapter().send(_spec(), msg, deadline_s=10)
        (received,) = remote.executor.received
        assert received.parts[0].text == "plain", _MSG
        file_part = received.parts[1]
        assert file_part.WhichOneof("content") == "raw", _MSG
        assert (bytes(file_part.raw), file_part.filename, file_part.media_type) == (
            b"payload",
            "in.txt",
            "text/plain",
        ), _MSG
        assert received.metadata[A2A_HOP_METADATA_KEY] == 3, _MSG

    @pytest.mark.parametrize("streaming", [True, False])
    async def test_raw_and_url_parts_become_remote_file_parts(
        self, make_remote, streaming
    ):
        remote = make_remote()
        out = await remote.adapter().send(
            _spec(streaming=streaming), OutgoingMessage(text="files"), deadline_s=10
        )
        assert out.state == RemoteState.COMPLETED, _MSG
        assert out.texts == ("see files",), _MSG
        by_name = {f.name: f for f in out.files}
        assert by_name["a.bin"].raw == b"\x00\x01raw", _MSG
        assert by_name["a.bin"].media_type == "application/octet-stream", _MSG
        assert by_name["a.bin"].url is None, _MSG
        assert by_name["b.txt"].url == "https://files.example.test/b.txt", _MSG
        assert by_name["b.txt"].raw is None, _MSG

    @pytest.mark.parametrize("streaming", [True, False])
    async def test_input_required_then_continuation_on_same_task(
        self, make_remote, streaming
    ):
        remote = make_remote()
        adapter = remote.adapter()
        spec = _spec(streaming=streaming)
        first = await adapter.send(spec, OutgoingMessage(text="ask"), deadline_s=10)
        assert first.state == RemoteState.INPUT_REQUIRED, _MSG
        assert first.status_text == "need more", _MSG
        assert first.task_id and first.context_id, _MSG

        second = await adapter.send(
            spec,
            OutgoingMessage(
                text="answer", task_id=first.task_id, context_id=first.context_id
            ),
            deadline_s=10,
        )
        assert second.error_code is None, _MSG
        assert second.state == RemoteState.COMPLETED, _MSG
        assert second.task_id == first.task_id, _MSG
        assert second.context_id == first.context_id, _MSG
        assert second.texts == ("echo:answer",), _MSG

    async def test_timeout_on_streaming_remote_cancels_the_working_task(
        self, make_remote
    ):
        remote = make_remote()
        async with _serve(remote) as base:
            out = await remote.adapter(real_socket=True).send(
                _spec(streaming=True, base=base),
                OutgoingMessage(text="hang"),
                deadline_s=2.5,
            )
        assert out.state == RemoteState.TIMEOUT, _MSG
        assert out.error_code == A2AErrorCode.A2A_TIMEOUT, _MSG
        assert out.task_id, _MSG  # streaming reveals the task id early
        assert out.cancel_attempted is True, _MSG
        task = await remote.task(out.task_id)
        assert task.status.state == pb.TASK_STATE_CANCELED, _MSG
        await asyncio.wait_for(remote.executor.cancelled.wait(), timeout=5)
        assert remote.executor.cancelled.is_set(), _MSG

    async def test_interceptor_headers_reach_the_server(self, make_remote):
        remote = make_remote()
        auth = ConnectionAuth(scheme=AuthScheme.BEARER, token="tok-123")
        await remote.adapter().send(
            _spec(auth=auth), OutgoingMessage(text="chunks"), deadline_s=10
        )
        assert remote.requests, _MSG
        assert all(
            h.get("authorization") == "Bearer tok-123" for _, h in remote.requests
        ), _MSG
        assert all(h.get("a2a-version") == "1.0" for _, h in remote.requests), _MSG

        remote = make_remote()
        api = ConnectionAuth(
            scheme=AuthScheme.API_KEY,
            api_key_location="header",
            api_key_name="X-Api-Key",
            api_key_value="k-1",
        )
        await remote.adapter().send(
            _spec(auth=api, streaming=False),
            OutgoingMessage(text="chunks"),
            deadline_s=10,
        )
        assert all(h.get("x-api-key") == "k-1" for _, h in remote.requests), _MSG

    async def test_v03_remote_works_through_the_compat_transport(self, make_remote):
        remote = make_remote(compat_v03=True)
        for streaming in (True, False):
            spec = _spec(version="0.3.0", streaming=streaming)
            assert spec.rpc_protocol_version == "0.3.0", _MSG
            out = await remote.adapter().send(
                spec, OutgoingMessage(text="chunks"), deadline_s=10
            )
            assert out.error_code is None, _MSG
            assert out.state == RemoteState.COMPLETED, _MSG
            assert "".join(out.texts) == "hello", _MSG
        # The SDK picked its legacy (v0.3) JSON-RPC transport, not the v1.0 one.
        assert {h.get("a2a-version") for _, h in remote.requests} == {"0.3"}, _MSG


class TestProbeAndCard:
    async def test_probe_is_accepted_by_task_not_found(self, make_remote):
        remote = make_remote()
        result = await remote.adapter().probe(_spec())
        assert result.ok is True and result.error_code is None, _MSG
        # The probe must not create anything on the remote.
        assert remote.executor.received == [], _MSG

    async def test_premise_get_task_unknown_id_is_task_not_found(self, make_remote):
        """Premise of the probe: an unknown id makes the SDK server raise TaskNotFoundError."""
        with pytest.raises(TaskNotFoundError):
            await make_remote().task("mattin-probe-unknown")

    async def test_extended_agent_card(self, make_remote):
        remote = make_remote(extended=True)
        info, raw = await remote.adapter().fetch_extended_card(_spec(extended=True))
        assert info.name == "Extended Card", _MSG
        assert raw["name"] == "Extended Card", _MSG
        assert info.skills and info.skills[0].id == "s", _MSG


_FAULTS = {
    "401": (401, b'{"error":"unauthorized"}'),
    "500": (500, b"oops"),
    "malformed": (200, b"this is not json"),
}


class TestErrorMapping:
    """Real SDK client + real wire faults -> stable codes, never an exception."""

    async def test_http_401_maps_to_auth_failed_for_probe_and_send(self, make_remote):
        remote = make_remote()
        remote.fault = _FAULTS["401"]
        adapter = remote.adapter()
        for streaming in (True, False):
            spec = _spec(streaming=streaming)
            probe = await adapter.probe(spec)
            assert probe.ok is False, _MSG
            assert probe.error_code == A2AErrorCode.A2A_AUTH_FAILED, _MSG
            out = await adapter.send(spec, OutgoingMessage(text="x"), deadline_s=10)
            assert out.state == RemoteState.ERROR, _MSG
            assert out.error_code == A2AErrorCode.A2A_AUTH_FAILED, _MSG

    @pytest.mark.parametrize("fault", ["500", "malformed"])
    async def test_server_failure_maps_to_a_code_without_raising(
        self, make_remote, fault
    ):
        remote = make_remote()
        remote.fault = _FAULTS[fault]
        adapter = remote.adapter()
        allowed = {A2AErrorCode.A2A_UNREACHABLE, A2AErrorCode.A2A_PROTOCOL_ERROR}
        for streaming in (True, False):
            spec = _spec(streaming=streaming)
            probe = await adapter.probe(spec)
            assert probe.ok is False and probe.error_code in allowed, _MSG
            out = await adapter.send(spec, OutgoingMessage(text="x"), deadline_s=10)
            assert out.state == RemoteState.ERROR, _MSG
            assert out.error_code in allowed, _MSG

    @pytest.mark.parametrize(
        ("command", "state"),
        [
            ("fail", RemoteState.FAILED),
            ("authreq", RemoteState.AUTH_REQUIRED),
            ("reject", RemoteState.REJECTED),
        ],
    )
    @pytest.mark.parametrize("streaming", [True, False])
    async def test_terminal_and_interrupted_states(
        self, make_remote, command, state, streaming
    ):
        remote = make_remote()
        out = await remote.adapter().send(
            _spec(streaming=streaming), OutgoingMessage(text=command), deadline_s=10
        )
        assert out.error_code is None, _MSG
        assert out.state == state, _MSG
        assert out.task_id, _MSG
