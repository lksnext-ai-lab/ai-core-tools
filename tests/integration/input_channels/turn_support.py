"""Fixtures and helpers of the turn-processing tests (step_018).

Real PostgreSQL rows created through the public webhook (``hook`` fixture, real ``teams_bot`` provider), the Bot
Connector simulated with ``httpx.MockTransport`` (``ReplyServer``) and the agent replaced by ``FakeAgentService``.
The step functions are chained by hand in the order of the AD-7 workflow, without DBOS (``run_turn``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest
from services.input_channels import agent_turn, reply_sender, turn_processor
from services.input_channels.step_results import (
    AgentTurnResult,
    BeginAction,
    ReplyOutcome,
)
from services.input_channels.workflow_port import workflow_id_for

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.webhook_support import Hook

REPLY_HOST = "smba.trafficmanager.net"


class ReplyServer:
    """The Bot Connector. ``script`` holds the next responses (a Response, or an exception to raise); the default is 200."""

    def __init__(self, hook: Hook) -> None:
        self.hook = hook
        self.requests: list[SimpleNamespace] = []
        self.script: list[httpx.Response | Exception] = []
        self.default = httpx.Response(200, json={"id": "reply-1"})
        self.on_request: Callable[[SimpleNamespace], None] | None = None
        hook.env.mock_http(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        served = self.hook.fake.handle(request)
        if served is not None:
            return served
        if request.url.host != REPLY_HOST:
            return httpx.Response(599)
        item = SimpleNamespace(
            path=request.url.path, body=json.loads(request.content or b"{}")
        )
        self.requests.append(item)
        if self.on_request is not None:
            self.on_request(item)
        # The script is for replies; the typing indicator (sent while the agent runs) always gets the default.
        is_reply = item.body.get("type") == "message"
        action = self.script.pop(0) if (self.script and is_reply) else self.default
        if isinstance(action, Exception):
            raise action
        return action

    @property
    def replies(self) -> list[str]:
        return [
            r.body["text"] for r in self.requests if r.body.get("type") == "message"
        ]

    @property
    def typing(self) -> list[SimpleNamespace]:
        return [r for r in self.requests if r.body.get("type") == "typing"]

    @property
    def token_requests(self) -> int:
        return len([r for r in self.hook.fake.requests if r[1] == "POST"])


class FakeAgentService:
    """Stands in for ``AgentExecutionService``: records the call, returns ``result`` or raises ``error``."""

    calls: ClassVar[list[dict[str, Any]]] = []
    result: ClassVar[Any] = {"response": "agent answer", "files_data": []}
    error: ClassVar[Exception | None] = None
    on_call: ClassVar[Callable[[dict[str, Any]], None] | None] = None
    gate: ClassVar[Callable[[], Awaitable[None]] | None] = None

    async def execute_agent_chat_with_file_refs(self, **kwargs: Any) -> Any:
        type(self).calls.append(kwargs)
        if type(self).gate is not None:
            await type(self).gate()
        if type(self).on_call is not None:
            type(self).on_call(kwargs)
        if type(self).error is not None:
            raise type(self).error
        return type(self).result


@pytest.fixture
def agent(monkeypatch):
    FakeAgentService.calls = []
    FakeAgentService.result = {"response": "agent answer", "files_data": []}
    FakeAgentService.error = None
    FakeAgentService.on_call = None
    FakeAgentService.gate = None
    monkeypatch.setattr(agent_turn, "AgentExecutionService", FakeAgentService)
    return FakeAgentService


@pytest.fixture
def server(hook):
    return ReplyServer(hook)


@pytest.fixture
def sleeps(monkeypatch):
    """Records the Retry-After wait of ``reply_sender`` (its injectable sleeper) without waiting."""
    waited: list[float] = []

    async def fake_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(reply_sender, "_sleeper", fake_sleep)
    return waited


_WORKFLOW_IDS: dict[int, str] = {}  # remembered so a deleted event can still be begun


def workflow_id_of(event_id: int) -> str:
    if event_id in _WORKFLOW_IDS:
        return _WORKFLOW_IDS[event_id]
    ev = row(event_id)
    _WORKFLOW_IDS[event_id] = workflow_id_for(ev.input_channel_id, ev.event_key_hash)
    return _WORKFLOW_IDS[event_id]


def begin_event(event_id: int):
    """``turn_processor.begin_event`` with the event's own workflow id (what the DBOS step passes)."""
    return turn_processor.begin_event(event_id, workflow_id_of(event_id))


def arun(coro):
    return asyncio.run(coro)


def post_event(hook: Hook, payload: dict | None = None) -> int:
    """Ingest one message through the webhook; the id of the new event."""
    before = {e.id for e in hook.events()}
    assert hook.post(payload).status_code == 200
    (new,) = [e for e in hook.events() if e.id not in before]
    return new.id


def run_turn(event_id: int) -> SimpleNamespace:
    """begin -> [agent -> send parts] -> finish, in the order of the AD-7 workflow (what step_019 will wire).

    The final status comes from ``final_status_for`` fed with the step results only, as the workflow does.
    """

    async def pipeline() -> SimpleNamespace:
        begin = await begin_event(event_id)
        results: list[reply_sender.PartResult] = []
        turn = AgentTurnResult(0)
        if begin.action is BeginAction.RUN:
            turn = await turn_processor.run_agent_for_event(event_id)
        if begin.action is not BeginAction.STOP:
            count = turn.parts if begin.action is BeginAction.RUN else 1
            for i in range(count):
                results.append(await reply_sender.send_part(event_id, i))
                if results[-1].outcome is not ReplyOutcome.ACCEPTED:
                    break
            status, code = turn_processor.final_status_for(
                results,
                begin,
                turn if begin.action is BeginAction.RUN else None,
            )
            await turn_processor.finish_event(event_id, status, code)
        return SimpleNamespace(
            begin=begin.action.value,
            parts=turn.parts,
            results=[r.outcome.value for r in results],
            turn=turn,
        )

    return arun(pipeline())


def assert_no_payload(event_id: int) -> None:
    ev = row(event_id)
    assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)
