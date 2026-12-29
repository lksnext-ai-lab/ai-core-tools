"""AC-44 with a REAL DBOS: nothing sensitive reaches ``dbos.workflow_status`` / ``dbos.operation_outputs``.

One scan, run after each kind of flow: a group turn, an agent failure whose message carries secrets, a notice, a
guard timeout and a rejected reply (401).
"""

from __future__ import annotations

import threading

import httpx
import pytest
from db.database import SessionLocal
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from scheduling import input_channel_turns as ict

from tests.integration.input_channels.dbos_flow_support import (
    LEAKS,
    NAME,
    event_workflow_id,
    leaks_in,
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.runtime_support import hold_guard, row
from tests.integration.input_channels.turn_support import post_event
from tests.integration.input_channels.webhook_support import TEXT
from tests.support.connectors import teams_bot_fakes as tb
from tests.support.dbos_runtime import operation_rows, workflow_rows

pytestmark = pytest.mark.integration

ANSWER = "distinctive-agent-answer-7731"
ACTIVITY_ID = "act-needle-5521"
BOT_ID = "28:bot-0123456789"
NEEDLES = (*LEAKS, ANSWER, ACTIVITY_ID, BOT_ID)


def _group_payload(flow, text: str, activity_id: str = ACTIVITY_ID) -> dict:
    payload = flow.message(text=text, activity_id=activity_id)
    payload["conversation"]["conversationType"] = "groupChat"
    payload["from"]["name"] = NAME
    payload["entities"] = [
        {
            "type": "mention",
            "mentioned": {"id": BOT_ID, "name": "Bot"},
            "text": "<at>Bot</at>",
        }
    ]
    return payload


def _assert_clean(flow, event_id: int) -> None:
    prefix = f"input-channel-event-{flow.channel_id}-"
    workflows, operations = workflow_rows(prefix), operation_rows(prefix)
    assert len(workflows) == 1 and operations
    assert workflows[0]["workflow_uuid"] == event_workflow_id(flow, event_id)
    s = SessionLocal()
    try:
        key = Repo.get_thread(s, row(event_id).thread_id).conversation_key_hash
    finally:
        s.close()
    assert workflows[0]["queue_partition_key"] in (key, None)
    assert leaks_in(workflows + operations, NEEDLES) == []


def _run_group(flow, agent, server):
    agent.result = {"response": ANSWER, "files_data": []}
    event_id = post_event(flow, _group_payload(flow, f"<at>Bot</at> {TEXT}"))
    assert wait_terminal(flow, event_id) == "replied"
    assert server.replies == [ANSWER]
    return event_id


def _run_agent_error(flow, agent, server):
    agent.error = RuntimeError(f"{TEXT} {tb.SECRET} {tb.SERVICE_URL} {ANSWER}")
    event_id = post_event(flow, _group_payload(flow, f"<at>Bot</at> {TEXT}"))
    assert wait_terminal(flow, event_id) == "failed"
    return event_id


def _run_notice(flow, agent, server):
    event_id = post_event(flow, _group_payload(flow, "<at>Bot</at>"))
    assert row(event_id).action == "notice"
    assert wait_terminal(flow, event_id) == "replied"
    return event_id


def _run_401(flow, agent, server):
    server.script = [httpx.Response(401, json={"error": f"{TEXT} {tb.SECRET}"})]
    event_id = post_event(flow, _group_payload(flow, f"<at>Bot</at> {TEXT}"))
    assert wait_terminal(flow, event_id) == "failed"
    return event_id


@pytest.mark.parametrize(
    "scenario", [_run_group, _run_agent_error, _run_notice, _run_401]
)
def test_nothing_sensitive_reaches_the_dbos_tables(flow, agent, server, scenario):
    event_id = scenario(flow, agent, server)
    assert wait_workflow_of(flow, event_id) == "SUCCESS"
    _assert_clean(flow, event_id)


def test_an_unexpected_step_exception_leaves_nothing_in_the_dbos_tables(
    flow, agent, server, monkeypatch
):
    async def explode(event_id):
        raise ValueError(f"{TEXT} {tb.SECRET} {tb.SERVICE_URL} {ANSWER}")

    monkeypatch.setattr(ict, "run_agent_for_event", explode)
    event_id = post_event(flow, _group_payload(flow, f"<at>Bot</at> {TEXT}"))
    assert wait_terminal(flow, event_id) == "failed"
    assert row(event_id).error_code == "AGENT_ERROR"
    assert wait_workflow_of(flow, event_id) == "SUCCESS"
    _assert_clean(flow, event_id)


def test_the_scan_finds_a_needle_inside_a_serialized_exception():
    """Positive control: the scan would notice a message that DBOS stored in its own error serialization."""
    from dbos._serialization import DBOSDefaultSerializer, serialize_exception

    serializer = DBOSDefaultSerializer
    stored, _name = serialize_exception(
        ValueError(f"before {ANSWER} after"), None, serializer
    )
    assert leaks_in([{"error": stored}], (ANSWER,)) == [("error", ANSWER)]


def test_nothing_sensitive_reaches_the_dbos_tables_on_a_guard_timeout(
    flow, agent, server, monkeypatch
):
    monkeypatch.setattr(ict.turn_budget, "turn_holder_budget", lambda cfg: 1.5)
    seed = post_event(flow, _group_payload(flow, f"<at>Bot</at> {TEXT}", "act-seed-1"))
    assert wait_terminal(flow, seed) == "replied"
    s = SessionLocal()
    try:
        key = Repo.get_thread(s, row(seed).thread_id).conversation_key_hash
    finally:
        s.close()
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(
        target=hold_guard, args=(key, started, release, marks, 30.0)
    )
    holder.start()
    assert started.wait(10)
    try:
        event_id = post_event(flow, _group_payload(flow, f"<at>Bot</at> {TEXT}"))
        assert wait_terminal(flow, event_id, 30) == "failed"
        assert row(event_id).error_code == "CONVERSATION_BUSY_TIMEOUT"
        assert wait_workflow_of(flow, event_id) == "SUCCESS"
    finally:
        release.set()
        holder.join(30)
    prefix = f"input-channel-event-{flow.channel_id}-"
    assert leaks_in(workflow_rows(prefix) + operation_rows(prefix), NEEDLES) == []
