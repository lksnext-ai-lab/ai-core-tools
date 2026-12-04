"""Integration tests for server-side delegation hop enforcement (step_014, FR-15, AC-29, AD-17).

Follows the fake-stream pattern of `test_executor_bridge.py`: the real executor and SDK
handler run against the test DB, `AgentStreamingService.stream_agent_events` is faked.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid

import pytest
from a2a.types import a2a_pb2 as pb

from services.a2a_server import executor as executor_module
from services.a2a_server.executor import MattinAgentExecutor
from services.agent_streaming_service import AgentStreamingService
from utils.a2a_client_config import get_a2a_client_config
from utils.a2a_hops import A2A_HOP_CONTEXT_KEY, A2A_HOP_METADATA_KEY

from .test_executor_bridge import (
    _ActiveGlobalRuntime,
    _build_scope,
    _context_for,
    _happy_path_fake,
    _response_text,
)

pytestmark = pytest.mark.integration

MAX_HOPS = 5


@pytest.fixture(autouse=True)
def _max_hops(monkeypatch):
    cfg = dataclasses.replace(get_a2a_client_config(), max_hops=MAX_HOPS)
    monkeypatch.setattr(executor_module, "get_a2a_client_config", lambda: cfg)


def _request_with_metadata(metadata: dict | None) -> pb.SendMessageRequest:
    """Builds the request through the real SDK `Message.metadata` Struct (numbers become floats)."""
    message = pb.Message(message_id=str(uuid.uuid4()), role=pb.ROLE_USER, parts=[pb.Part(text="hi")])
    if metadata is not None:
        message.metadata.update(metadata)
    return pb.SendMessageRequest(
        message=message, configuration=pb.SendMessageConfiguration(return_immediately=False)
    )


def _send(world, a2a_runtime_factory, metadata: dict | None):
    rt = a2a_runtime_factory(MattinAgentExecutor())
    scope = _build_scope(world, agent_id=world.agent_public_id, key_raw=world.key_1_raw)
    context = _context_for(scope)
    with _ActiveGlobalRuntime(rt):
        result = asyncio.run(rt.handler.on_message_send(_request_with_metadata(metadata), context))
    return result, scope


def _failed_text(task: pb.Task) -> str:
    return "".join(p.text for p in task.status.message.parts)


class TestHopPropagation:
    def test_absent_hop_propagates_zero(self, a2a_committed_world, a2a_runtime_factory, monkeypatch):
        calls: list = []
        monkeypatch.setattr(AgentStreamingService, "stream_agent_events", _happy_path_fake(calls))
        result, scope = _send(a2a_committed_world, a2a_runtime_factory, None)
        assert result.status.state == pb.TaskState.TASK_STATE_COMPLETED
        assert _response_text(result) == "Hello world"
        assert calls[0]["user_context"][A2A_HOP_CONTEXT_KEY] == 0
        assert isinstance(calls[0]["user_context"][A2A_HOP_CONTEXT_KEY], int)

    @pytest.mark.parametrize("hop", [3, MAX_HOPS])
    def test_valid_hop_reaches_user_context_as_int(
        self, a2a_committed_world, a2a_runtime_factory, monkeypatch, hop
    ):
        calls: list = []
        monkeypatch.setattr(AgentStreamingService, "stream_agent_events", _happy_path_fake(calls))
        result, _ = _send(a2a_committed_world, a2a_runtime_factory, {A2A_HOP_METADATA_KEY: hop})
        assert result.status.state == pb.TaskState.TASK_STATE_COMPLETED
        value = calls[0]["user_context"][A2A_HOP_CONTEXT_KEY]
        assert value == hop and isinstance(value, int)


class TestHopRefusal:
    @pytest.mark.parametrize(
        "hop",
        [MAX_HOPS + 1, 1000, "x", 2.5, True, False, -1, None, {"a": 1}, [1]],
        ids=["over", "huge", "str", "float", "true", "false", "negative", "null", "dict", "list"],
    )
    def test_over_limit_or_malformed_hop_is_refused(
        self, a2a_committed_world, a2a_runtime_factory, monkeypatch, hop
    ):
        calls: list = []
        monkeypatch.setattr(AgentStreamingService, "stream_agent_events", _happy_path_fake(calls))
        result, scope = _send(a2a_committed_world, a2a_runtime_factory, {A2A_HOP_METADATA_KEY: hop})
        assert result.status.state == pb.TaskState.TASK_STATE_FAILED
        assert _failed_text(result) == "Delegation hop limit reached"
        assert calls == []  # streaming service never called: no binding, no agent run
        assert scope.request_log.outcome == "hop_limit"
        assert scope.request_log.conversation_id is None  # refused before context binding


class TestHopLimitSettings:
    def _with_cfg(self, monkeypatch, **changes):
        cfg = dataclasses.replace(get_a2a_client_config(), **changes)
        monkeypatch.setattr(executor_module, "get_a2a_client_config", lambda: cfg)

    def test_max_hops_zero_allows_direct_calls_only(
        self, a2a_committed_world, a2a_runtime_factory, monkeypatch
    ):
        self._with_cfg(monkeypatch, max_hops=0)
        calls: list = []
        monkeypatch.setattr(AgentStreamingService, "stream_agent_events", _happy_path_fake(calls))
        ok, _ = _send(a2a_committed_world, a2a_runtime_factory, {A2A_HOP_METADATA_KEY: 0})
        assert ok.status.state == pb.TaskState.TASK_STATE_COMPLETED
        refused, scope = _send(a2a_committed_world, a2a_runtime_factory, {A2A_HOP_METADATA_KEY: 1})
        assert refused.status.state == pb.TaskState.TASK_STATE_FAILED
        assert scope.request_log.outcome == "hop_limit"

    def test_enforced_even_when_client_disabled(
        self, a2a_committed_world, a2a_runtime_factory, monkeypatch
    ):
        # The server-side guard protects inbound calls; it must not depend on the outbound client switch.
        self._with_cfg(monkeypatch, enabled=False, max_hops=MAX_HOPS)
        calls: list = []
        monkeypatch.setattr(AgentStreamingService, "stream_agent_events", _happy_path_fake(calls))
        result, scope = _send(
            a2a_committed_world, a2a_runtime_factory, {A2A_HOP_METADATA_KEY: MAX_HOPS + 1}
        )
        assert result.status.state == pb.TaskState.TASK_STATE_FAILED
        assert calls == []
        assert scope.request_log.outcome == "hop_limit"
