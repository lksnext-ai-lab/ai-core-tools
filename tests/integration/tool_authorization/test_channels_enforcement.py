"""AC-17: a policy is enforced on every channel, with the real stack (step_013).

Policy: ``default=deny, mode=enforce`` and ``fake_search`` allowed only with ``k <= 5``. The scripted model asks for
``fake_search(k=9)``: the tool must not run (counter), the turn continues, the model receives a ``ToolMessage``
carrying a ``ref`` and the channel reports the denial with the detail its audience may see:

* playground (members): JSON + SSE ``tool_denied`` with ``code`` / ``field``;
* ``/public/v1`` chat (JSON + SSE): ``tool_denied`` reduced to ``tool_call_id`` / ``tool`` / ``ref``;
* MCP server ``tools/call``: the answer carries no error and no policy detail.
"""
import re
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage

from tests.integration._eos_enforcement_helpers import SessionProxy, api_key_headers, sse_events
from tests.integration.tool_authorization._support import (
    DENIED_PREFIX, ENFORCE_POLICY, FAKE_TOOL, OBSERVE_POLICY, build_agent, mcp_server_exposing, tool_call,
)

pytestmark = pytest.mark.integration

REF_RE = re.compile(r"\(ref: ([A-Za-z0-9_-]+)\)")


def _script(k: int):
    return [tool_call(FAKE_TOOL, {"k": k}), AIMessage(content="done")]


def _chat(client, headers, app_id, agent_id, stream=False):
    suffix = "/chat/stream" if stream else "/chat"
    return client.post(f"/internal/apps/{app_id}/agents/{agent_id}{suffix}", data={"message": "hi"},
                       headers=headers)


def _public(client, headers, app_id, agent_id, stream=False):
    suffix = "/call/stream" if stream else "/call"
    return client.post(f"/public/v1/app/{app_id}/chat/{agent_id}{suffix}", data={"message": "hi"}, headers=headers)


def _ref_of(model) -> str:
    denials = model.denials()
    assert len(denials) == 1, denials
    return REF_RE.search(denials[0]).group(1)


def _tool_call_rows(payload):
    return {(tc["tool_name"], tc["status"], tc.get("policy_reason"), bool(tc.get("policy_would_deny")))
            for tc in payload["tool_calls"]}


class TestPlayground:
    def test_json_denies_without_running_and_continues(self, client, db, rig, fake_app, owner_headers):
        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=_script(9))
        app_id = fake_app.app_id
        db.commit()

        resp = _chat(client, owner_headers, app_id, built.agent_id)

        assert resp.status_code == 200, resp.text
        assert resp.json()["response"] == "done"
        assert rig.executed == []
        assert built.model.cursor[0] == 2  # the model was called again with the denial
        _ref_of(built.model)
        (payload,) = rig.wait_payloads(1)
        assert payload["event"]["status"] == "SUCCESS"
        assert (FAKE_TOOL, "DENIED", "constraint_violation", False) in _tool_call_rows(payload)

    def test_json_allowed_call_runs_once(self, client, db, rig, fake_app, owner_headers):
        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=_script(3))
        app_id = fake_app.app_id
        db.commit()

        resp = _chat(client, owner_headers, app_id, built.agent_id)

        assert resp.status_code == 200, resp.text
        assert rig.executed == [(FAKE_TOOL, {"k": 3, "q": "x"})]
        assert built.model.denials() == []

    def test_stream_emits_tool_denied_with_code_and_field(self, client, db, rig, fake_app, owner_headers):
        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=_script(9))
        app_id = fake_app.app_id
        db.commit()

        resp = _chat(client, owner_headers, app_id, built.agent_id, stream=True)

        assert resp.status_code == 200, resp.text
        events = sse_events(resp.text)
        denied = [e["data"] for e in events if e["type"] == "tool_denied"]
        assert len(denied) == 1, [e["type"] for e in events]
        d = denied[0]
        assert d["tool"] == FAKE_TOOL and d["tool_call_id"] == "call_1"
        assert d["code"] == "constraint_violation" and d["field"] == "k"
        assert d["mode"] == "enforce" and d["enforced"] is True
        assert d["ref"] == _ref_of(built.model)
        assert any(e["type"] == "tool_end" and e["data"].get("outcome") == "denied" for e in events)
        assert any(e["type"] == "done" for e in events)
        assert not any(e["type"] == "error" for e in events)
        assert rig.executed == []

    def test_observe_mode_runs_the_tool_and_members_see_a_would_deny(
        self, client, db, rig, fake_app, owner_headers
    ):
        built = build_agent(db, rig, fake_app, policy=OBSERVE_POLICY, script=_script(9))
        app_id = fake_app.app_id
        db.commit()

        resp = _chat(client, owner_headers, app_id, built.agent_id, stream=True)

        events = sse_events(resp.text)
        denied = [e["data"] for e in events if e["type"] == "tool_denied"]
        assert len(denied) == 1 and denied[0]["enforced"] is False and denied[0]["mode"] == "observe"
        assert rig.executed == [(FAKE_TOOL, {"k": 9, "q": "x"})]  # observe never blocks
        assert built.model.denials() == []
        (payload,) = rig.wait_payloads(1)
        assert (FAKE_TOOL, "SUCCESS", "constraint_violation", True) in _tool_call_rows(payload)


class TestPublicApi:
    def test_json_denies_without_running_and_continues(self, client, db, rig, fake_app, fake_user):
        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=_script(9))
        headers = api_key_headers(db, fake_app, fake_user)
        app_id = fake_app.app_id
        db.commit()

        resp = _public(client, headers, app_id, built.agent_id)

        assert resp.status_code == 200, resp.text
        assert resp.json()["response"] == "done"
        assert rig.executed == []
        _ref_of(built.model)

    def test_stream_tool_denied_is_reduced_to_the_ref(self, client, db, rig, fake_app, fake_user):
        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=_script(9))
        headers = api_key_headers(db, fake_app, fake_user)
        app_id = fake_app.app_id
        db.commit()

        resp = _public(client, headers, app_id, built.agent_id, stream=True)

        assert resp.status_code == 200, resp.text
        events = sse_events(resp.text)
        denied = [e["data"] for e in events if e["type"] == "tool_denied"]
        assert len(denied) == 1, [e["type"] for e in events]
        assert set(denied[0]) == {"tool_call_id", "tool", "ref"}
        assert denied[0]["ref"] == _ref_of(built.model)
        assert any(e["type"] == "done" for e in events)
        assert rig.executed == []

    def test_stream_observe_mode_sends_no_tool_denied_to_outsiders(self, client, db, rig, fake_app, fake_user):
        built = build_agent(db, rig, fake_app, policy=OBSERVE_POLICY, script=_script(9))
        headers = api_key_headers(db, fake_app, fake_user)
        app_id = fake_app.app_id
        db.commit()

        resp = _public(client, headers, app_id, built.agent_id, stream=True)

        events = sse_events(resp.text)
        assert not any(e["type"] == "tool_denied" for e in events)
        assert rig.executed == [(FAKE_TOOL, {"k": 9, "q": "x"})]


class TestMcpServer:
    @pytest.mark.asyncio
    async def test_tools_call_denies_without_running_and_answers_normally(self, db, rig, fake_app):
        from mcp_handler import server_handler as module

        built = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY, script=_script(9), is_tool=True)
        server = mcp_server_exposing(db, fake_app, built.agent_id)
        handler = module.MCPServerHandler(server.server_id, server.name, fake_app.app_id)

        with patch.object(module, "SessionLocal", return_value=SessionProxy(db)):
            response = await handler.handle_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "policy_tool", "arguments": {"message": "hi"}},
            })

        assert "error" not in response, response
        result = response["result"]
        assert result["isError"] is False
        assert result["content"] == [{"type": "text", "text": "done"}]
        assert rig.executed == []
        assert len(built.model.denials()) == 1
        assert built.model.denials()[0].startswith(DENIED_PREFIX)
