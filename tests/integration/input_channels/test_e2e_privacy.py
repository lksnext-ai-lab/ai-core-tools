"""End to end privacy scan of a complete group flow (AC-33, AC-43, AC-44, NFR-8).

One flow through the real webhook, real PostgreSQL and a REAL DBOS (a group message that waits on a blocked
simulated agent, then is answered), with known unique needles: the message text, the sender's visible name, the
sender's ``aadObjectId`` and Teams id, the external conversation id, the bearer token and the Entra access token, the
client secret and the agent's answer. Afterwards none of them may be in:

* any log record of any logger at DEBUG (tracebacks and ``extra=`` fields included, the API reads run inside the capture),
* the metrics event the real service would write for that turn (``build_metrics_payload`` over the exact
  ``user_context`` and ``message`` the channel passed to the agent),
* any column of ``input_channel_event`` once terminal (``pending_text`` / ``pending_reply`` / ``reply_ref`` are NULL),
  nor of the thread, link, conversation and channel status columns,
* ``dbos.workflow_status`` / ``dbos.operation_outputs`` / ``workflow_events`` / ``notifications`` / ``streams`` (also
  while the agent is blocked),
* any answer of the internal API (list, detail, providers, agent options) outside ``public_config``, where the
  tenant id and the bot app id legitimately live (the test asserts the tenant is there and only there).

Every needle is also checked percent-encoded. A second test makes the simulated agent raise an error that carries the
needles and runs the same scans.

Correlation id, channel id and ``outcome`` DO appear in the logs. While the simulated agent is blocked the sanitised
display name IS in ``pending_text`` (it must be: the agent has not received it yet), and the test asserts it.

Memory (AC-39 end of the chain): the real ``AgentExecutionService`` is replaced (the double records its arguments),
so no LangGraph checkpoint is written. The persisted human message of a real run is exactly the ``message`` argument,
so the test asserts that the name reaches the agent inside it (``[sender: <name>]``); a checkpoint read is not
possible with the executor patched.
"""

from __future__ import annotations

import base64
import json
import logging
import pickle
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from services.agent_metrics_recorder import build_metrics_payload

from tests.integration.input_channels.dbos_flow_support import (
    Gate,
    leaks_in,
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.e2e_support import (
    GROUP,
    activity,
    capture_debug_logs,
    channel_state_rows,
    dump,
    event_rows,
    needles_in,
    needles_in_text,
    owner_headers_of,
    remove_collaborators,
    send,
    unique,
    variants,
)
from tests.integration.input_channels.runtime_support import row
from tests.support.connectors import teams_bot_fakes as tb
from tests.support.dbos_runtime import (
    operation_rows,
    table_rows,
    wait_until,
    workflow_rows,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def owner(flow):
    headers = owner_headers_of(flow)
    yield headers
    remove_collaborators(flow.ids["app"])


def _api_get(flow, headers) -> list[dict]:
    app = flow.ids["app"]
    base = f"/internal/apps/{app}"
    paths = [
        f"{base}/input-channels",
        f"{base}/input-channels/{flow.channel_id}",
        f"{base}/input-channel-providers",
        f"{base}/input-channels/agent-options",
    ]
    bodies = []
    for path in paths:
        response = flow.client.get(path, headers=headers)
        assert response.status_code == 200, (path, response.status_code)
        bodies.append(response.json())
    return bodies


def _without_public_config(value):
    """The JSON with every ``public_config`` removed (it legitimately holds the tenant id and the bot app id)."""
    if isinstance(value, dict):
        return {k: _without_public_config(v) for k, v in value.items() if k != "public_config"}
    if isinstance(value, list):
        return [_without_public_config(v) for v in value]
    return value


def _dbos_rows(channel_id: int) -> list[dict]:
    prefix = f"input-channel-event-{channel_id}-"
    rows = workflow_rows(prefix) + operation_rows(prefix)
    for table in ("workflow_events", "workflow_events_history", "streams", "notifications"):
        rows += table_rows(table, prefix)
    return rows


class Needles:
    """Unique needles of one flow, each also percent-encoded."""

    def __init__(self) -> None:
        self.text, self.name = unique("e2e-text"), unique("Zelda-Visible")
        self.aad, self.sender_id = unique("aad-e2e"), unique("29:e2e-sender")
        self.conversation = unique("19:e2e-conv") + "@thread.v2"
        self.answer = unique("e2e-answer")
        self.bearer = tb.make_token(extra={"jti": unique("jti")})
        base = (
            self.text,
            self.name,
            self.aad,
            self.sender_id,
            self.conversation,
            self.answer,
            self.bearer,
            self.bearer.rsplit(".", 1)[-1],  # the signature segment on its own
            tb.ACCESS_TOKEN,
            tb.SECRET,
            tb.SERVICE_URL,
            "smba.trafficmanager.net",
            tb.TENANT_ID,
        )
        self.all = tuple(dict.fromkeys(v for n in base for v in variants(n)))


def _post(flow, n: Needles) -> int:
    return send(
        flow,
        activity(
            flow,
            n.text,
            kind=GROUP,
            conversation=n.conversation,
            name=n.name,
            aad=n.aad,
            sender_id=n.sender_id,
        ),
        token=n.bearer,
    )


def _assert_database_and_dbos_clean(flow, n: Needles, event_id: int) -> None:
    final = row(event_id)
    assert (final.pending_text, final.pending_reply, final.reply_ref) == (None, None, None)
    state = channel_state_rows(flow.channel_id)
    assert state, "the scan sees the rows"
    assert needles_in(state, n.all) == []
    dbos = _dbos_rows(flow.channel_id)
    assert dbos and leaks_in(dbos, n.all) == []


def test_the_scanners_find_a_needle_in_every_shape_it_may_be_stored_in():
    """Positive controls: a base64-encoded pickle and a percent-encoded copy are detected (DBOS stores pickles)."""
    needle = unique("control-needle")
    blob = base64.b64encode(pickle.dumps({"error": f"boom {needle}"})).decode()
    assert leaks_in([{"output": blob}], (needle,)) == [("output", needle)]
    assert leaks_in([{"output": pickle.dumps(needle)}], (needle,)) == [("output", needle)]
    encoded = "a%20b%3A" + variants(needle + " x:y")[1]
    assert needles_in_text(encoded, variants(needle + " x:y")) == [variants(needle + " x:y")[1]]
    assert needles_in([{"c": json.dumps({"v": needle})}], (needle,)) == [("c", needle)]


def test_a_full_group_flow_leaves_no_message_data_anywhere_and_keeps_the_ids_that_correlate(
    flow, agent, server, owner
):
    n = Needles()
    metrics: list[dict] = []
    gate = Gate()
    agent.gate = gate
    agent.result = {"response": n.answer, "files_data": []}

    def record_metrics(kwargs: dict) -> None:
        # The metrics event the real service would persist for this exact call (pure builder, no database).
        metrics.append(
            build_metrics_payload(
                event_id=unique("metrics-event"),
                fresh_agent=SimpleNamespace(app_id=flow.ids["app"], agent_id=flow.ids["agent"]),
                user_context=kwargs["user_context"],
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
                duration_ms=1,
                status="SUCCESS",
                error_code=None,
                error_message=None,
                result={"response": n.answer},
                image_files=[],
                message=kwargs["message"],
            )
        )

    agent.on_call = record_metrics
    api: list[dict] = []

    with capture_debug_logs() as logs:
        logging.getLogger("e2e.control").warning("control line %s", n.text)  # the capture is live
        event_id = _post(flow, n)
        assert gate.entered.wait(30)

        # --- while the agent is blocked: the sanitised name IS in pending_text (the agent has not seen it yet)
        blocked = row(event_id)
        assert blocked.status == "running"
        assert blocked.pending_text == f"[sender: {n.name}]\n{n.text}"
        # The agent receives the same string, and that is what a real run persists in the conversation memory.
        assert agent.calls[0]["message"] == f"[sender: {n.name}]\n{n.text}"
        mid_flight = _dbos_rows(flow.channel_id)
        assert mid_flight and leaks_in(mid_flight, n.all) == []

        gate.release.set()
        assert wait_terminal(flow, event_id) == "replied"
        assert wait_workflow_of(flow, event_id) == "SUCCESS"
        wait_until(lambda: server.replies == [n.answer], 20, "the answer was sent")
        api = _api_get(flow, owner)  # the API reads run inside the capture too

    # --- logs: positive control first, then the scan, then what MUST be there
    blob = "\n".join(logs)
    assert n.text in blob, "positive control: the capture sees a logged needle"
    assert needles_in_text(blob.replace(f"control line {n.text}", ""), n.all) == []
    cid = row(event_id).correlation_id
    assert f"channel_id={flow.channel_id}" in blob and f"correlation_id={cid}" in blob
    for outcome in ("outcome=accepted", "outcome=executed", "outcome=replied"):
        assert outcome in blob

    # --- the metrics event of the turn
    (payload,) = metrics
    assert payload["event"]["caller_type"] == "INPUT_CHANNEL"
    assert payload["event"]["user_id"] is None  # no person is recorded for a channel turn
    assert needles_in_text(dump(payload), n.all) == []

    # --- database and DBOS (all tables) after the terminal state
    _assert_database_and_dbos_clean(flow, n, event_id)
    assert needles_in([{"x": blocked.pending_text}], n.all), "positive control of the scanner"

    # --- API answers (AC-33): nothing outside public_config; the tenant is in public_config and only there
    assert tb.TENANT_ID in dump(api), "the tenant lives in public_config"
    assert needles_in_text(dump(_without_public_config(api)), n.all) == []
    assert str(flow.channel_id) in dump(api) and flow.public_id in dump(api)  # the scan reads real answers


def test_a_failing_agent_whose_error_carries_the_needles_leaves_them_nowhere(
    flow, agent, server, owner
):
    n = Needles()
    agent.error = RuntimeError(
        f"provider echoed {n.text} from {n.name} ({n.aad}) {n.answer} {tb.SECRET} {n.bearer} {tb.SERVICE_URL}"
    )
    with capture_debug_logs() as logs:
        event_id = _post(flow, n)
        assert wait_terminal(flow, event_id) == "failed"
        assert row(event_id).error_code == "AGENT_ERROR"
        assert wait_workflow_of(flow, event_id) == "SUCCESS"
        wait_until(lambda: len(server.replies) == 1, 20, "the failure notice was sent")
        api = _api_get(flow, owner)
    blob = "\n".join(logs)
    assert "outcome=agent_failed" in blob and "AGENT_ERROR" in blob
    assert needles_in_text(blob, n.all) == []
    # What the user gets is a fixed notice, never the provider text.
    assert needles_in_text(server.replies[0], n.all) == []
    _assert_database_and_dbos_clean(flow, n, event_id)
    assert needles_in_text(dump(_without_public_config(api)), n.all) == []


def test_the_event_columns_stay_empty_of_payload_for_every_terminal_event_of_the_channel(
    flow, agent, server
):
    """After several turns every terminal event row of the channel is payload-free (the CHECK constraint and
    the writers agree)."""
    ids = [
        send(flow, activity(flow, unique("e2e-msg"), kind=GROUP, conversation="19:multi@thread.v2"))
        for _ in range(2)
    ]
    for event_id in ids:
        assert wait_terminal(flow, event_id) == "replied"
    for ev in event_rows(flow.channel_id):
        assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)
        assert ev.finished_at is not None
