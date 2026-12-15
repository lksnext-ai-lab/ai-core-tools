"""Shared in-process SDK remote for the A2A client integration tests (steps 006 and 019).

``Remote`` is a real a2a-sdk server (``DefaultRequestHandlerV2`` + ``InMemoryTaskStore`` + the JSON-RPC routes)
driven by a scripted ``AgentExecutor``. Nothing about the SDK is mocked. Tests reach it through
``httpx.ASGITransport`` or, when a stream must be observed incrementally, through a real loopback socket
(``serve``) with a plain (unpinned) client, so the production SSRF transport is never involved here.
"""

from __future__ import annotations

import asyncio
import contextlib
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
from google.protobuf.json_format import MessageToDict
from services.a2a_client.sdk_adapter import A2ASdkAdapter, parse_card
from services.a2a_client.types import (
    A2AConnectionSpec,
    ConnectionAuth,
)
from starlette.applications import Starlette
from utils.a2a_client_config import get_a2a_client_config

from tests.integration.a2a_client._e2e_support import e2e  # noqa: F401  (fixture for the e2e module)
from tests.integration.a2a_server.conftest import (  # noqa: F401  (fixtures the e2e fixture builds on)
    a2a_committed_world,
    a2a_sdk_tables,
)

BASE = "http://remote.test"
RPC_URL = f"{BASE}/rpc"

# ------------------------------------------------------------------ server side


class ScriptedExecutor(AgentExecutor):
    """Behaviour chosen by the first word of the user's text."""

    def __init__(self) -> None:
        self.received: list[pb.Message] = []
        # (task_id, context_id) the server assigned to every message it received, in order.
        self.seen: list[tuple[str, str]] = []
        self.cancelled = asyncio.Event()
        # Parts emitted by the ``parts`` / ``askfiles`` commands (set by the test).
        self.parts: list[pb.Part] = []

    async def execute(self, context, event_queue) -> None:
        message = context.message
        self.received.append(message)
        self.seen.append((context.task_id, context.context_id))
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
        elif command == "parts":
            await up.add_artifact(
                [pb.Part(text="done"), *self.parts], artifact_id="parts"
            )
            await up.complete()
        elif (
            command == "askfiles"
        ):  # files delivered as an artifact together with the question
            await up.add_artifact(list(self.parts), artifact_id="partial")
            await up.requires_input(up.new_agent_message([pb.Part(text="which one?")]))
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


def server_card(*, version: str = "1.0", extended: bool = False) -> pb.AgentCard:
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
        card = server_card(extended=extended)
        extended_card = server_card(extended=True)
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
        self.queries: list[str] = []
        # When set, every HTTP request is answered with this (status, body) instead of the SDK app.
        self.fault: tuple[int, bytes] | None = None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
            self.requests.append((scope["path"], headers))
            self.queries.append(scope.get("query_string", b"").decode())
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

    def http_factory(self, *, real_socket: bool = False):
        """Per-call client factory. ``real_socket``: plain TCP client. ``httpx.ASGITransport`` buffers whole
        bodies, so a stream that must be observed incrementally (task id before completion) needs a real server."""
        remote = self

        class _Factory:
            def create(self, spec, *, timeout_s):
                transport = None if real_socket else httpx.ASGITransport(app=remote)
                return httpx.AsyncClient(
                    transport=transport,
                    timeout=httpx.Timeout(timeout_s),
                    trust_env=False,
                )

        return _Factory()

    def adapter(self, *, real_socket: bool = False, cfg=None) -> A2ASdkAdapter:
        return A2ASdkAdapter(
            self.http_factory(real_socket=real_socket), cfg or get_a2a_client_config()
        )

    async def task(self, task_id: str) -> pb.Task:
        return await self.handler.on_get_task(
            pb.GetTaskRequest(id=task_id), ServerCallContext()
        )


@asynccontextmanager
async def serve(remote: Remote):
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
        # Never mask the test's own failure; cancellation is not swallowed (it is a BaseException) and
        # wait_for already cancels the server task on timeout.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=10)


def make_spec(
    *, streaming=True, extended=False, auth=None, version="1.0", base=BASE
) -> A2AConnectionSpec:
    card = MessageToDict(server_card(version=version, extended=extended))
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
