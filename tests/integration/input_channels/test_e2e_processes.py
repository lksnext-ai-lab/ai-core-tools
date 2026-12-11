"""AC-14 with REAL separate processes: the same activity delivered to two OS processes at the same instant.

Two Python subprocesses (``ingest_child.py``) call ``services.input_channels.ingest.handle_inbound`` against the test
database. The race is forced, not hoped for: the test holds ``SELECT ... FOR UPDATE`` on the channel row (it conflicts
with the registry's ``FOR KEY SHARE``), releases both children with a file barrier, waits until PostgreSQL shows BOTH
blocked behind that lock, and only then commits, so the two registrations contend at the same instant. Option chosen (the plan allows two): the children enqueue with the real
DBOS workflow id / queue / partition key through a ``DBOSClient`` and launch NO executor; DBOS is launched only in the
test process (``flow`` fixture), which is therefore the single executor. Expected: one event, one workflow id in
``dbos.workflow_status``, the agent runs once and one reply is sent.

The "agent ran once" mark is persisted in the database by the simulated agent itself (it increments
``Conversation.message_count`` of the conversation it is called for), as well as counted in the executor process.
Thread-level concurrency of the same webhook is already covered by ``test_dbos_flow.py``; what only separate
processes add is the absence of any shared memory (rate limiter, locks, caches) between the two ingestions.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from db.database import SessionLocal
from models.conversation import Conversation
from models.input_channel import InputChannel
from sqlalchemy import select, text

from tests.integration.input_channels.child_support import REPO, child_environment
from tests.integration.input_channels.dbos_flow_support import (
    event_workflow_id,
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.e2e_support import PERSONAL, activity
from tests.integration.input_channels.runtime_support import row
from tests.support.connectors import teams_bot_fakes as tb
from tests.support.dbos_runtime import dbos_config, workflow_rows

pytestmark = pytest.mark.integration

CHILD = Path(__file__).with_name("ingest_child.py")
CHILD_TIMEOUT_S = 180
READY_TIMEOUT_S = 120.0
GO_MARGIN_S = 60.0
WAITERS_CAP_S = 3.0  # below the registry's 5 s lock timeout: the children must still be waiting when it elapses


class Child:
    def __init__(self, hook, payload: dict, token: str, tmp_path: Path, index: int) -> None:
        self.ready = tmp_path / f"ready-{index}"
        self.stdout_path = tmp_path / f"child-{index}.out"
        self.stderr_path = tmp_path / f"child-{index}.err"
        args = {
            "public_id": hook.public_id,
            "payload": payload,
            "token": token,
            "ready_path": str(self.ready),
            "go_path": str(tmp_path / "go"),
            "go_timeout_s": READY_TIMEOUT_S + GO_MARGIN_S,
            "client_ip": f"203.0.113.{10 + index}",
            "app_version": dbos_config()["application_version"],
            "bf_jwks": tb.bot_framework_jwks(),
            "entra_jwks": tb.entra_jwks(),
        }
        env = {**child_environment(), "IC_INGEST_ARGS": json.dumps(args)}
        with self.stdout_path.open("wb") as out, self.stderr_path.open("wb") as err:
            self.process = subprocess.Popen(
                [sys.executable, str(CHILD)], env=env, cwd=REPO, stdout=out, stderr=err
            )

    def stderr_tail(self) -> str:
        return self.stderr_path.read_text(errors="replace")[-1500:]

    def result(self) -> dict:
        self.process.wait(timeout=CHILD_TIMEOUT_S)
        assert self.process.returncode == 0, self.stderr_tail()
        return json.loads(self.stdout_path.read_text().strip().splitlines()[-1])


def _wait_ready(children: list[Child]) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if all(c.ready.exists() for c in children):
            return
        for c in children:
            if c.process.poll() is not None and not c.ready.exists():
                raise AssertionError("a child died before it was ready: " + c.stderr_tail())
        time.sleep(0.05)
    raise TimeoutError("the children were not ready")


def _blocked_behind(holder_pid: int) -> int:
    s = SessionLocal()
    try:
        count = s.execute(
            text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"),
            {"pid": holder_pid},
        ).scalar()
        s.rollback()
        return int(count)
    finally:
        s.close()


def test_ac14_the_same_activity_in_two_processes_makes_one_event_one_workflow_one_agent_run_one_reply(
    flow, agent, server, tmp_path
):
    marks: list[int] = []

    def mark_in_database(kwargs: dict) -> None:
        # The simulated agent leaves its mark in PostgreSQL: one increment per execution.
        s = SessionLocal()
        try:
            conversation = s.get(Conversation, kwargs["conversation_id"])
            conversation.message_count += 1
            s.commit()
            marks.append(kwargs["conversation_id"])
        finally:
            s.close()

    agent.on_call = mark_in_database
    payload = activity(flow, "same activity, two processes", kind=PERSONAL)
    token = tb.make_token()

    children: list[Child] = []
    holder = SessionLocal()
    waiters_seen = 0
    try:
        for index in range(2):  # started inside the try: a failure never orphans a child
            children.append(Child(flow, payload, token, tmp_path, index))
        _wait_ready(children)
        # Hold the channel row: the registry's FOR KEY SHARE of both children queues behind it.
        holder.execute(select(InputChannel.id).where(InputChannel.id == flow.channel_id).with_for_update())
        holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar()
        (tmp_path / "go").write_text("go")  # both children ingest now
        deadline = time.monotonic() + WAITERS_CAP_S
        while time.monotonic() < deadline and waiters_seen < 2:
            waiters_seen = _blocked_behind(holder_pid)
            if waiters_seen < 2:
                time.sleep(0.02)
        holder.commit()  # release: both registrations contend at the same instant
        outputs = [child.result() for child in children]
    finally:
        holder.close()
        for child in children:
            if child.process.poll() is None:
                child.process.kill()
                child.process.wait()

    assert waiters_seen == 2, f"the children were not both waiting on the channel lock ({waiters_seen} seen)"
    assert [o["status"] for o in outputs] == [200, 200], (outputs, flow.channel().last_error_code)
    # The registry serialises the two: one registers the event, the other finds it (a duplicate re-enqueues it).
    assert sorted(o["outcome"] for o in outputs) == ["accepted", "duplicate"], outputs

    (event,) = flow.events()  # exactly one event, whatever the interleaving
    assert wait_terminal(flow, event.id) == "replied"
    assert wait_workflow_of(flow, event.id) == "SUCCESS"
    workflows = workflow_rows(f"input-channel-event-{flow.channel_id}-")
    assert [w["workflow_uuid"] for w in workflows] == [event_workflow_id(flow, event.id)]
    # The agent ran once: in the executor, and in the database mark it left.
    assert len(agent.calls) == 1 and len(marks) == 1
    s = SessionLocal()
    try:
        assert s.get(Conversation, marks[0]).message_count == 1
    finally:
        s.close()
    assert server.replies == ["agent answer"]  # one reply
    assert row(event.id).reply_attempts == 1
