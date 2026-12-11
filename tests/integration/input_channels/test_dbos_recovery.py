"""Crash recovery of a turn with a REAL process crash (AC-46) and a deleted channel's queued event (AC-32).

A Python subprocess (``dbos_crash_child.py``) runs DBOS on the test database under the same application name and
the ``local`` executor, processes a group turn and calls ``os._exit(1)``: no exception, no cleanup, so DBOS leaves
the workflow ``PENDING`` exactly as after an OOM kill. The test process then launches DBOS (its start-up recovery
re-enqueues the ``PENDING`` workflow) and waits for the event.

Accepted behaviour (spec D-5, "at least once", AD-9): when the process dies after the agent started and before DBOS
recorded the agent step, the recovered turn runs the agent AGAIN (a second billing, a repeated message in the
memory) with the same text and the same conversation, and a reply the dead process may already have sent could be
sent again. The variant that dies after the reply was stored on the event does NOT run the agent again.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from db.database import SessionLocal
from models.conversation import Conversation
from models.input_channel import InputChannel
from models.input_channel_runtime import InputChannelConversationLink
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import workflow_port
from sqlalchemy import func, select

from tests.integration.input_channels.dbos_flow_support import (
    Gate,
    close_gates,
    event_workflow_id,
    post_text,
    register_only,
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.webhook_support import (
    REAL_IS_AVAILABLE,
    TEXT,
    capture_app_logs,
)
from tests.support.dbos_runtime import (
    purge_workflows,
    running_dbos,
    wait_until,
    workflow_status_of,
)

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]
CHILD = Path(__file__).with_name("dbos_crash_child.py")


# The child gets only what it needs (interpreter, database, the application's required settings), never the whole
# environment of the test run (which may hold API keys of a developer's shell).
_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "VIRTUAL_ENV",
    "SQLALCHEMY_DATABASE_URI",
    "SECRET_KEY",
    "AICT_LOGIN",
    "AICT_OMNIADMINS",
    "AICT_MODE",
    "FRONTEND_URL",
    "DBOS_ENABLED",
)


def _child_environment() -> dict[str, str]:
    env = {k: os.environ[k] for k in _CHILD_ENV_KEYS if k in os.environ}
    env.update({k: v for k, v in os.environ.items() if k.startswith(("INPUT_CHANNELS_", "DBOS_"))})
    return env


def launch(monkeypatch):
    """DBOS in this process (its start-up recovers the crashed workflow), with the real availability check and the
    real enqueuer installed."""
    monkeypatch.setattr(workflow_port, "is_available", REAL_IS_AVAILABLE)
    workflow_port.set_event_enqueuer(None)
    return running_dbos(monkeypatch)


def _crash_a_turn(hook, tmp_path, crash: str) -> tuple[int, list[dict]]:
    """Register one group message and let a child process crash while processing it; (event id, agent marks)."""
    purge_workflows()  # a leftover PENDING workflow of an earlier run would be recovered with ours
    event_id = register_only(hook, TEXT)
    ev = row(event_id)
    db = SessionLocal()
    try:
        partition = Repo.get_thread(db, ev.thread_id).conversation_key_hash
    finally:
        db.close()
    marks = tmp_path / "agent-marks.jsonl"
    args = {
        "event_id": event_id,
        "channel_id": ev.input_channel_id,
        "event_key_hash": ev.event_key_hash,
        "partition_key": partition,
        "marks_path": str(marks),
        "crash": crash,
    }
    env = {
        **_child_environment(),
        "IC_CRASH_ARGS": json.dumps(args),
        "PYTHONPATH": os.pathsep.join([str(REPO / "backend"), str(REPO)]),
        "LANGSMITH_TRACING": "false",
    }
    done = subprocess.run(
        [sys.executable, str(CHILD)],
        env=env,
        cwd=REPO,
        capture_output=True,
        timeout=180,
        check=False,
    )
    lines = marks.read_text().splitlines() if marks.exists() else []
    assert done.returncode == 1 and len(lines) == 1, (
        f"the child did not crash inside the agent step (exit {done.returncode}, {len(lines)} marks): "
        + done.stderr.decode(errors="replace")[-1500:]
    )
    return event_id, [json.loads(line) for line in lines]


def _counts(hook) -> tuple[int, int]:
    s = SessionLocal()
    try:
        links = s.scalar(
            select(func.count())
            .select_from(InputChannelConversationLink)
            .where(InputChannelConversationLink.input_channel_id == hook.channel_id)
        )
        conversations = s.scalar(
            select(func.count())
            .select_from(Conversation)
            .where(Conversation.input_channel_id == hook.channel_id)
        )
        return links, conversations
    finally:
        s.close()


@pytest.fixture
def recovery(hook, agent, server, test_engine, monkeypatch):
    """The webhook/agent/connector doubles WITHOUT launching DBOS: the test launches it after the crash.

    Until then the hook's availability stub lets ``register_only`` ingest; ``launch`` swaps in the real check.
    """
    yield hook
    close_gates()
    purge_workflows()


def test_a_crash_inside_the_agent_step_is_recovered_with_the_same_text_and_conversation(
    recovery, agent, server, tmp_path, monkeypatch
):
    event_id, marks = _crash_a_turn(recovery, tmp_path, "agent")
    wid = event_workflow_id(recovery, event_id)

    after_crash = row(event_id)
    assert after_crash.status == "running"
    assert after_crash.pending_text == TEXT  # the payload survived the crash
    assert after_crash.agent_started_at is not None and after_crash.pending_reply is None
    assert workflow_status_of(wid) == "PENDING"  # killed, not failed: DBOS recovers it
    assert server.replies == [] and agent.calls == []
    assert _counts(recovery) == (1, 1)

    with capture_app_logs() as lines, launch(monkeypatch):
        assert wait_terminal(recovery, event_id, 90) == "replied"
        assert wait_workflow_of(recovery, event_id, 60) == "SUCCESS"

    # The agent ran twice (once in the dead process, once recovered): same text, same conversation.
    assert len(agent.calls) == 1
    assert marks[0]["message"] == agent.calls[0]["message"] == TEXT
    assert marks[0]["conversation_id"] == agent.calls[0]["conversation_id"]
    assert _counts(recovery) == (1, 1)  # one link and one Conversation: the conversation was reused
    assert server.replies and set(server.replies) == {"agent answer"}  # delivered (at least once)
    final = row(event_id)
    assert (final.status, final.pending_text, final.pending_reply, final.reply_ref) == ("replied", None, None, None)
    assert any("outcome=recovered_rerun" in line and f"channel_id={recovery.channel_id}" in line for line in lines)
    assert not any(TEXT in line for line in lines)


def test_a_crash_after_the_reply_was_stored_does_not_run_the_agent_again(
    recovery, agent, server, tmp_path, monkeypatch
):
    event_id, marks = _crash_a_turn(recovery, tmp_path, "after_store")
    wid = event_workflow_id(recovery, event_id)

    after_crash = row(event_id)
    assert after_crash.pending_reply == ["agent answer"] and after_crash.pending_text == TEXT
    assert workflow_status_of(wid) == "PENDING" and server.replies == []

    with capture_app_logs() as lines, launch(monkeypatch):
        assert wait_terminal(recovery, event_id, 90) == "replied"
        assert wait_workflow_of(recovery, event_id, 60) == "SUCCESS"

    assert agent.calls == []  # the stored reply was sent; the agent was not called again
    assert len(marks) == 1
    assert server.replies == ["agent answer"]
    final = row(event_id)
    assert (final.pending_text, final.pending_reply, final.reply_ref) == (None, None, None)
    assert _counts(recovery) == (1, 1)
    assert not any("outcome=recovered_rerun" in line for line in lines)  # no re-execution happened


# ------------------------------------------------------------------ AC-32 with DBOS


def test_an_event_queued_for_a_channel_deleted_before_it_is_dequeued_runs_nothing_and_ends_without_error(
    flow, agent, server, monkeypatch
):
    from services.input_channels import orphan_cleanup, purge

    gate = Gate()
    agent.gate = gate
    first = post_text(flow, "turn that holds the conversation")
    assert gate.entered.wait(30)
    queued = post_text(flow, "queued behind it")
    queued_wid = event_workflow_id(flow, queued)
    wait_until(lambda: workflow_status_of(queued_wid) == "ENQUEUED", 30, "second workflow waiting in its partition")
    assert row(queued).status == "queued" and row(queued).pending_text == "queued behind it"

    cleaned: list = []

    async def delete_thread_history(agent_id, session_id):
        cleaned.append((agent_id, session_id))

    monkeypatch.setattr(
        orphan_cleanup.ConversationService, "delete_thread_history", staticmethod(delete_thread_history)
    )
    monkeypatch.setattr(
        purge.FileManagementService, "delete_conversation_storage", lambda self, agent_id, user_context, conv_id: None
    )
    s = SessionLocal()
    try:
        purge.purge_channel(s, s.get(InputChannel, flow.channel_id))
    finally:
        s.close()
    gate.release.set()  # the first turn ends; the queued workflow is dequeued, finds no event and stops

    from tests.support.dbos_runtime import wait_for_workflow

    assert wait_for_workflow(queued_wid, 60) == "SUCCESS"  # no error in the workflow
    assert agent.calls and [c["message"] for c in agent.calls] == ["turn that holds the conversation"]
    assert server.replies == []  # nothing was sent for either event
    s = SessionLocal()
    try:
        from models.input_channel_runtime import InputChannelEvent

        assert s.get(InputChannelEvent, queued) is None and s.get(InputChannelEvent, first) is None
    finally:
        s.close()
