"""AC-13: an unusable stored policy fails closed on every channel, never running the tool (step_013).

Two causes, with the real stack and real rows (the invalid config is written straight into the table, skipping the
validator):

* ``invalid``: the stored config no longer validates -> 409 ``TOOL_POLICY_INVALID``;
* ``unavailable``: the config is fine but the engine cannot load -> 503 ``TOOL_POLICY_UNAVAILABLE`` + ``Retry-After``.

Per channel: playground JSON (HTTP status + code), playground SSE (one ``error`` event, lowercase ``data.code``),
public API JSON/SSE, MCP (``isError``), A2A (error event sanitized to a fixed text) and scheduled task (run
``failed``, the agent invoked once = no retry). In every case the fake tool never runs, the model is never called and
exactly one ERROR metrics event is written (also on the non-streaming path).
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage

from tests.integration._eos_enforcement_helpers import SessionProxy, api_key_headers, sse_events
from tests.integration.routers.internal._eos_helpers import make_task
from tests.integration.tool_authorization._support import (
    ENFORCE_POLICY, FAKE_TOOL, INVALID_POLICY, build_agent, mcp_server_exposing, tool_call,
)
from utils.tool_policy_errors import TOOL_POLICY_INVALID_MESSAGE, TOOL_POLICY_UNAVAILABLE_MESSAGE

pytestmark = pytest.mark.integration

VARIANTS = {
    "invalid": SimpleNamespace(status=409, code="TOOL_POLICY_INVALID", kind="tool_policy_invalid",
                               message=TOOL_POLICY_INVALID_MESSAGE, retry_after=None,
                               a2a="The agent's tool permissions are misconfigured."),
    "unavailable": SimpleNamespace(status=503, code="TOOL_POLICY_UNAVAILABLE", kind="tool_policy_unavailable",
                                   message=TOOL_POLICY_UNAVAILABLE_MESSAGE, retry_after="30",
                                   a2a="The agent's tool permissions cannot be applied right now."),
}


@pytest.fixture(params=sorted(VARIANTS))
def broken(request, db, rig, fake_app):
    """An agent whose policy cannot be applied, for each of the two causes."""
    variant = VARIANTS[request.param]
    script = [tool_call(FAKE_TOOL, {"k": 1}), AIMessage(content="done")]
    if request.param == "invalid":
        built = build_agent(db, rig, fake_app, policy=INVALID_POLICY, script=script, is_tool=True)
    else:
        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=script, is_tool=True)
        request.getfixturevalue("engine_down")
    return SimpleNamespace(v=variant, built=built, app_id=fake_app.app_id, app=fake_app)


def _assert_nothing_ran(rig, broken):
    assert rig.executed == []
    assert broken.built.model.seen == []  # the LLM was never reached


def _assert_one_error_metric(rig, broken):
    rig.wait_payloads(1)
    payloads = rig.settle()
    assert len(payloads) == 1, [p["event"]["status"] for p in payloads]
    event = payloads[0]["event"]
    assert event["status"] == "ERROR"
    assert event["error_code"] == broken.v.code
    assert event["error_message"] == broken.v.message
    assert payloads[0]["tool_calls"] == []


class TestPlayground:
    def test_json_is_409_or_503_with_a_fixed_message(self, client, db, rig, broken, owner_headers):
        db.commit()

        resp = client.post(f"/internal/apps/{broken.app_id}/agents/{broken.built.agent_id}/chat",
                           data={"message": "hi"}, headers=owner_headers)

        assert resp.status_code == broken.v.status, resp.text
        body = resp.json()
        assert body == {"detail": broken.v.message, "error_code": broken.v.code}
        assert resp.headers.get("Retry-After") == broken.v.retry_after
        assert FAKE_TOOL not in resp.text and "bogus" not in resp.text
        _assert_nothing_ran(rig, broken)
        _assert_one_error_metric(rig, broken)  # also on the non-streaming path

    def test_stream_emits_a_single_error_event_with_the_lowercase_code(
        self, client, db, rig, broken, owner_headers
    ):
        db.commit()

        resp = client.post(f"/internal/apps/{broken.app_id}/agents/{broken.built.agent_id}/chat/stream",
                           data={"message": "hi"}, headers=owner_headers)

        assert resp.status_code == 200, resp.text
        events = sse_events(resp.text)
        errors = [e for e in events if e["type"] == "error"]
        assert len(errors) == 1, [e["type"] for e in events]
        assert errors[0]["data"] == {"message": broken.v.message, "code": broken.v.kind}
        assert not any(e["type"] in ("token", "tool_start", "tool_end", "tool_denied", "done") for e in events)
        _assert_nothing_ran(rig, broken)
        _assert_one_error_metric(rig, broken)


class TestPublicApi:
    def test_json_is_409_or_503(self, client, db, rig, broken, fake_user):
        headers = api_key_headers(db, broken.app, fake_user)
        db.commit()

        resp = client.post(f"/public/v1/app/{broken.app_id}/chat/{broken.built.agent_id}/call",
                           data={"message": "hi"}, headers=headers)

        assert resp.status_code == broken.v.status, resp.text
        assert resp.json() == {"detail": broken.v.message, "error_code": broken.v.code}
        assert resp.headers.get("Retry-After") == broken.v.retry_after
        _assert_nothing_ran(rig, broken)
        _assert_one_error_metric(rig, broken)

    def test_stream_emits_a_single_error_event(self, client, db, rig, broken, fake_user):
        headers = api_key_headers(db, broken.app, fake_user)
        db.commit()

        resp = client.post(f"/public/v1/app/{broken.app_id}/chat/{broken.built.agent_id}/call/stream",
                           data={"message": "hi"}, headers=headers)

        assert resp.status_code == 200, resp.text
        errors = [e for e in sse_events(resp.text) if e["type"] == "error"]
        assert len(errors) == 1
        assert errors[0]["data"]["code"] == broken.v.kind
        _assert_nothing_ran(rig, broken)
        _assert_one_error_metric(rig, broken)


class TestMcpChannel:
    @pytest.mark.asyncio
    async def test_tools_call_returns_an_is_error_result_with_the_fixed_message(self, db, rig, broken):
        from mcp_handler import server_handler as module

        server = mcp_server_exposing(db, broken.app, broken.built.agent_id)
        handler = module.MCPServerHandler(server.server_id, server.name, broken.app_id)

        with patch.object(module, "SessionLocal", return_value=SessionProxy(db)):
            response = await handler.handle_request({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "policy_tool", "arguments": {"message": "hi"}},
            })

        assert "error" not in response, response
        result = response["result"]
        assert result["isError"] is True
        assert result["content"] == [{"type": "text", "text": broken.v.message}]
        _assert_nothing_ran(rig, broken)


class TestA2AChannel:
    @pytest.mark.asyncio
    async def test_error_event_is_sanitized_to_a_fixed_text(self, db, rig, broken, fake_app):
        from models.hitl_approval import ApprovalChannel
        from services.a2a_server.output_mapper import sanitize_error
        from services.agent_streaming_service import AgentStreamingService

        user_context = {"app_id": broken.app_id, "api_key_id": None, "oauth": False,
                        "caller_type_override": "A2A"}

        events = [
            ev async for ev in AgentStreamingService(db).stream_agent_events(
                agent_id=broken.built.agent_id, message="hi", file_references=[], user_context=user_context,
                db=db, channel=ApprovalChannel.A2A,
            )
        ]

        errors = [ev for ev in events if ev.type == "error"]
        assert len(errors) == 1, [ev.type for ev in events]
        assert errors[0].extra["error_kind"] == broken.v.kind
        assert errors[0].extra["error_code"] == broken.v.code
        assert sanitize_error(errors[0].extra) == broken.v.a2a
        _assert_nothing_ran(rig, broken)


class TestScheduledTaskChannel:
    @pytest.mark.asyncio
    async def test_run_fails_without_retry(self, db, rig, broken, fake_app, fake_user):
        from models.scheduled_task import ScheduledTaskRun
        from scheduling import periodic_agent_task as module

        agent = SimpleNamespace(agent_id=broken.built.agent_id)
        task = make_task(db, fake_app, agent, fake_user.user_id)
        invoke = AsyncMock(side_effect=module._invoke_agent)  # the real agent execution, counted

        with patch.object(module, "SessionLocal", return_value=SessionProxy(db)), \
                patch.object(module, "invoke_agent_step", new=invoke):
            result = await module._run_scheduled_task(datetime.now(timezone.utc), task.id)

        assert invoke.await_count == 1  # both reasons are non-retryable
        assert result["error_code"] == broken.v.code
        runs = db.query(ScheduledTaskRun).filter(ScheduledTaskRun.scheduled_task_id == task.id).all()
        assert len(runs) == 1
        assert runs[0].status == "failed"
        assert runs[0].error_summary == broken.v.message
        assert runs[0].output_text is None
        _assert_nothing_ran(rig, broken)
