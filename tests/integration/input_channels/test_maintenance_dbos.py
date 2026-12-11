"""The maintenance sweep against a REAL DBOS (step_020): default workflow operations, c2 and the DBOS retention.

``test_maintenance.py`` covers every phase with doubles; here the DBOS side is the production one
(``scheduling.input_channel_turns.default_workflow_ops``) and the sweep also runs as the real scheduled workflow.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from scheduling import input_channel_turns as ict
from services.input_channels import workflow_port
from services.input_channels.maintenance import run_maintenance
from sqlalchemy import update

from tests.integration.input_channels.dbos_flow_support import (
    Gate,
    event_workflow_id,
    post_text,
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.maintenance_support import cfg, put
from tests.integration.input_channels.runtime_support import row
from tests.support import dbos_runtime as support
from tests.support.dbos_runtime import (
    operation_rows,
    purge_workflows,
    wait_for_workflow,
    wait_until,
    workflow_rows,
    workflow_status_of,
)

pytestmark = pytest.mark.integration


def _sweep_at(now: datetime, **over):
    """The sweep with the production DBOS operations and enqueuer; ``now`` is shifted into the future."""
    return asyncio.run(run_maintenance(now, cfg=cfg(**over)))


def test_a_workflow_stranded_far_past_its_deadline_is_cancelled_and_its_conversation_is_freed(flow, agent, server):
    gate = Gate()
    agent.gate = gate
    first = post_text(flow, "turn that never ends")
    assert gate.entered.wait(30)
    second = post_text(flow, "waits behind it")
    first_wid, second_wid = event_workflow_id(flow, first), event_workflow_id(flow, second)
    wait_until(lambda: workflow_status_of(second_wid) == "ENQUEUED", 30, "second workflow waiting")
    assert workflow_status_of(first_wid) == "PENDING"
    # A workflow of another application_version (old pod during a deploy): judged by the same clocks as any other.
    status, _ = support._tables()
    with support._engine().begin() as conn:
        conn.execute(
            update(status).where(status.c.workflow_uuid == second_wid).values(application_version="stranded-version")
        )

    # Inside their deadline nothing is touched.
    report = _sweep_at(datetime.now(UTC) + timedelta(minutes=5), stuck_event_hours=24 * 365)
    assert (report.workflow_overdue_cancelled, report.workflow_lost) == (0, 0)
    assert workflow_status_of(first_wid) == "PENDING" and workflow_status_of(second_wid) == "ENQUEUED"

    # Days past it: both are cancelled in DBOS and their events fail as lost.
    report = _sweep_at(datetime.now(UTC) + timedelta(days=3), stuck_event_hours=24 * 365)
    assert report.workflow_overdue_cancelled == 2 and report.failed_phases == []
    assert workflow_status_of(first_wid) == "CANCELLED" and workflow_status_of(second_wid) == "CANCELLED"
    for event_id in (first, second):
        ev = row(event_id)
        assert (ev.status, ev.error_code) == ("failed", "WORKFLOW_LOST")
        assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)

    # The partition is free again: a new message of the same conversation runs (once the dead turn lets go).
    gate.release.set()
    agent.gate = None
    third = post_text(flow, "after the cleanup")
    assert wait_terminal(flow, third, 60) == "replied"
    assert server.replies == ["agent answer"]
    assert row(first).status == "failed" and row(second).status == "failed"


def test_the_dbos_retention_deletes_old_finished_workflows_with_their_steps_and_keeps_recent_ones(flow, agent, server):
    done = post_text(flow, "finished long ago")
    assert wait_terminal(flow, done) == "replied"
    assert wait_workflow_of(flow, done) == "SUCCESS"
    wid = event_workflow_id(flow, done)
    assert operation_rows(wid)  # the steps are recorded

    report = _sweep_at(datetime.now(UTC) + timedelta(days=1))  # retention 7 days: too recent to delete
    assert report.dbos_workflows_deleted == 0 and workflow_status_of(wid) == "SUCCESS"

    # Retention is hourly: only a run scheduled at minute 0 does it.
    report = _sweep_at((datetime.now(UTC) + timedelta(days=8)).replace(minute=30))
    assert report.dbos_workflows_deleted == 0 and workflow_status_of(wid) == "SUCCESS"
    report = _sweep_at((datetime.now(UTC) + timedelta(days=8)).replace(minute=0))
    assert report.dbos_workflows_deleted >= 1 and report.failed_phases == []
    assert workflow_rows(wid) == [] and operation_rows(wid) == []


def test_the_dbos_retention_also_deletes_old_cancelled_workflows_whose_queue_dbos_cleared(flow, agent, server):
    # DBOS sets queue_name=NULL on cancel (and on dead-letter): the retention must not filter by queue.
    gate = Gate()
    agent.gate = gate
    event_id = post_text(flow, "cancelled long ago")
    assert gate.entered.wait(30)
    wid = event_workflow_id(flow, event_id)
    ict.DBOS.cancel_workflow(wid)
    gate.release.set()
    agent.gate = None
    wait_until(lambda: workflow_status_of(wid) == "CANCELLED", 30, "workflow cancelled")
    assert workflow_rows(wid)[0]["queue_name"] is None

    report = _sweep_at((datetime.now(UTC) + timedelta(days=8)).replace(minute=0), stuck_event_hours=24 * 365)
    assert report.dbos_workflows_deleted >= 1 and report.failed_phases == []
    assert workflow_rows(wid) == [] and operation_rows(wid) == []


def test_the_scheduled_workflow_runs_the_sweep_without_recording_dbos_calls_as_its_own_steps(flow, agent, server):
    stuck = put({"a": flow.channel_id}, "running", received_at=datetime.now(UTC) - timedelta(hours=30),
                enqueued_at=datetime.now(UTC) - timedelta(hours=30))
    from dbos import DBOS, SetWorkflowID

    # A fresh id per run: DBOS never re-runs an existing workflow id, and the fixture's purge only knows event ids.
    maintenance_id = f"sched-input-channel-maintenance-test-{uuid.uuid4().hex}"
    try:
        with SetWorkflowID(maintenance_id):
            handle = DBOS.start_workflow(ict.input_channel_maintenance, datetime.now(UTC), None)
        handle.get_result()
        assert wait_for_workflow(maintenance_id, 30) == "SUCCESS"
        assert row(stuck).status == "failed" and row(stuck).error_code == "STUCK_EVENT"
        # The lookup, cancel and retention calls made by the sweep run detached: none is a step of the workflow.
        assert [r["function_name"] for r in operation_rows(maintenance_id)] == []
    finally:
        purge_workflows("sched-input-channel-maintenance-test-")


def _age_and_unmark(event_ids: list[int]) -> None:
    from db.database import SessionLocal
    from models.input_channel_runtime import InputChannelEvent

    s = SessionLocal()
    try:
        s.query(InputChannelEvent).filter(InputChannelEvent.id.in_(event_ids)).update(
            {"received_at": datetime.now(UTC) - timedelta(minutes=5), "enqueued_at": None}, synchronize_session=False
        )
        s.commit()
    finally:
        s.close()


def test_a_turn_dequeued_while_a_slow_reenqueue_batch_is_still_running_replies(flow, agent, server, monkeypatch):
    """(b) holds no row lock while it enqueues: the first re-enqueued turn runs and replies while the sweep is
    still stuck inside the enqueue of the second one."""
    import threading

    from services.input_channels import ingest_effects

    from tests.integration.input_channels.maintenance_support import Ops

    def register(text: str, conversation: str) -> int:
        workflow_port.set_event_enqueuer(flow.enqueuer)  # registered and queued, no workflow yet
        try:
            return post_text(flow, text, conversation=conversation)
        finally:
            workflow_port.set_event_enqueuer(None)

    first = register("first of the batch", "a:conversation-A")
    second = register("second of the batch", "a:conversation-B")
    _age_and_unmark([first, second])
    monkeypatch.setattr(ingest_effects, "ENQUEUE_TIMEOUT_S", 60.0)
    entered, release, calls = threading.Event(), threading.Event(), []

    def slow(**kw):
        calls.append(kw["event_id"])
        if len(calls) == 2:
            entered.set()
            release.wait(40)  # the slow part of the batch
        return ict.enqueue_event(**kw)

    sweeper = threading.Thread(
        target=lambda: asyncio.run(
            run_maintenance(datetime.now(UTC), cfg=cfg(), enqueuer=slow, workflow_ops=Ops().ops, workflow_timeout_s=3600.0)
        )
    )
    sweeper.start()
    try:
        assert entered.wait(30) and calls == [first, second]
        assert wait_terminal(flow, first, 40) == "replied"  # dequeued and completed during the slow batch
        assert sweeper.is_alive() and row(second).enqueued_at is None
    finally:
        release.set()
        sweeper.join(60)
    assert wait_terminal(flow, second, 40) == "replied"
    assert row(first).enqueued_at is not None and row(second).enqueued_at is not None
    assert len(agent.calls) == 2 and sorted(server.replies) == ["agent answer"] * 2


def test_a_maintenance_run_stranded_under_another_version_does_not_block_the_next_run(dbos_runtime):
    """``global_concurrency`` would count the stranded PENDING row (any application version) and block every later
    run for ever; ``worker_concurrency`` does not."""
    from dbos import DBOS, SetWorkflowID

    tag = uuid.uuid4().hex
    template_id = f"sched-input-channel-maintenance-test-{tag}-template"
    ghost_id = f"sched-input-channel-maintenance-test-{tag}-ghost"
    next_id = f"sched-input-channel-maintenance-test-{tag}-next"
    try:
        with SetWorkflowID(template_id):
            DBOS.start_workflow(ict.input_channel_maintenance, datetime.now(UTC), None).get_result()
        (template,) = workflow_rows(template_id)
        ghost = {
            **template,
            "workflow_uuid": ghost_id,
            "status": "PENDING",
            "application_version": "stranded-version",
            "queue_name": ict.MAINTENANCE_QUEUE,
            "executor_id": "ghost-executor",
            "output": None,
            "error": None,
            "completed_at": None,
        }
        status, _ = support._tables()
        with support._engine().begin() as conn:
            conn.execute(status.insert().values(**ghost))
        assert workflow_status_of(ghost_id) == "PENDING"
        with SetWorkflowID(next_id):
            DBOS.enqueue_workflow(ict.MAINTENANCE_QUEUE, ict.input_channel_maintenance, datetime.now(UTC), None)
        assert wait_for_workflow(next_id, 40) == "SUCCESS"
        assert workflow_status_of(ghost_id) == "PENDING"  # still stranded: it simply does not matter
    finally:
        purge_workflows(f"sched-input-channel-maintenance-test-{tag}")
