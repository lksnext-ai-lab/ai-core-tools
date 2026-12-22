"""Fixtures and fakes of the end-to-end suite against Mattin's own A2A server (step_018).

Everything runs for real (internal chat routes, agent execution, LangGraph checkpointer, the A2A client with its
continuity store / file resolver / materializer, the A2A server router + SDK runtime + executor bridge, PostgreSQL)
except:

* the LLM (``tools.aiServiceTools.create_llm_from_service``): a fake that calls ``a2a_<name>`` once and then
  answers quoting the tool result;
* the REMOTE agent's turn (``AgentStreamingService.stream_agent_events`` for that agent id only): a script;
* the client's HTTP: a test ``HttpClientFactory`` over ``httpx.ASGITransport(app)`` and a test downloader that
  fetches Mattin's ``/static`` URLs through the same ASGI app. Production SSRF defaults are untouched.

Rows are really committed (the client, the continuity store and the A2A server open their own sessions), so
every fixture cleans up after itself; the committed world (``a2a_server/conftest.py``) cascades through the App.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from db.database import SessionLocal
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from models.a2a_connection import A2AConnection, AgentA2AConnection
from models.agent import Agent
from models.app_collaborator import (
    AppCollaborator,
    CollaborationRole,
    CollaborationStatus,
)
from models.conversation import Conversation
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.user import User
from services.a2a_client import factory as client_factory
from services.a2a_client.card_policy import select_interface
from services.a2a_client.continuity import ContinuityStore
from services.a2a_client.http import ByteCappedTransport
from services.a2a_client.incoming_files import IncomingFileMaterializer
from services.a2a_client.outgoing_files import OutgoingFileResolver
from services.a2a_client.remote_call import RemoteAgentCall
from services.a2a_client.runtime_specs import build_snapshot
from services.a2a_client.sdk_adapter import A2ASdkAdapter, parse_card
from services.agent_streaming_service import AgentStreamingService
from services.file_management_service import FileManagementService
from services.rate_limit_service import rate_limit_service
from sqlalchemy import text
from tools.streaming_utils import AgentStreamEvent
from utils import ssrf_guard
from utils.a2a_client_config import get_a2a_client_config
from utils.a2a_config import get_a2a_config
from utils.local_auth_tokens import mint_access_token

BASE = "http://testserver"


def clear_caches() -> None:
    get_a2a_client_config.cache_clear()
    get_a2a_config.cache_clear()
    client_factory.build_remote_agent_call.cache_clear()


# --------------------------------------------------------------------------- recorder


class Recorder:
    """What the fakes saw."""

    def __init__(self) -> None:
        self.a2a_requests: list[
            dict
        ] = []  # requests that reached an /a2a route through the client's HTTP
        self.remote_calls: list[dict] = []  # turns the scripted remote agent ran
        self.llm_bound: list[list[str]] = []  # tool names bound at each model call
        self.llm_calls = 0
        self.downloads: list[str] = []
        self.remote_script: Callable[..., Any] | None = None

    def a2a_rpc_posts(self) -> list[dict]:
        return [r for r in self.a2a_requests if r["method"] == "POST"]


# --------------------------------------------------------------------------- the fake LLM


class ToolCallingModel(BaseChatModel):
    """Calls ``tool_name`` (when it is bound) until a tool result exists, then answers quoting that result."""

    rec: Any
    tool_name: str = ""
    tool_args: dict = {}  # noqa: RUF012  (pydantic field)
    bound_names: list = []  # noqa: RUF012  (pydantic field)
    quote_prefix: str = "FINAL:"

    @property
    def _llm_type(self) -> str:
        return "a2a-e2e-fake"

    def bind_tools(self, tools, **kwargs):
        names = [
            getattr(t, "name", None) or t.get("name") or t["function"]["name"]
            for t in tools
        ]
        self.rec.llm_bound.append(list(names))
        return self.model_copy(update={"bound_names": names})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.rec.llm_calls += 1
        last = messages[-1]
        if getattr(last, "type", "") == "tool":
            return self._answer(f"{self.quote_prefix} {last.text}")
        if self.tool_name and self.tool_name in self.bound_names:
            msg = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": self.tool_name,
                        "args": dict(self.tool_args),
                        "id": f"call_{uuid.uuid4().hex[:8]}",
                    }
                ],
            )
            return ChatResult(generations=[ChatGeneration(message=msg)])
        return self._answer("NO-TOOL: nothing to delegate")

    @staticmethod
    def _answer(text_: str) -> ChatResult:
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content=text_))]
        )


# --------------------------------------------------------------------------- the client's HTTP


class RecordingASGITransport(httpx.AsyncBaseTransport):
    """``ASGITransport`` that records every request that reaches the app."""

    def __init__(self, app, rec: Recorder):
        self._inner = httpx.ASGITransport(app=app)
        self._rec = rec

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        self._rec.a2a_requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query.decode()
                if isinstance(request.url.query, bytes)
                else str(request.url.query),
                "headers": dict(request.headers),
                "body": body,
            }
        )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class AsgiHttpClientFactory:
    """The test ``HttpClientFactory``: per-call clients over the in-process app (byte cap kept)."""

    def __init__(self, app, rec: Recorder, cfg):
        self._app, self._rec, self._cfg = app, rec, cfg

    def create(self, spec, *, timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=ByteCappedTransport(
                RecordingASGITransport(self._app, self._rec),
                self._cfg.max_response_bytes,
            ),
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            follow_redirects=False,
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        )


def make_downloader(app, rec: Recorder):
    """A ``Downloader``: fetches Mattin's signed ``/static`` URLs through the ASGI app, nothing else."""

    async def download(
        url, *, max_bytes, timeout_s=30.0, max_redirects=3, policy=None, headers=None
    ):
        rec.downloads.append(url)
        parsed = httpx.URL(url)
        if parsed.host != "testserver":
            raise ssrf_guard.SsrfBlockedError(
                "test downloader only reaches the in-process app"
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE, timeout=timeout_s
        ) as c:
            resp = await c.get(parsed.raw_path.decode(), headers=dict(headers or {}))
        if resp.status_code != 200:
            raise ssrf_guard.FetchStatusError("status", status=resp.status_code)
        if len(resp.content) > max_bytes:
            raise ssrf_guard.FetchTooLargeError("too large")
        disposition = resp.headers.get("content-disposition", "")
        match = re.search(r'filename="?([^";]+)"?', disposition)
        return ssrf_guard.FetchedFile(
            content=resp.content,
            media_type=resp.headers.get("content-type"),
            filename=match.group(1) if match else None,
            final_url=url,
        )

    return download


# --------------------------------------------------------------------------- the world


class E2E:
    """Handle of one end-to-end environment. Ids only: no ORM object outlives its session."""

    def __init__(self, world, tc: TestClient, rec: Recorder, app, monkeypatch):
        self.world, self.tc, self.rec, self.app, self.mp = (
            world,
            tc,
            rec,
            app,
            monkeypatch,
        )
        self.user_id = world.user_id
        self.app_id = world.app_id
        self.remote_agent_id = world.agent_public_id
        self.remote_url = (
            f"/a2a/v1/apps/{world.app_slug}/agents/{world.agent_public_id}"
        )
        self._agents: list[int] = []
        self.out_dir = ""  # set by the fixture: a unique folder under the platform tmp folder, removed at teardown
        with SessionLocal() as s:
            user = s.get(User, world.user_id)
            user.platform_role = "editor"
            s.commit()
            email, uname = user.email, user.name
        token, _ = mint_access_token(world.user_id, email, uname)
        self.headers = {"Authorization": f"Bearer {token}"}
        self.remote_key = world.key_1_raw
        self.service_id = world.ai_service_id

    # ------------------------------------------------------------------ rows

    def make_agent(self, name: str, *, has_memory: bool = True, **fields) -> int:
        with SessionLocal() as s:
            agent = Agent(
                app_id=self.app_id,
                service_id=self.service_id,
                name=f"{name} {uuid.uuid4().hex[:6]}",
                type="agent",
                has_memory=has_memory,
                system_prompt="You delegate to the remote agent.",
                **fields,
            )
            s.add(agent)
            s.commit()
            return agent.agent_id

    def card_snapshot(self, agent_id: int | None = None):
        """``(snapshot, rpc_url, binding, protocol_version, tenant)`` of a real Mattin agent's card."""
        agent_id = agent_id or self.remote_agent_id
        url = f"/a2a/v1/apps/{self.world.app_slug}/agents/{agent_id}/.well-known/agent-card.json"
        resp = self.tc.get(url, headers={"X-API-KEY": self.remote_key})
        assert resp.status_code == 200, resp.text
        info, raw = parse_card(resp.json())
        selected = select_interface(info)
        return build_snapshot(info, raw), url, selected

    def make_connection(
        self,
        name: str = "Remote Mattin",
        *,
        target_agent_id: int | None = None,
        link_to: list[int] | None = None,
        send_files: bool = False,
        key: str | None = None,
    ) -> int:
        """A verified connection to a Mattin agent of this world (API key header auth), linked to ``link_to``."""
        snapshot, card_path, selected = self.card_snapshot(target_agent_id)
        auth = {
            "scheme": "api_key",
            "location": "header",
            "name": "X-API-KEY",
            "value": key or self.remote_key,
        }
        tool_name = "a2a_" + re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
        now = datetime.now(UTC)
        with SessionLocal() as s:
            conn = A2AConnection(
                app_id=self.app_id,
                name=name,
                tool_name=tool_name,
                card_url="https://testserver" + card_path,
                card_final_url="https://testserver" + card_path,
                auth_config=auth,
                card_snapshot=snapshot,
                card_fetched_at=now,
                rpc_url=selected.rpc_url,
                rpc_binding=selected.binding,
                rpc_protocol_version=selected.protocol_version,
                rpc_tenant=selected.tenant or None,
                send_files_enabled=send_files,
                last_verified_at=now,
                last_verification_status="ok",
                last_verification_error=None,
            )
            s.add(conn)
            s.flush()
            for agent_id in link_to or []:
                s.add(AgentA2AConnection(agent_id=agent_id, connection_id=conn.id))
            s.commit()
            return conn.id

    def link(self, agent_id: int, connection_id: int) -> None:
        with SessionLocal() as s:
            s.add(AgentA2AConnection(agent_id=agent_id, connection_id=connection_id))
            s.commit()

    def delete_connection(self, connection_id: int) -> None:
        with SessionLocal() as s:
            s.query(A2AConnection).filter(A2AConnection.id == connection_id).delete(
                synchronize_session=False
            )
            s.commit()

    def connection_row(self, connection_id: int) -> dict:
        with SessionLocal() as s:
            c = s.get(A2AConnection, connection_id)
            return {
                "last_verified_at": c.last_verified_at,
                "last_verification_status": c.last_verification_status,
                "last_verification_error": c.last_verification_error,
                "card_fetched_at": c.card_fetched_at,
            }

    def add_hitl(self, agent_id: int, tool_names: list[str]) -> None:
        with SessionLocal() as s:
            mw = Middleware(
                app_id=self.app_id,
                name=f"hitl-{uuid.uuid4().hex[:6]}",
                middleware_type=MiddlewareType.HUMAN_IN_THE_LOOP,
                config={
                    "interrupt_on": {
                        n: {"allowed_decisions": ["approve", "reject"]}
                        for n in tool_names
                    }
                },
            )
            s.add(mw)
            s.flush()
            s.add(
                AgentMiddleware(
                    agent_id=agent_id, middleware_id=mw.middleware_id, order=0
                )
            )
            s.commit()

    def conversation_ids(self, agent_id: int) -> list[int]:
        with SessionLocal() as s:
            return [
                c.conversation_id
                for c in s.query(Conversation)
                .filter(Conversation.agent_id == agent_id)
                .all()
            ]

    # ------------------------------------------------------------------ llm / remote script

    def fake_llm(self, tool_name: str, **tool_args) -> None:
        rec = self.rec

        def fake(ai_service, temperature=0, is_vision=False):
            return ToolCallingModel(rec=rec, tool_name=tool_name, tool_args=tool_args)

        self.mp.setattr("tools.aiServiceTools.create_llm_from_service", fake)

    def script_remote(self, script) -> None:
        """``script(rec_entry, kwargs)`` -> async generator of ``AgentStreamEvent`` for the remote agent only."""
        self.rec.remote_script = script

    # ------------------------------------------------------------------ requests

    def chat(
        self, agent_id: int, message: str = "please delegate", **form
    ) -> httpx.Response:
        data = {"message": message, **{k: str(v) for k, v in form.items()}}
        return self.tc.post(
            f"/internal/apps/{self.app_id}/agents/{agent_id}/chat",
            data=data,
            headers=self.headers,
        )

    def chat_stream(
        self, agent_id: int, message: str = "please delegate", **form
    ) -> list[dict]:
        import json

        data = {"message": message, **{k: str(v) for k, v in form.items()}}
        events: list[dict] = []
        with self.tc.stream(
            "POST",
            f"/internal/apps/{self.app_id}/agents/{agent_id}/chat/stream",
            data=data,
            headers=self.headers,
        ) as resp:
            assert resp.status_code == 200, resp.read()
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    payload = line[len("data:") :].strip()
                    if payload and payload != "[DONE]":
                        try:
                            events.append(json.loads(payload))
                        except ValueError:
                            pass
        return events

    def upload_conversation_file(
        self, agent_id: int, conversation_id: int, name: str, content: bytes
    ) -> httpx.Response:
        return self.tc.post(
            f"/internal/apps/{self.app_id}/agents/{agent_id}/chat",
            data={"message": "attach", "conversation_id": str(conversation_id)},
            files={"files": (name, content, "text/plain")},
            headers=self.headers,
        )


def _cleanup(world) -> None:
    """Rows and folders this module added that the world's cascade does not reach."""
    from services.file_management_service import FileManagementService

    base = FileManagementService().tmp_base_folder
    with SessionLocal() as s:
        agent_ids = [
            r[0]
            for r in s.execute(
                text('SELECT agent_id FROM "Agent" WHERE app_id = :a'),
                {"a": world.app_id},
            )
        ]
        threads: list[str] = []
        if agent_ids:
            rows = list(
                s.execute(
                    text(
                        'SELECT agent_id, session_id, conversation_id FROM "Conversation" WHERE agent_id = ANY(:ids)'
                    ),
                    {"ids": agent_ids},
                )
            )
            threads = [f"thread_{aid}_{sid}" for aid, sid, _ in rows]
            for _, _, conversation_id in rows:  # received / uploaded conversation files
                shutil.rmtree(
                    os.path.join(base, "conversations", str(conversation_id)),
                    ignore_errors=True,
                )
            s.execute(
                text("DELETE FROM hitl_approval WHERE agent_id = ANY(:ids)"),
                {"ids": agent_ids},
            )
            s.execute(
                text("DELETE FROM agent_middlewares WHERE agent_id = ANY(:ids)"),
                {"ids": agent_ids},
            )
            for tbl in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                try:
                    with (
                        s.begin_nested()
                    ):  # a missing table must not discard the earlier deletes
                        s.execute(
                            text(f"DELETE FROM {tbl} WHERE thread_id = ANY(:t)"),
                            {"t": threads},
                        )
                except Exception:  # noqa: BLE001, S110 - table absent when memory was never used
                    pass
        s.execute(
            text("DELETE FROM a2a_connection WHERE app_id = :a"), {"a": world.app_id}
        )
        s.execute(
            text('DELETE FROM "Middleware" WHERE app_id = :a'), {"a": world.app_id}
        )
        s.commit()


@pytest.fixture
def e2e(a2a_committed_world, monkeypatch):
    """A running app (full lifespan), the committed world, the recorder and the patched client wiring."""
    import services.system_skills_seeder as seeder

    monkeypatch.setattr(seeder, "seed_system_skills", lambda _db: None)
    monkeypatch.setenv("A2A_ENABLED", "true")
    # Card/RPC/file URLs name the in-process host; https because the client's SSRF policy refuses plain http.
    monkeypatch.setenv("A2A_PUBLIC_BASE_URL", "https://testserver")
    clear_caches()

    from main import app

    world = a2a_committed_world
    rec = Recorder()
    with SessionLocal() as s:
        s.add(
            AppCollaborator(
                app_id=world.app_id,
                user_id=world.user_id,
                role=CollaborationRole.OWNER,
                invited_by=world.user_id,
                status=CollaborationStatus.ACCEPTED,
                accepted_at=datetime.now(),
            )
        )
        s.commit()

    def build_call(cfg):
        adapter = A2ASdkAdapter(AsgiHttpClientFactory(app, rec, cfg), cfg)
        return RemoteAgentCall(
            adapter,
            ContinuityStore(),
            OutgoingFileResolver(FileManagementService(), cfg),
            IncomingFileMaterializer(cfg, downloader=make_downloader(app, rec)),
            cfg,
        )

    monkeypatch.setattr(
        "services.a2a_client.tool_factory.build_remote_agent_call", build_call
    )

    original = AgentStreamingService.stream_agent_events

    async def dispatch(self, agent_id, message, file_references=None, *args, **kwargs):
        if agent_id == world.agent_public_id and rec.remote_script is not None:
            entry = {
                "message": message,
                "file_references": list(file_references or []),
                "user_context": kwargs.get("user_context")
                or (args[1] if len(args) > 1 else None),
                "conversation_id": kwargs.get("conversation_id"),
                "channel": kwargs.get("channel"),
            }
            rec.remote_calls.append(entry)
            async for event in rec.remote_script(entry, kwargs):
                yield event
            return
        async for event in original(
            self, agent_id, message, file_references, *args, **kwargs
        ):
            yield event

    monkeypatch.setattr(AgentStreamingService, "stream_agent_events", dispatch)

    # A fixed client address keeps this module's requests out of any other test's rate-limit bucket.
    env = None
    rate_limit_service.reset_for_tests()
    try:
        with TestClient(
            app, raise_server_exceptions=True, client=("203.0.113.77", 1)
        ) as tc:
            env = E2E(world, tc, rec, app, monkeypatch)
            # The remote's file registration only accepts paths under the platform tmp folder.
            env.out_dir = os.path.join(
                FileManagementService().tmp_base_folder,
                "e2e_remote_out",
                uuid.uuid4().hex,
            )
            yield env
    finally:
        try:
            if env is not None:
                shutil.rmtree(env.out_dir, ignore_errors=True)
            _cleanup(world)
        finally:
            rate_limit_service.reset_for_tests()
            clear_caches()


def done_event(text_: str, conversation_id, files_data=None) -> AgentStreamEvent:
    return AgentStreamEvent(
        "done",
        {"response": text_, "conversation_id": conversation_id, "files": []},
        extra={
            "structured": False,
            "parsed_response": None,
            "files_data": files_data or [],
            "conversation_id": conversation_id,
        },
    )


def echo_script(prefix: str = "REMOTE-SAYS"):
    """Remote script: answers ``<prefix> <message>``."""

    async def script(entry, kwargs):
        cid = entry["conversation_id"]
        reply = f"{prefix} {entry['message']}"
        yield AgentStreamEvent("metadata", {"conversation_id": cid})
        yield AgentStreamEvent("token", {"content": reply})
        yield done_event(reply, cid)

    return script
