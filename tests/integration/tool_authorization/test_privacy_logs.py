"""AC-18: no argument value ever leaves the policy layer (step_013).

A unique marker is the value of a ruled argument of a denied call. It must not appear in any log record of any
logger, in the ``tool_denied`` / ``tool_end`` / ``error`` SSE events (``tool_start`` is the model's own request and
is not part of this contract), in the metrics payload or in the ``agent_tool_call`` rows. The ``tool_policy.decision``
line carries the identifiers an operator needs.
"""
import asyncio
import json
import re
import uuid

import pytest
from langchain_core.messages import AIMessage

from models.agent_tool_call import AgentToolCall
from tests.integration._eos_enforcement_helpers import SessionProxy, sse_events
from tests.integration.tool_authorization._support import FAKE_TOOL, QueryArgs, build_agent, tool_call

pytestmark = pytest.mark.integration

MARKER = "ZX9-UNIQUE-MARKER-7f3a1c"
POLICY = {"default": "deny", "mode": "enforce",
          "tools": {FAKE_TOOL: {"args": {"q": {"type": "one_of", "values": ["alpha", "beta"]}}}}}


def test_the_argument_value_appears_nowhere_and_the_decision_line_has_the_identifiers(
    client, db, rig, fake_app, owner_headers, all_logs, monkeypatch
):
    built = build_agent(db, rig, fake_app, policy=POLICY, tool_schema=QueryArgs,
                        script=[tool_call(FAKE_TOOL, {"q": MARKER}), AIMessage(content="done")])
    app_id = fake_app.app_id
    db.commit()

    resp = client.post(f"/internal/apps/{app_id}/agents/{built.agent_id}/chat/stream",
                       data={"message": "hi"}, headers=owner_headers)

    assert resp.status_code == 200, resp.text
    assert rig.executed == []
    events = sse_events(resp.text)
    watched = [e for e in events if e["type"] in ("tool_denied", "tool_end", "error")]
    denied = [e["data"] for e in events if e["type"] == "tool_denied"]
    assert len(denied) == 1 and denied[0]["field"] == "q" and denied[0]["code"] == "constraint_violation"
    assert any(e["type"] == "tool_end" for e in watched)
    assert MARKER not in json.dumps(watched)

    # decision line: operator-facing identifiers, no value
    lines = all_logs.decision_lines()
    assert len(lines) == 1, lines
    line = lines[0]
    assert f"agent_id={built.agent_id} " in line and f"app_id={app_id} " in line
    assert f"tool='{FAKE_TOOL}'" in line and "error_type=constraint_violation" in line and "field='q'" in line
    assert re.search(r"warrant_id=(?!None)\S+ ", line), line
    assert f"ref={denied[0]['ref']}" in line

    # no logger, at any level, ever saw the value
    leaked = [ln for ln in all_logs.lines if MARKER in ln]
    assert leaked == []

    # metrics: payload and persisted rows
    (payload,) = rig.wait_payloads(1)
    assert MARKER not in json.dumps(payload, default=str)
    monkeypatch.setattr("db.database.SessionLocal", lambda: SessionProxy(db))
    asyncio.run(rig.real_persist(payload))  # the real writer, on the test session
    rows = db.query(AgentToolCall).filter(AgentToolCall.event_id == uuid.UUID(payload["event"]["event_id"])).all()
    assert [(r.tool_name, r.status.value, r.policy_reason) for r in rows] == [(FAKE_TOOL, "DENIED", "constraint_violation")]
    assert MARKER not in repr([(r.tool_name, r.error_message, r.policy_reason) for r in rows])
