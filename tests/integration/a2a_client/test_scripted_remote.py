"""Scripted-remote integration suite of the A2A client (step_019).

A real a2a-sdk server with a scripted executor (``conftest.Remote``) is driven through the *real* production
stack: ``build_a2a_tools`` -> LangChain tool -> ``RemoteAgentCall`` -> ``A2ASdkAdapter`` -> continuity store
(real test DB, savepoint isolation) -> ``IncomingFileMaterializer``. Only the network edge is replaced:

* continuation / failures / logs: the SDK server through ``httpx.ASGITransport`` (or a loopback socket when a
  stream must be observed incrementally);
* SSRF / allowlist / downloads: the **real pinned transport** (``PinnedHttpClientFactory`` and
  ``ssrf_guard.fetch_bytes``) with ``resolve_host_async`` patched and ``httpcore.AnyIOBackend.connect_tcp``
  replaced by an in-memory fake network (:class:`FakeNet`). No real DNS, no real sockets.

Scenarios are driven at tool level (the layer that turns a model tool call into a remote call); the full local
agent turn is covered by ``test_e2e_mattin_remote.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace

import httpcore
import httpx
import pytest
from a2a.types import a2a_pb2 as pb
from models.a2a_connection import A2AConnectionContext
from models.conversation import Conversation
from services.a2a_client.card_fetcher import CardFetcher
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.continuity import ContinuityStore
from services.a2a_client.errors import A2AClientAppError
from services.a2a_client.factory import build_remote_agent_call
from services.a2a_client.http import PinnedHttpClientFactory, auth_query
from services.a2a_client.incoming_files import IncomingFileMaterializer
from services.a2a_client.outgoing_files import OutgoingFileResolver
from services.a2a_client.remote_call import A2ATurnContext, RemoteAgentCall
from services.a2a_client.sdk_adapter import A2ASdkAdapter
from services.a2a_client.tool_factory import build_a2a_tools
from services.a2a_client.types import (
    AuthScheme,
    ConnectionAuth,
    OutgoingMessage,
    RemoteState,
)
from services.file_management_service import FileManagementService
from sqlalchemy import select
from sqlalchemy.orm import Session
from utils import ssrf_guard
from utils.a2a_client_config import (
    A2AClientConfigError,
    get_a2a_client_config,
)

from tests.factories import AgentFactory, configure_factories
from tests.integration.a2a_client._support import make_connection
from tests.integration.a2a_client.conftest import Remote, make_spec, serve

pytestmark = [pytest.mark.integration]

PUBLIC_IP = "93.184.216.34"
SECRET = "SECRET-KEY-8c1f3a77"

# ------------------------------------------------------------------ config + rigs


def _clear_caches() -> None:
    get_a2a_client_config.cache_clear()
    build_remote_agent_call.cache_clear()


@pytest.fixture(autouse=True)
def _pristine_config(monkeypatch):
    """Every test starts from the defaults (a developer's .env must not leak) and leaves no cached config."""
    for key in [k for k in os.environ if k.startswith("A2A_CLIENT_")]:
        monkeypatch.delenv(key)
    _clear_caches()
    yield
    _clear_caches()


@pytest.fixture
def configure(monkeypatch):
    def apply(**env: str):
        for key, value in env.items():
            monkeypatch.setenv(f"A2A_CLIENT_{key}", str(value))
        _clear_caches()
        return get_a2a_client_config()

    return apply


@pytest.fixture
def world(db, fake_app):
    configure_factories(db)
    agent = AgentFactory(app=fake_app)
    convs = [
        Conversation(agent_id=agent.agent_id, session_id=f"sess-sr-{i}")
        for i in range(2)
    ]
    db.add_all(convs)
    db.flush()
    conn = make_connection(db, fake_app, "scripted")
    db.flush()
    return SimpleNamespace(app=fake_app, agent=agent, convs=convs, conn=conn, db=db)


@dataclass
class Rig:
    call: RemoteAgentCall
    spec: object
    turn: A2ATurnContext
    store: ContinuityStore
    cfg: object
    workdir: str

    @property
    def tool(self):
        tools = build_a2a_tools(
            [self.spec], self.turn, set(), call_factory=lambda: self.call, cfg=self.cfg
        )
        assert len(tools) == 1, "the connection must yield a usable tool"
        return tools[0]

    async def say(self, message: str, files: list[str] | None = None) -> str:
        args = {"message": message}
        if files:
            args["files"] = files
        return await self.tool.ainvoke(args)

    def output(self) -> list[str]:
        folder = os.path.join(self.workdir, "output")
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def make_rig(
    world,
    tmp_path,
    cfg,
    http_factory,
    *,
    spec=None,
    memory: bool = True,
    conv: int = 0,
    materializer: IncomingFileMaterializer | None = None,
    turn_kw: dict | None = None,
) -> Rig:
    db = world.db
    spec = dataclasses.replace(
        spec or make_spec(),
        connection_id=world.conn.id,
        app_id=world.app.app_id,
        name="scripted",
        tool_name="scripted",
    )
    store = ContinuityStore(
        session_factory=lambda: Session(
            bind=db.get_bind(), join_transaction_mode="create_savepoint"
        )
    )
    call = RemoteAgentCall(
        A2ASdkAdapter(http_factory, cfg),
        store,
        OutgoingFileResolver(FileManagementService(), cfg),
        materializer or IncomingFileMaterializer(cfg),
        cfg,
    )
    agent = SimpleNamespace(
        app_id=world.app.app_id, agent_id=world.agent.agent_id, has_memory=memory
    )
    workdir = str(tmp_path)
    turn = A2ATurnContext.build(
        agent,
        user_context=None,
        working_dir=workdir,
        conversation_id=world.convs[conv].conversation_id,
        cfg=cfg,
        **(turn_kw or {}),
    )
    return Rig(call, spec, turn, store, cfg, workdir)


def rows(db, conversation_id=None):
    db.expire_all()
    query = select(A2AConnectionContext)
    if conversation_id is not None:
        query = query.where(A2AConnectionContext.conversation_id == conversation_id)
    return db.execute(query).scalars().all()


# --------------------------------------------------------------------- log capture


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.NOTSET)
        self.records: dict[int, logging.LogRecord] = {}

    def emit(self, record):
        self.records[id(record)] = record

    def text(self) -> str:
        fmt = logging.Formatter()
        return "\n".join(
            f"{record.getMessage()}\n{record.__dict__!r}\n{fmt.format(record)}"
            for record in self.records.values()
        )

    def calls(self) -> list[logging.LogRecord]:
        return [
            r
            for r in self.records.values()
            if r.getMessage().startswith("a2a.client.call")
        ]


@contextmanager
def capture_logs():
    """Capture the root logger, httpx/httpcore, the a2a SDK and every other logger (some do not propagate)."""
    handler = _Capture()
    loggers = {
        logging.getLogger(),
        logging.getLogger("httpx"),
        logging.getLogger("httpcore"),
    }
    loggers.add(logging.getLogger("a2a"))
    loggers.update(
        lg
        for lg in logging.root.manager.loggerDict.values()
        if isinstance(lg, logging.Logger)
    )
    for lg in loggers:
        lg.addHandler(handler)
    try:
        yield handler
    finally:
        for lg in loggers:
            lg.removeHandler(handler)


# ---------------------------------------------------------- in-memory fake network


@dataclass
class FakeRequest:
    host: str
    path: str
    headers: dict[str, str]
    body: bytes = b""
    method: str = "GET"


Handler = Callable[[FakeRequest], Awaitable[tuple[int, dict[str, str], bytes]]]


class _FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, net: FakeNet):
        self._net = net
        self._in = b""
        self._out: bytes | None = None

    async def write(self, buffer, timeout=None):
        self._in += buffer

    async def read(self, max_bytes, timeout=None):
        if self._out is None:
            head, _, body = self._in.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ")
            headers = {k.lower(): v for k, v in (ln.split(": ", 1) for ln in lines[1:])}
            req = FakeRequest(
                headers.get("host", "").split(":")[0], path, headers, body, method
            )
            self._net.requests.append(req)
            status, extra, payload = await self._net.handler(req)
            hdrs = {"content-length": str(len(payload)), "connection": "close", **extra}
            wire = f"HTTP/1.1 {status} X\r\n" + "".join(
                f"{k}: {v}\r\n" for k, v in hdrs.items()
            )
            self._out = wire.encode("latin-1") + b"\r\n" + payload
        chunk, self._out = self._out[:max_bytes], self._out[max_bytes:]
        return chunk

    async def aclose(self):
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info):
        return None


class FakeNet:
    """Fake DNS + fake TCP below the real pinned backend: records every resolution and connection.

    ``handler=None`` means every connection is refused (the destination was accepted by the policy but
    nothing listens), which is how "the guard let it through" is observed.
    """

    def __init__(self, handler: Handler | None = None):
        self.handler = handler
        self.dns: dict[str, list[str] | Callable[[], list[str]]] = {}
        self.resolutions: list[str] = []
        self.connects: list[tuple[str, int]] = []
        self.requests: list[FakeRequest] = []

    def install(self, monkeypatch) -> FakeNet:
        net = self

        async def resolve(host: str) -> list[str]:
            net.resolutions.append(host)
            answer = net.dns.get(host)
            if answer is None:
                try:
                    socket.inet_pton(
                        socket.AF_INET6 if ":" in host else socket.AF_INET, host
                    )
                except OSError:
                    raise socket.gaierror(f"unknown host {host}") from None
                return [host]
            return list(answer() if callable(answer) else answer)

        async def connect(
            self_, host, port, timeout=None, local_address=None, socket_options=None
        ):
            net.connects.append((host, port))
            if net.handler is None:
                raise httpcore.ConnectError("connection refused")
            return _FakeStream(net)

        monkeypatch.setattr(ssrf_guard, "resolve_host_async", resolve)
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
        return self


def forward_to(remote: Remote) -> Handler:
    """Fake-host handler that answers like the in-process SDK server (so a pinned RPC call really completes)."""

    async def handler(req: FakeRequest):
        request = httpx.Request(
            req.method,
            f"http://{req.host}{req.path}",
            headers={k: v for k, v in req.headers.items() if k != "host"},
            content=req.body,
        )
        response = await httpx.ASGITransport(app=remote).handle_async_request(request)
        body = await response.aread()
        return (
            response.status_code,
            {"content-type": response.headers.get("content-type", "application/json")},
            body,
        )

    return handler


def static_handler(files: dict[str, tuple[bytes, str]], delay: float = 0.0) -> Handler:
    async def handler(req: FakeRequest):
        if delay:
            await asyncio.sleep(delay)
        path = req.path.split("?")[0]
        if path not in files:
            return 404, {}, b"nope"
        body, ctype = files[path]
        return 200, {"content-type": ctype}, body

    return handler


def file_part(name: str, data: bytes, media: str = "text/plain") -> pb.Part:
    return pb.Part(raw=data, filename=name, media_type=media)


def url_part(url: str, name: str, media: str = "text/plain") -> pb.Part:
    return pb.Part(url=url, filename=name, media_type=media)


# ================================================================== continuation


class TestContinuation:
    """AC-20, AC-23, AC-24, AC-44."""

    async def test_input_required_then_next_message_continues_same_task(
        self, world, make_remote, tmp_path
    ):
        remote = make_remote()
        remote.executor.parts = [file_part("draft.txt", b"draft body")]
        cfg = get_a2a_client_config()
        rig = make_rig(world, tmp_path, cfg, remote.http_factory())
        conv_id = world.convs[0].conversation_id

        first = await rig.say("askfiles please")

        assert "needs more input" in first.lower()
        assert "which one?" in first  # the remote's question
        assert "draft.txt" in first  # AC-44: the file is listed ...
        assert rig.output() == ["draft.txt"]  # ... and saved
        (row,) = rows(world.db, conv_id)
        task_id, context_id = remote.executor.seen[0]
        assert row.pending_task_id == task_id
        assert row.remote_context_id == context_id

        second = await rig.say("the blue one")

        assert "echo:the blue one" in second
        assert remote.executor.seen[1] == (
            task_id,
            context_id,
        )  # same task AND same context
        (row,) = rows(world.db, conv_id)
        assert row.pending_task_id is None  # completion clears it
        assert row.remote_context_id == context_id

    async def test_conversations_keep_separate_contexts(
        self, world, make_remote, tmp_path
    ):
        remote = make_remote()
        cfg = get_a2a_client_config()
        one = make_rig(world, tmp_path, cfg, remote.http_factory(), conv=0)
        two = make_rig(world, tmp_path, cfg, remote.http_factory(), conv=1)

        await one.say("chunks a")
        await two.say("chunks b")
        await one.say("again")

        ctx_one, ctx_two = (remote.executor.seen[0][1], remote.executor.seen[1][1])
        assert ctx_one != ctx_two
        assert (
            remote.executor.seen[2][1] == ctx_one
        )  # conversation one continues its own context
        by_conv = {r.conversation_id: r.remote_context_id for r in rows(world.db)}
        assert by_conv == {
            world.convs[0].conversation_id: ctx_one,
            world.convs[1].conversation_id: ctx_two,
        }

    async def test_agent_without_memory_gets_a_new_context_and_writes_nothing(
        self, world, make_remote, tmp_path
    ):
        remote = make_remote()
        rig = make_rig(
            world,
            tmp_path,
            get_a2a_client_config(),
            remote.http_factory(),
            memory=False,
        )

        await rig.say("chunks one")
        await rig.say("chunks two")

        assert remote.executor.seen[0][1] != remote.executor.seen[1][1]
        assert rows(world.db) == []

    async def test_context_rejected_by_the_remote_is_retried_once_and_row_replaced(
        self, world, make_remote, tmp_path
    ):
        remote = make_remote()
        rig = make_rig(world, tmp_path, get_a2a_client_config(), remote.http_factory())
        conv_id = world.convs[0].conversation_id
        # A row from an earlier life of the remote: its task does not exist there any more.
        assert await rig.store.save(
            world.agent.agent_id,
            conv_id,
            world.conn.id,
            "ctx-from-the-past",
            "task-that-is-gone",
        )

        with capture_logs() as logs:
            result = await rig.say("fresh question")

        assert "echo:fresh question" in result
        assert (
            len(remote.executor.received) == 1
        )  # the stale attempt never reached the executor
        (row,) = rows(world.db, conv_id)
        assert row.remote_context_id != "ctx-from-the-past"
        assert row.remote_context_id == remote.executor.seen[0][1]
        assert row.pending_task_id is None
        (record,) = logs.calls()
        assert record.outcome == "ok"


# ===================================================================== failures


class TestFailures:
    """AC-21, AC-22."""

    async def test_working_forever_remote_is_cancelled_and_the_turn_completes(
        self, world, make_remote, tmp_path, configure
    ):
        cfg = configure(CALL_TIMEOUT_S=2)
        remote = make_remote()
        async with serve(remote) as base:
            rig = make_rig(
                world,
                tmp_path,
                cfg,
                remote.http_factory(real_socket=True),
                spec=make_spec(base=base),
            )
            started = time.monotonic()
            result = await rig.say("hang forever")
            elapsed = time.monotonic() - started

            assert "A2A_TIMEOUT" in result
            assert elapsed < 30  # bounded: deadline + cancel, never a hang
            await asyncio.wait_for(remote.executor.cancelled.wait(), timeout=10)
            task_id = remote.executor.seen[0][0]
            assert (await remote.task(task_id)).status.state == pb.TASK_STATE_CANCELED
        # The turn goes on: another tool call right after still works and nothing was stored as pending.
        assert all(r.pending_task_id is None for r in rows(world.db))

    @pytest.mark.parametrize("streaming", [True, False])
    async def test_http_401_is_auth_failed(
        self, world, make_remote, tmp_path, streaming
    ):
        remote = make_remote()
        remote.fault = (401, b'{"error":"unauthorized"}')
        rig = make_rig(
            world,
            tmp_path,
            get_a2a_client_config(),
            remote.http_factory(),
            spec=make_spec(streaming=streaming),
        )

        result = await rig.say("chunks")

        assert "A2A_AUTH_FAILED" in result

    async def test_unreachable_host(self, world, tmp_path, monkeypatch):
        cfg = get_a2a_client_config()
        net = FakeNet(handler=None).install(
            monkeypatch
        )  # accepted by the policy, nothing listens
        net.dns["down.example"] = [PUBLIC_IP]
        rig = make_rig(
            world,
            tmp_path,
            cfg,
            PinnedHttpClientFactory(cfg),
            spec=make_spec(base="https://down.example"),
        )

        assert "A2A_UNREACHABLE" in await rig.say("chunks")
        assert net.connects  # the pinned transport really tried to connect

    @pytest.mark.parametrize(
        "body",
        [
            b"this is not json",
            b'{"hello": "world"}',
            b'{"jsonrpc":"2.0","id":"x","result":{"nope":1}}',
        ],
        ids=["not-json", "json-not-rpc", "rpc-wrong-result"],
    )
    @pytest.mark.parametrize("streaming", [True, False])
    async def test_malformed_json_rpc_is_a_protocol_error(
        self, world, make_remote, tmp_path, body, streaming
    ):
        remote = make_remote()
        remote.fault = (200, body)
        rig = make_rig(
            world,
            tmp_path,
            get_a2a_client_config(),
            remote.http_factory(),
            spec=make_spec(streaming=streaming),
        )

        result = await rig.say("chunks")

        assert "A2A_PROTOCOL_ERROR" in result


# =============================================================== incoming files


def _big(n: int) -> bytes:
    return b"x" * n


class TestIncomingFiles:
    """AC-37, AC-38, AC-41, AC-43, AC-54 (downloads run through the real pinned fetch)."""

    @pytest.mark.parametrize(
        ("env", "parts", "saved", "skipped"),
        [
            (
                {
                    "RECEIVE_MAX_FILES": 2,
                    "RECEIVE_MAX_FILE_BYTES": 100,
                    "RECEIVE_MAX_TOTAL_BYTES": 1000,
                },
                [("a.txt", 50), ("big.txt", 200), ("c.txt", 60), ("d.txt", 10)],
                ["a.txt", "c.txt"],
                {"big.txt": "file too large", "d.txt": "too many files"},
            ),
            (
                {
                    "RECEIVE_MAX_FILES": 10,
                    "RECEIVE_MAX_FILE_BYTES": 100,
                    "RECEIVE_MAX_TOTAL_BYTES": 100,
                },
                [("a.txt", 60), ("b.txt", 60), ("c.txt", 30)],
                ["a.txt", "c.txt"],
                {"b.txt": "total size limit reached"},
            ),
        ],
        ids=["count-and-size", "total"],
    )
    async def test_receive_caps(
        self, world, make_remote, tmp_path, configure, env, parts, saved, skipped
    ):
        cfg = configure(**env)
        remote = make_remote()
        remote.executor.parts = [file_part(n, _big(s)) for n, s in parts]
        rig = make_rig(world, tmp_path, cfg, remote.http_factory())

        result = await rig.say("parts go")

        assert "done" in result  # the text result is intact
        assert rig.output() == saved
        for name, phrase in skipped.items():
            assert f"- {name}: {phrase}" in result

    async def test_urls_to_private_loopback_and_metadata_are_not_fetched(
        self, world, make_remote, tmp_path, monkeypatch
    ):
        net = FakeNet(static_handler({"/ok.txt": (b"fine", "text/plain")})).install(
            monkeypatch
        )
        net.dns.update(
            {
                "files.example": [PUBLIC_IP],
                "to-private.example": ["10.0.0.5"],
                "to-loopback.example": ["127.0.0.1"],
                "to-metadata.example": ["169.254.169.254"],
                "to-v6.example": ["::1"],
            }
        )
        remote = make_remote()
        remote.executor.parts = [
            url_part("https://to-private.example/a.txt", "private.txt"),
            url_part("https://to-loopback.example/a.txt", "loop.txt"),
            url_part("https://to-metadata.example/a.txt", "meta.txt"),
            url_part("https://to-v6.example/a.txt", "v6.txt"),
            file_part("inline.txt", b"inline"),
            url_part("https://files.example/ok.txt", "ok.txt"),
        ]
        rig = make_rig(world, tmp_path, get_a2a_client_config(), remote.http_factory())

        result = await rig.say("parts go")

        for name in ("private.txt", "loop.txt", "meta.txt", "v6.txt"):
            assert f"- {name}: download destination not allowed" in result
        assert rig.output() == [
            "inline.txt",
            "ok.txt",
        ]  # the other files of the reply are saved
        assert {ip for ip, _ in net.connects} == {
            PUBLIC_IP
        }  # nothing else was ever dialed

    async def test_redirect_to_a_blocked_address_is_not_followed(
        self, world, make_remote, tmp_path, monkeypatch
    ):
        async def redirect(req: FakeRequest):
            return 302, {"location": "https://inner.example/secret"}, b""

        net = FakeNet(redirect).install(monkeypatch)
        net.dns.update({"files.example": [PUBLIC_IP], "inner.example": ["10.9.9.9"]})
        remote = make_remote()
        remote.executor.parts = [
            url_part("https://files.example/r.txt", "redirected.txt")
        ]
        rig = make_rig(world, tmp_path, get_a2a_client_config(), remote.http_factory())

        result = await rig.say("parts go")

        assert "- redirected.txt: download destination not allowed" in result
        assert [r.host for r in net.requests] == [
            "files.example"
        ]  # the redirect target was never contacted

    @pytest.mark.parametrize("auth_kind", ["header", "query"])
    async def test_credentials_go_to_the_rpc_origin_only(
        self, world, make_remote, tmp_path, configure, monkeypatch, auth_kind
    ):
        cfg = configure(ALLOWED_PRIVATE_HOSTS="remote.test")
        seen: dict[str, FakeRequest] = {}

        async def handler(req: FakeRequest):
            seen[req.host] = req
            return 200, {"content-type": "text/plain"}, b"body"

        net = FakeNet(handler).install(monkeypatch)
        net.dns.update({"remote.test": ["10.1.2.3"], "other.example": [PUBLIC_IP]})
        auth = (
            ConnectionAuth(scheme=AuthScheme.BEARER, token=SECRET)
            if auth_kind == "header"
            else ConnectionAuth(
                scheme=AuthScheme.API_KEY,
                api_key_location="query",
                api_key_name="api_key",
                api_key_value=SECRET,
            )
        )
        remote = make_remote()
        remote.executor.parts = [
            url_part("http://remote.test/same.txt", "same.txt"),
            url_part("https://other.example/other.txt", "other.txt"),
        ]
        rig = make_rig(
            world, tmp_path, cfg, remote.http_factory(), spec=make_spec(auth=auth)
        )

        await rig.say("parts go")

        assert rig.output() == ["other.txt", "same.txt"]
        same, other = seen["remote.test"], seen["other.example"]
        if auth_kind == "header":
            assert same.headers.get("authorization") == f"Bearer {SECRET}"
            assert "authorization" not in other.headers
        else:
            assert f"api_key={SECRET}" in same.path
            assert SECRET not in other.path
        assert not any(SECRET in str(v) for v in other.headers.values())

    async def test_card_origin_gets_credentials_only_when_applied_to_card_fetch(
        self, world, make_remote, tmp_path, configure, monkeypatch
    ):
        cfg = configure()
        seen: dict[str, FakeRequest] = {}

        async def handler(req: FakeRequest):
            seen[req.host] = req
            return 200, {"content-type": "text/plain"}, b"body"

        net = FakeNet(handler).install(monkeypatch)
        net.dns.update({"cards.example": [PUBLIC_IP], "rpc.example": [PUBLIC_IP]})
        remote = make_remote()
        remote.executor.parts = [url_part("https://cards.example/f.txt", "f.txt")]
        for apply_to_card, expect in ((False, False), (True, True)):
            seen.clear()
            auth = ConnectionAuth(
                scheme=AuthScheme.BEARER,
                token=SECRET,
                apply_to_card_fetch=apply_to_card,
            )
            spec = dataclasses.replace(
                make_spec(auth=auth, base="https://rpc.example"),
                card_url="https://cards.example/.well-known/agent-card.json",
            )
            workdir = tmp_path / str(apply_to_card)
            workdir.mkdir()
            rig = make_rig(world, workdir, cfg, remote.http_factory(), spec=spec)
            # The RPC goes to the in-process app (any host); only the file download uses the fake net.
            await rig.say("parts go")
            assert ("authorization" in seen["cards.example"].headers) is expect

    async def test_slow_download_is_abandoned_as_time_budget_and_saved_files_stay(
        self, world, make_remote, tmp_path, configure, monkeypatch
    ):
        cfg = configure(RECEIVE_TIME_BUDGET_S=1)
        net = FakeNet(
            static_handler({"/slow.txt": (b"late", "text/plain")}, delay=30)
        ).install(monkeypatch)
        net.dns["slow.example"] = [PUBLIC_IP]
        remote = make_remote()
        remote.executor.parts = [
            file_part("before.txt", b"kept"),
            url_part("https://slow.example/slow.txt", "slow.txt"),
        ]
        rig = make_rig(world, tmp_path, cfg, remote.http_factory())

        started = time.monotonic()
        result = await rig.say("parts go")
        elapsed = time.monotonic() - started

        assert "- slow.txt: download time budget exceeded" in result
        assert rig.output() == ["before.txt"]
        assert elapsed < 15

    async def test_listed_private_host_is_downloaded_and_unlisted_one_is_blocked(
        self, world, make_remote, tmp_path, configure, monkeypatch
    ):
        cfg = configure(ALLOWED_PRIVATE_HOSTS="files.internal")
        net = FakeNet(static_handler({"/f.txt": (b"listed", "text/plain")})).install(
            monkeypatch
        )
        net.dns.update({"files.internal": ["10.1.2.3"], "other.internal": ["10.1.2.4"]})
        remote = make_remote()
        remote.executor.parts = [
            url_part("https://files.internal/f.txt", "listed.txt"),
            url_part("https://other.internal/f.txt", "unlisted.txt"),
        ]
        rig = make_rig(world, tmp_path, cfg, remote.http_factory())

        result = await rig.say("parts go")

        assert rig.output() == ["listed.txt"]
        assert "- unlisted.txt: download destination not allowed" in result
        assert [ip for ip, _ in net.connects] == ["10.1.2.3"]


# ==================================================================== SSRF + allowlist


CARD_URL = "https://agents.example/.well-known/agent-card.json"


def _pinned_adapter(cfg) -> A2ASdkAdapter:
    return A2ASdkAdapter(PinnedHttpClientFactory(cfg), cfg)


async def _rpc(cfg, base: str) -> object:
    """One pinned RPC attempt to ``base`` (the SDK client against the real pinned transport)."""
    return await _pinned_adapter(cfg).send(
        make_spec(base=base), OutgoingMessage(text="chunks"), deadline_s=5
    )


async def _card(cfg, url: str = CARD_URL) -> A2AErrorCode | dict:
    try:
        card, _ = await CardFetcher(cfg).fetch(url, ConnectionAuth())
    except A2AClientAppError as exc:
        return exc.code
    return card


BLOCKED_ANSWERS = {
    "private": "192.168.1.10",
    "loopback": "127.0.0.1",
    "metadata": "169.254.169.254",
    "loopback-v6": "::1",
    "unspecified": "0.0.0.0",
    "multicast": "224.0.0.1",
}


class TestSsrfAndAllowlist:
    """AC-11, AC-12, AC-50..AC-55 against the real pinned transport (patched resolution, fake TCP)."""

    @pytest.mark.parametrize(
        "answer", list(BLOCKED_ANSWERS.values()), ids=list(BLOCKED_ANSWERS)
    )
    async def test_blocked_card_and_rpc_never_connect(self, monkeypatch, answer):
        cfg = get_a2a_client_config()
        net = FakeNet().install(monkeypatch)
        net.dns["agents.example"] = [answer]

        assert await _card(cfg) is A2AErrorCode.A2A_BLOCKED_DESTINATION
        out = await _rpc(cfg, "https://agents.example")

        assert out.error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION
        assert net.connects == []

    async def test_blocked_rpc_through_a_full_tool_call(
        self, world, tmp_path, monkeypatch
    ):
        cfg = get_a2a_client_config()
        net = FakeNet().install(monkeypatch)
        net.dns["agents.example"] = ["10.0.0.9"]
        rig = make_rig(
            world,
            tmp_path,
            cfg,
            PinnedHttpClientFactory(cfg),
            spec=make_spec(base="https://agents.example"),
        )

        assert "A2A_BLOCKED_DESTINATION" in await rig.say("hello")
        assert net.connects == []

    async def test_listed_host_is_allowed_and_empty_list_blocks_it(
        self, make_remote, monkeypatch, configure
    ):
        """AC-50: card, RPC and a tool call to ``agents.internal`` (-> 10.1.2.3)."""
        remote = make_remote()
        cfg = configure(ALLOWED_PRIVATE_HOSTS="agents.internal")
        card_json = json.dumps({"name": "Remote", "supportedInterfaces": []}).encode()

        async def handler(req: FakeRequest):
            if req.path.endswith("agent-card.json"):
                return 200, {"content-type": "application/json"}, card_json
            return await forward_to(remote)(req)

        net = FakeNet(handler).install(monkeypatch)
        net.dns["agents.internal"] = ["10.1.2.3"]

        card = await _card(cfg, "https://agents.internal/.well-known/agent-card.json")
        out = await _rpc(cfg, "https://agents.internal")
        plain = await _card(cfg, "http://agents.internal/.well-known/agent-card.json")

        assert isinstance(card, dict)
        assert out.error_code is None and out.state is RemoteState.COMPLETED
        assert "".join(out.texts) == "hello"
        assert isinstance(
            plain, dict
        )  # plain http is accepted for an allowlisted host only
        assert {ip for ip, _ in net.connects} == {"10.1.2.3"}

        empty = configure(ALLOWED_PRIVATE_HOSTS="")
        before = len(net.connects)
        assert (
            await _card(empty, "https://agents.internal/x.json")
            is A2AErrorCode.A2A_BLOCKED_DESTINATION
        )
        assert (
            await _rpc(empty, "https://agents.internal")
        ).error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION
        assert (
            await _card(empty, "http://agents.internal/x.json")
            is A2AErrorCode.A2A_BLOCKED_DESTINATION
        )
        assert len(net.connects) == before

    async def test_tool_call_to_a_listed_host_completes(
        self, world, make_remote, tmp_path, monkeypatch, configure
    ):
        cfg = configure(ALLOWED_PRIVATE_HOSTS="agents.internal")
        remote = make_remote()
        net = FakeNet(forward_to(remote)).install(monkeypatch)
        net.dns["agents.internal"] = ["10.1.2.3"]
        rig = make_rig(
            world,
            tmp_path,
            cfg,
            PinnedHttpClientFactory(cfg),
            spec=make_spec(base="https://agents.internal"),
        )

        assert "echo:hi there" in await rig.say("hi there")

    async def test_cidr_entry_allows_inside_and_blocks_unlisted_private(
        self, monkeypatch, configure
    ):
        """AC-51."""
        cfg = configure(ALLOWED_PRIVATE_HOSTS="10.0.0.0/8")
        net = FakeNet().install(
            monkeypatch
        )  # connections refused: reaching connect = allowed
        net.dns["inside.example"] = ["10.20.0.5"]
        net.dns["outside.example"] = ["192.168.1.10"]

        assert (
            await _card(cfg, "https://inside.example/c.json")
            is A2AErrorCode.A2A_UNREACHABLE
        )
        assert net.connects == [("10.20.0.5", 443)]
        assert (
            await _card(cfg, "https://outside.example/c.json")
            is A2AErrorCode.A2A_BLOCKED_DESTINATION
        )
        assert (
            await _rpc(cfg, "https://outside.example")
        ).error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION
        # IP literals follow the same rule
        assert (
            await _card(cfg, "https://10.20.0.5/c.json") is A2AErrorCode.A2A_UNREACHABLE
        )
        assert (
            await _card(cfg, "https://192.168.1.10/c.json")
            is A2AErrorCode.A2A_BLOCKED_DESTINATION
        )

    @pytest.mark.parametrize(
        "answer",
        [
            "169.254.169.254",
            "127.0.0.1",
            "::1",
            "0.0.0.0",
            "224.0.0.1",
            "100.100.100.200",
        ],
    )
    async def test_always_blocked_even_when_listed_for_card_rpc_and_downloads(
        self, world, make_remote, tmp_path, monkeypatch, configure, answer
    ):
        """AC-52: the hostname AND the literal AND a containing CIDR are all listed; still blocked."""
        cfg = configure(
            ALLOWED_PRIVATE_HOSTS=(
                "agents.internal,169.254.169.254,169.254.0.0/16,127.0.0.1,127.0.0.0/8,"
                "::1,0.0.0.0,224.0.0.0/4,100.100.100.200"
            )
        )
        net = FakeNet(static_handler({})).install(monkeypatch)
        net.dns["agents.internal"] = [answer]
        literal = f"[{answer}]" if ":" in answer else answer

        assert (
            await _card(cfg, "https://agents.internal/c.json")
            is A2AErrorCode.A2A_BLOCKED_DESTINATION
        )
        assert (
            await _card(cfg, f"https://{literal}/c.json")
            is A2AErrorCode.A2A_BLOCKED_DESTINATION
        )
        assert (
            await _rpc(cfg, "https://agents.internal")
        ).error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION

        remote = make_remote()
        remote.executor.parts = [
            url_part("https://agents.internal/f.txt", "host.txt"),
            url_part(f"https://{literal}/f.txt", "literal.txt"),
        ]
        rig = make_rig(world, tmp_path, cfg, remote.http_factory())
        result = await rig.say("parts go")

        assert result.count("download destination not allowed") == 2
        assert rig.output() == []
        assert net.connects == []

    async def test_dns_rebinding_is_blocked_at_connect_time(
        self, monkeypatch, configure
    ):
        """AC-53: a name accepted earlier that later resolves to a blocked address is refused, nothing dialed.

        A hostname listed in ``A2A_CLIENT_ALLOWED_PRIVATE_HOSTS`` trusts its own DNS for private addresses
        (AD-5, user decision): rebinding it to another private address is permitted by design, while
        hard-blocked ranges (metadata, link-local) are always blocked. A name allowed only through a CIDR is
        blocked as soon as it leaves that CIDR.
        """
        net = FakeNet().install(monkeypatch)

        def flipping(first: str, then: str):
            calls = {"n": 0}

            def answer():
                calls["n"] += 1
                return [first] if calls["n"] == 1 else [then]

            return answer

        cases = [
            ("agents.internal", "10.1.2.3", "169.254.169.254"),
            ("agents.internal", "10.1.2.3", "127.0.0.1"),
            ("svc.example", "10.1.2.3", "192.168.1.10"),
            ("svc.example", "10.1.2.3", "169.254.169.254"),
        ]
        cfg = configure(ALLOWED_PRIVATE_HOSTS="agents.internal,10.0.0.0/8")
        for host, first, then in cases:
            net.dns[host] = flipping(first, then)
            url = f"https://{host}"
            # the 1st resolution (the "validation") is allowed, so the connect is attempted ...
            assert await _card(cfg, f"{url}/c.json") is A2AErrorCode.A2A_UNREACHABLE
            before = list(net.connects)
            # ... every later resolution is the rebound answer: blocked, nothing dialed.
            assert (
                await _card(cfg, f"{url}/c.json")
                is A2AErrorCode.A2A_BLOCKED_DESTINATION
            )
            out = await _rpc(cfg, url)
            assert out.error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION
            assert net.connects == before
            assert {ip for ip, _ in net.connects} <= {first}
        # a mixed answer (one allowed, one blocked) is refused as a whole
        net.dns["svc.example"] = ["10.1.2.3", "192.168.1.10"]
        before = list(net.connects)
        assert (
            await _rpc(cfg, "https://svc.example")
        ).error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION
        assert net.connects == before

    async def test_allowlist_does_not_widen_other_ssrf_guarded_paths(
        self, monkeypatch, configure
    ):
        """AC-55: default-policy ``fetch_bytes`` (what the public OpenAI image fetch uses) still blocks the host."""
        configure(ALLOWED_PRIVATE_HOSTS="agents.internal,10.0.0.0/8")
        net = FakeNet(static_handler({"/i.png": (b"png", "image/png")})).install(
            monkeypatch
        )
        net.dns["agents.internal"] = ["10.1.2.3"]

        with pytest.raises(ssrf_guard.SsrfBlockedError):
            await ssrf_guard.fetch_bytes(
                "https://agents.internal/i.png", max_bytes=1000
            )
        with pytest.raises(ssrf_guard.SsrfBlockedError):
            await ssrf_guard.fetch_bytes("https://10.20.30.40/i.png", max_bytes=1000)
        assert ssrf_guard.validate_url("https://10.20.30.40/i.png") is not None
        assert net.connects == []

    def test_malformed_entry_fails_naming_it(self, configure):
        with pytest.raises(A2AClientConfigError, match=r"bad host!"):
            configure(ALLOWED_PRIVATE_HOSTS="agents.internal, bad host! ,10.0.0.0/8")
        with pytest.raises(A2AClientConfigError, match=r"10\.0\.0\.1/8"):
            configure(ALLOWED_PRIVATE_HOSTS="10.0.0.1/8")

    def test_the_variable_is_not_exposed_by_any_api_surface(self, configure):
        from main import get_openapi_internal, get_openapi_public

        configure(ALLOWED_PRIVATE_HOSTS="agents.internal")
        for schema in (get_openapi_internal(), get_openapi_public()):
            blob = json.dumps(schema)
            assert "A2A_CLIENT_ALLOWED_PRIVATE_HOSTS" not in blob
            assert "allowed_private" not in blob
        root = os.path.join(os.path.dirname(__file__), "..", "..", "..", "backend")
        for folder in ("routers", "schemas"):
            for base, _, names in os.walk(os.path.join(root, folder)):
                for name in names:
                    if name.endswith(".py"):
                        with open(os.path.join(base, name), encoding="utf-8") as fh:
                            text = fh.read()
                        assert "A2A_CLIENT_ALLOWED_PRIVATE_HOSTS" not in text, name
                        assert "allowed_private_hosts" not in text, name


# ============================================================================ logs


class TestLogs:
    """AC-15, AC-47."""

    def _query_key_spec(self, **kw):
        return make_spec(
            auth=ConnectionAuth(
                scheme=AuthScheme.API_KEY,
                api_key_location="query",
                api_key_name="api_key",
                api_key_value=SECRET,
            ),
            **kw,
        )

    def _factory_with_query(self, remote: Remote):
        inner = remote.http_factory()

        class Factory:
            def create(self, spec, *, timeout_s):
                client = inner.create(spec, timeout_s=timeout_s)
                client.params = httpx.QueryParams(
                    auth_query(spec.auth)
                )  # as the pinned factory does
                return client

        return Factory()

    @pytest.mark.parametrize(
        "fault", [None, (401, b"denied"), (500, b"oops"), (200, b"not json")]
    )
    async def test_query_string_key_never_reaches_logs_or_results(
        self, world, make_remote, tmp_path, fault
    ):
        remote = make_remote()
        remote.executor.parts = [file_part("secret-report-name.txt", b"data")]
        remote.fault = fault
        rig = make_rig(
            world,
            tmp_path,
            get_a2a_client_config(),
            self._factory_with_query(remote),
            spec=self._query_key_spec(),
        )

        with capture_logs() as logs:
            result = await rig.say("parts go")

        assert any(SECRET in q for q in remote.queries), (
            "the key must really be on the wire"
        )
        assert SECRET not in result
        assert SECRET not in logs.text()
        (record,) = logs.calls()  # exactly one per call
        assert record.outcome == ("ok" if fault is None else "error")

    async def test_one_call_record_with_the_documented_fields_and_no_file_names(
        self, world, make_remote, tmp_path
    ):
        remote = make_remote()
        remote.executor.parts = [file_part("secret-report-name.txt", b"12345")]
        rig = make_rig(world, tmp_path, get_a2a_client_config(), remote.http_factory())

        with capture_logs() as logs:
            await rig.say("parts go")
            await rig.say("chunks")

        records = logs.calls()
        assert len(records) == 2
        first = records[0]
        for field_name in (
            "app_id", "agent_id", "connection_id", "conversation_id", "state", "outcome",
            "error_code", "latency_ms", "files_sent", "bytes_sent", "files_received",
            "files_skipped", "bytes_received", "hop",
        ):  # fmt: skip
            assert hasattr(first, field_name), field_name
        assert (first.app_id, first.agent_id, first.connection_id) == (
            world.app.app_id,
            world.agent.agent_id,
            world.conn.id,
        )
        assert (first.files_received, first.bytes_received, first.hop) == (1, 5, 1)
        assert first.outcome == "ok" and first.state == "completed"
        text = logs.text()
        assert "secret-report-name" not in text
        assert "parts go" not in text  # message text is never logged

    async def test_failing_call_still_logs_exactly_one_record(
        self, world, make_remote, tmp_path
    ):
        remote = make_remote()
        remote.fault = (401, b"no")
        rig = make_rig(world, tmp_path, get_a2a_client_config(), remote.http_factory())

        with capture_logs() as logs:
            await rig.say("chunks")

        (record,) = logs.calls()
        assert record.error_code == "A2A_AUTH_FAILED"
        assert record.outcome == "error"
