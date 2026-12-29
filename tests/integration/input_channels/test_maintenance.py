"""The scheduled maintenance sweep on a real database, DBOS replaced by doubles (step_020).

AC-13 (kill switch cancels queued), AC-32 (nothing of a deleted channel is touched), AC-45 / AC-47 (purge, stuck
events) and phases (a)-(f) of AD-7 including (c2), the cancel-and-fail of workflows far past their deadline.
"""

from __future__ import annotations

import asyncio

import pytest
from services.input_channels.maintenance import MaintenanceReport, run_maintenance
from services.input_channels.maintenance_workflows import reset_cursor
from services.input_channels.runtime_state import reset_runtime_after_shutdown

from tests.integration.input_channels.maintenance_support import (
    NOW,
    Ops,
    RecordingEnqueuer,
    ago,
    cfg,
    exists,
    put,
    sweep,
    wid,
)
from tests.integration.input_channels.runtime_support import (
    SECRET_TEXT,
    row,
    run_in_threads,
)
from tests.integration.input_channels.webhook_support import capture_app_logs

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _runtime_open():
    """A lifespan run by an earlier test closed the enqueue threads for good; the cursor is process-wide."""
    reset_runtime_after_shutdown()
    reset_cursor()


def _no_payload(event_id: int) -> None:
    ev = row(event_id)
    assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)


# ------------------------------------------------------------------ (e) AC-47 retention and (d) stuck


def test_terminal_events_older_than_the_retention_are_deleted_and_recent_ones_stay(world):
    old = put(world, "replied", received_at=ago(days=9), finished_at=ago(days=8))
    old_failed = put(world, "failed", received_at=ago(days=9), finished_at=ago(days=7, hours=1))
    recent = put(world, "replied", received_at=ago(days=2), finished_at=ago(days=1))
    report = sweep(event_retention_days=7)
    assert not exists(old) and not exists(old_failed) and exists(recent)
    assert report.events_deleted == 2 and report.failed_phases == []


def test_open_events_older_than_the_stuck_limit_fail_with_their_payload_cleared_and_recent_ones_stay(world):
    stuck = {
        status: put(world, status, received_at=ago(hours=25), enqueued_at=ago(hours=25), started_at=ago(hours=25))
        for status in ("queued", "running", "replying")
    }
    recent = put(world, "running", received_at=ago(hours=23), enqueued_at=ago(hours=23), started_at=ago(hours=23))
    before = row(stuck["replying"])
    assert before.pending_text and before.pending_reply and before.reply_ref  # the payload is there to be removed
    report = sweep(stuck_event_hours=24)
    for event_id in stuck.values():
        ev = row(event_id)
        assert (ev.status, ev.error_code) == ("failed", "STUCK_EVENT") and ev.finished_at is not None
        _no_payload(event_id)
    assert row(recent).status == "running" and row(recent).pending_text == SECRET_TEXT
    assert report.stuck_failed == 3


def test_a_stuck_event_is_not_deleted_in_the_same_run_but_kept_as_failed(world):
    stuck = put(world, "running", received_at=ago(hours=30), enqueued_at=ago(hours=30))
    sweep()
    assert exists(stuck) and row(stuck).status == "failed"


def test_discarded_rows_of_rate_limited_senders_are_purged_after_two_hours(world):
    rl_old = put(world, "discarded", received_at=ago(hours=4), finished_at=ago(hours=3), action="notice", notice_key="rate_limited")
    rl_recent = put(world, "discarded", received_at=ago(hours=2), finished_at=ago(hours=1), action="notice", notice_key="rate_limited")
    busy_old = put(world, "discarded", received_at=ago(hours=4), finished_at=ago(hours=3), action="notice", notice_key="busy")
    report = sweep()
    assert not exists(rl_old) and exists(rl_recent) and exists(busy_old)  # the busy row keeps the normal retention
    assert report.rate_limited_deleted == 1


# ------------------------------------------------------------------ (b) re-enqueue


def test_a_queued_event_without_enqueue_marker_for_two_minutes_is_enqueued_once_with_the_deterministic_id(world):
    old = put(world, "queued", received_at=ago(minutes=2))
    fresh = put(world, "queued", received_at=ago(seconds=10), ext="other-conversation")
    notice = put(world, "queued", received_at=ago(minutes=3), ext="notice-conversation", action="notice", notice_key="busy")
    marked = put(world, "queued", received_at=ago(minutes=5), ext="marked-conversation", enqueued_at=ago(minutes=4))
    enqueuer = RecordingEnqueuer()
    report = sweep(enqueuer=enqueuer)
    sweep(enqueuer=enqueuer)  # the second run finds them marked: nothing again
    by_id = {c["event_id"]: c for c in enqueuer.calls}
    assert set(by_id) == {old, notice}
    ev = row(old)
    assert by_id[old] == {
        "event_id": old,
        "channel_id": world["a"],
        "event_key_hash": ev.event_key_hash,
        "partition_key": by_id[old]["partition_key"],
        "notice": False,
    }
    assert len(by_id[old]["partition_key"]) == 64
    assert (by_id[notice]["notice"], by_id[notice]["partition_key"]) == (True, None)
    assert len(enqueuer.calls) == 2
    assert row(old).enqueued_at is not None and row(notice).enqueued_at is not None
    assert row(fresh).enqueued_at is None and row(marked).enqueued_at == ago(minutes=4)
    assert (report.reenqueued, report.reenqueue_failed) == (2, 0)


def test_a_failing_enqueue_leaves_the_event_unmarked_counts_it_and_never_leaks_the_error_message(world):
    event_id = put(world, "queued", received_at=ago(minutes=5))
    enqueuer = RecordingEnqueuer()
    enqueuer.fail = True
    with capture_app_logs() as lines:
        report = sweep(enqueuer=enqueuer)
    assert row(event_id).enqueued_at is None and row(event_id).status == "queued"
    assert (report.reenqueued, report.reenqueue_failed) == (0, 1)
    assert not any(SECRET_TEXT in line for line in lines)


# ------------------------------------------------------------------ (c) lost workflows


@pytest.mark.parametrize(
    ("status", "workflow_status"),
    [
        ("running", "ERROR"),
        ("running", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"),
        ("queued", "CANCELLED"),
        ("replying", "SUCCESS"),  # the finish step ran out of retries: the workflow ended, the event did not
    ],
)
def test_an_open_event_whose_workflow_is_final_fails_as_workflow_lost(world, status, workflow_status):
    event_id = put(world, status, received_at=ago(minutes=20), enqueued_at=ago(minutes=20))
    ops = Ops()
    ops.set(event_id, workflow_status)
    report = sweep(ops)
    ev = row(event_id)
    assert (ev.status, ev.error_code) == ("failed", "WORKFLOW_LOST") and ev.finished_at is not None
    _no_payload(event_id)
    assert report.workflow_lost == 1 and ops.cancelled == []


def test_open_events_with_a_live_unknown_or_missing_workflow_are_left_alone(world):
    live = put(world, "running", received_at=ago(minutes=20), enqueued_at=ago(minutes=20), started_at=ago(minutes=20))
    waiting = put(world, "queued", received_at=ago(minutes=20), enqueued_at=ago(minutes=20), ext="b-conversation")
    unknown = put(world, "queued", received_at=ago(minutes=20), enqueued_at=ago(minutes=20), ext="c-conversation")
    ops = Ops()
    ops.set(live, "PENDING")
    ops.set(waiting, "ENQUEUED")
    report = sweep(ops)
    assert [row(i).status for i in (live, waiting, unknown)] == ["running", "queued", "queued"]
    assert report.workflow_lost == 0 and ops.cancelled == []


def test_a_terminal_event_is_never_looked_up_or_changed(world):
    done = put(world, "replied", received_at=ago(minutes=20), finished_at=ago(minutes=10))
    ops = Ops()
    ops.set(done, "ERROR")
    sweep(ops)
    assert row(done).status == "replied" and ops.looked_up == []


# ------------------------------------------------------------------ (c2) overdue workflows


def test_a_pending_workflow_far_past_its_deadline_is_cancelled_in_dbos_and_its_event_fails(world):
    stale = put(world, "running", received_at=ago(days=1), enqueued_at=ago(days=1), started_at=ago(days=1))
    ops = Ops()
    ops.set(stale, "PENDING")
    report = sweep(ops, stuck_event_hours=24 * 30)
    ev = row(stale)
    assert (ev.status, ev.error_code) == ("failed", "WORKFLOW_LOST")
    _no_payload(stale)
    assert ops.cancelled == [wid(stale)]
    assert (report.workflow_overdue_cancelled, report.workflow_lost) == (1, 0)


def test_workflows_within_their_deadline_are_never_cancelled_even_when_the_event_is_hours_old(world):
    inside = put(world, "running", received_at=ago(minutes=50), enqueued_at=ago(minutes=50), started_at=ago(minutes=50))
    queued = put(world, "queued", received_at=ago(hours=5), enqueued_at=ago(hours=5), ext="q-conversation")
    deadline_in_future = put(
        world, "running", received_at=ago(days=1), enqueued_at=ago(days=1), started_at=ago(days=1), ext="d-conversation"
    )
    ops = Ops()
    ops.set(inside, "PENDING")
    ops.set(queued, "ENQUEUED")
    ops.set(deadline_in_future, "PENDING", int(NOW.timestamp() * 1000) + 60_000)  # DBOS says it still has a minute
    report = sweep(ops, stuck_event_hours=24 * 30)
    assert [row(i).status for i in (inside, queued, deadline_in_future)] == ["running", "queued", "running"]
    assert ops.cancelled == [] and report.workflow_overdue_cancelled == 0


def test_a_failing_dbos_cancel_leaves_the_event_open_for_the_next_run(world):
    stale = put(world, "running", received_at=ago(days=1), enqueued_at=ago(days=1), started_at=ago(days=1))
    ops = Ops()
    ops.set(stale, "PENDING")

    async def boom(_workflow_id):
        raise RuntimeError("dbos exploded " + SECRET_TEXT)

    ops._cancel = boom
    with capture_app_logs() as lines:
        report = sweep(ops, stuck_event_hours=24 * 30)
    assert row(stale).status == "running"
    assert (report.workflow_cancel_failed, report.workflow_overdue_cancelled) == (1, 0)
    assert not any(SECRET_TEXT in line for line in lines)


# ------------------------------------------------------------------ (a) kill switch


def test_with_the_kill_switch_off_queued_events_are_cancelled_with_their_text_cleared_and_nothing_is_enqueued(world):
    queued = put(world, "queued", received_at=ago(minutes=5))  # would be re-enqueued by (b) if (a) did not come first
    running = put(world, "running", received_at=ago(minutes=5), enqueued_at=ago(minutes=5), ext="r-conversation")
    other = put(world, "queued", received_at=ago(minutes=5), channel="b", ext="b-conversation")
    enqueuer = RecordingEnqueuer()
    off = cfg(enabled=False)
    report = asyncio.run(
        run_maintenance(NOW, cfg=off, enqueuer=enqueuer, workflow_ops=Ops().ops, workflow_timeout_s=3600.0)
    )
    for event_id in (queued, other):
        ev = row(event_id)
        assert ev.status == "cancelled" and ev.finished_at is not None
        _no_payload(event_id)
    assert row(running).status == "running"  # an in-flight turn is not a queued event: its own begin/send checks stop it
    assert enqueuer.calls == [] and report.cancelled_kill_switch == 2 and report.reenqueued == 0
    # Switched on again: the cancelled events stay cancelled and are never processed.
    sweep(enqueuer=enqueuer)
    assert row(queued).status == "cancelled" and enqueuer.calls == []


def test_with_the_kill_switch_on_queued_events_are_not_cancelled(world):
    queued = put(world, "queued", received_at=ago(seconds=5))
    assert sweep().cancelled_kill_switch == 0 and row(queued).status == "queued"


# ------------------------------------------------------------------ (f) DBOS retention and phase isolation


def test_the_dbos_retention_is_asked_for_the_cutoff_in_batches_until_a_short_batch(world):
    ops = Ops()
    calls = []

    async def retention(before, limit):
        calls.append((before, limit))
        return limit if len(calls) < 3 else 7

    ops._retention = retention
    report = sweep(ops, event_retention_days=7)
    assert [c[1] for c in calls] == [1000, 1000, 1000]
    assert all(c[0] == ago(days=7) for c in calls)
    assert report.dbos_workflows_deleted == 2007


def test_a_failing_phase_is_reported_by_name_and_the_other_phases_still_run(world):
    stuck = put(world, "queued", received_at=ago(hours=30), enqueued_at=ago(hours=30))
    old = put(world, "replied", received_at=ago(days=9), finished_at=ago(days=8))
    ops = Ops()
    ops.lookup_error = RuntimeError("dbos down " + SECRET_TEXT)
    with capture_app_logs() as lines:
        report = sweep(ops)
    assert report.failed_phases == ["workflows"]
    assert row(stuck).status == "failed" and not exists(old)
    assert report.stuck_failed == 1 and report.events_deleted == 1
    assert not any(SECRET_TEXT in line for line in lines)
    assert any("RuntimeError" in line for line in lines)


# ------------------------------------------------------------------ report and logging


def test_the_report_holds_counters_only_and_is_logged_at_info_or_warning(world):
    with capture_app_logs() as lines:
        quiet = sweep()
    quiet_lines = [line for line in lines if "input_channel.maintenance" in line]
    assert len(quiet_lines) == 1
    assert "failed_phases=-" in quiet_lines[0] and "stuck_failed=0" in quiet_lines[0]

    put(world, "running", received_at=ago(hours=30), enqueued_at=ago(hours=30))
    with capture_app_logs() as lines:
        loud = sweep()
    assert loud.stuck_failed == 1
    assert any("input_channel.maintenance" in line and "stuck_failed=1" in line for line in lines)
    for report in (quiet, loud):
        assert isinstance(report, MaintenanceReport)
        assert all(isinstance(v, (int, float, list)) for v in vars(report).values())
        assert SECRET_TEXT not in repr(report)


def test_the_log_level_is_warning_when_events_were_lost_or_stuck(world):
    import logging

    put(world, "running", received_at=ago(hours=30), enqueued_at=ago(hours=30))
    records: list[logging.LogRecord] = []
    target = logging.getLogger("services.input_channels.maintenance")

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    target.addHandler(handler)
    try:
        sweep()
        sweep()  # nothing left: INFO
    finally:
        target.removeHandler(handler)
    levels = [r.levelno for r in records if "input_channel.maintenance" in r.getMessage()]
    assert levels == [logging.WARNING, logging.INFO]


# ------------------------------------------------------------------ concurrency


def test_two_concurrent_sweeps_never_duplicate_an_effect(world):
    unenqueued = [put(world, "queued", received_at=ago(minutes=5), ext=f"conv-{i}") for i in range(6)]
    lost = [put(world, "running", received_at=ago(minutes=30), enqueued_at=ago(minutes=30), ext=f"lost-{i}") for i in range(4)]
    stuck = [put(world, "queued", received_at=ago(hours=40), enqueued_at=ago(hours=40), ext=f"stuck-{i}") for i in range(4)]
    old = [put(world, "replied", received_at=ago(days=10), finished_at=ago(days=9), ext=f"old-{i}") for i in range(5)]
    enqueuer = RecordingEnqueuer(delay=0.1)  # slow, so the two sweeps really overlap
    ops = Ops()
    for event_id in lost:
        ops.set(event_id, "ERROR")
    reports = run_in_threads([lambda: sweep(ops, enqueuer), lambda: sweep(ops, enqueuer)])
    assert all(isinstance(r, MaintenanceReport) for r in reports), reports
    # Effects, not calls: an enqueue is idempotent by workflow id (a second call is a no-op), so what must not be
    # duplicated is the outcome: every event marked exactly once, one workflow id per event, counted once.
    assert {c["event_id"] for c in enqueuer.calls} == set(unenqueued)
    assert len({wid(i) for i in unenqueued}) == 6
    assert all(row(i).enqueued_at is not None for i in unenqueued)
    assert sum(r.reenqueued for r in reports) == 6
    assert sum(r.workflow_lost for r in reports) == 4
    assert sum(r.stuck_failed for r in reports) == 4
    assert sum(r.events_deleted for r in reports) == 5
    assert all(r.failed_phases == [] for r in reports)
    assert {row(i).error_code for i in lost} == {"WORKFLOW_LOST"}
    assert {row(i).error_code for i in stuck} == {"STUCK_EVENT"}
    assert not any(exists(i) for i in old)


def test_the_sweep_never_touches_the_events_of_a_deleted_channel_and_survives_it(world):
    from db.database import SessionLocal
    from models.input_channel import InputChannel

    gone = put(world, "queued", received_at=ago(minutes=5), channel="b", ext="gone")
    s = SessionLocal()
    try:
        s.query(InputChannel).filter_by(id=world["b"]).delete()
        s.commit()
    finally:
        s.close()
    assert not exists(gone)  # the cascade removed it: nothing left to enqueue, cancel or fail
    enqueuer = RecordingEnqueuer()
    report = sweep(enqueuer=enqueuer)
    assert enqueuer.calls == [] and report.failed_phases == []


# ------------------------------------------------------------------ (d) cancels the workflow first


def test_a_stuck_event_has_its_live_workflow_cancelled_before_it_is_failed(world):
    stuck = put(world, "running", received_at=ago(hours=30), enqueued_at=ago(hours=30))
    done = put(world, "queued", received_at=ago(hours=30), enqueued_at=ago(hours=30), ext="done-conversation")
    ops = Ops()
    ops.set(stuck, "PENDING", int(NOW.timestamp() * 1000) + 3_600_000)  # within DBOS's deadline: (c2) leaves it
    ops.set(done, "SUCCESS")  # (c) fails this one as lost first; nothing to cancel
    report = sweep(ops)
    assert ops.cancelled == [wid(stuck)]
    assert (row(stuck).status, row(stuck).error_code) == ("failed", "STUCK_EVENT")
    _no_payload(stuck)
    assert report.stuck_failed == 1 and report.workflow_lost == 1


def test_stuck_events_are_failed_and_their_text_removed_even_when_dbos_is_down(world):
    stuck = put(world, "running", received_at=ago(hours=30), enqueued_at=ago(hours=30))
    ops = Ops()
    ops.lookup_error = RuntimeError("dbos down")
    report = sweep(ops)
    assert (row(stuck).status, row(stuck).error_code) == ("failed", "STUCK_EVENT")
    _no_payload(stuck)
    assert report.stuck_failed == 1 and report.workflow_cancel_failed >= 1 and "stuck" not in report.failed_phases


def test_the_stuck_limit_is_never_below_what_a_healthy_event_can_wait(world):
    # timeout 3600 s: (5 + 1) * 3600 + 600 s = 6.2 h, so a configured 1 h is raised to 7 h.
    young = put(world, "running", received_at=ago(hours=3), enqueued_at=ago(hours=3))
    old = put(world, "running", received_at=ago(hours=8), enqueued_at=ago(hours=8), ext="old-conversation")
    report = sweep(stuck_event_hours=1)
    assert row(young).status == "running" and row(old).error_code == "STUCK_EVENT"
    assert report.stuck_failed == 1


# ------------------------------------------------------------------ (c2) from the DBOS clock; the re-check


def test_a_workflow_of_another_application_version_is_judged_by_the_normal_clock(world):
    created = int(ago(seconds=3600 + 700).timestamp() * 1000)  # past one workflow lifetime + the margin
    other = put(world, "queued", received_at=ago(hours=3), enqueued_at=ago(hours=3))
    same = put(world, "queued", received_at=ago(hours=3), enqueued_at=ago(hours=3), ext="same-conversation")
    live = put(world, "running", received_at=ago(hours=3), enqueued_at=ago(hours=3), started_at=ago(hours=3), ext="c3")
    ops = Ops()
    ops.set(other, "ENQUEUED", None, created, "v1")
    ops.set(same, "ENQUEUED", None, created, "v2")  # both wait behind their queue: 6 workflow lifetimes
    # An old pod's turn: created long ago, but its DBOS deadline (set at dequeue time) is still ahead.
    ops.set(live, "PENDING", int(ago(seconds=-300).timestamp() * 1000), created, "v1")
    report = sweep(ops)
    assert ops.cancelled == []
    assert row(other).status == "queued" and row(same).status == "queued" and row(live).status == "running"
    assert report.workflow_overdue_cancelled == 0


def test_an_old_event_whose_workflow_was_just_created_is_not_cancelled(world):
    old_event = put(world, "queued", received_at=ago(hours=7), enqueued_at=ago(hours=7))
    ops = Ops()
    ops.set(old_event, "ENQUEUED", None, int(NOW.timestamp() * 1000))  # (b) just re-enqueued it: created now
    sweep(ops, stuck_event_hours=24 * 30)
    assert ops.cancelled == [] and row(old_event).status == "queued"


def test_a_workflow_that_finishes_between_the_scan_and_the_cancel_is_not_cancelled(world):
    stale = put(world, "running", received_at=ago(days=1), enqueued_at=ago(days=1), started_at=ago(days=1))
    ops = Ops()
    ops.set(stale, "PENDING")
    real = ops._lookup
    calls = []

    async def changing(ids):
        calls.append(list(ids))
        if len(calls) >= 2:
            ops.set(stale, "SUCCESS")
        return await real(ids)

    ops._lookup = changing
    report = sweep(ops, stuck_event_hours=24 * 30)
    assert ops.cancelled == [] and report.workflow_overdue_cancelled == 0 and row(stale).status == "running"


# ------------------------------------------------------------------ (f) hourly, and the summary


def test_the_dbos_retention_runs_only_at_minute_zero(world):
    from datetime import timedelta

    ops = Ops()
    sweep(ops, now=NOW + timedelta(minutes=30))
    assert ops.retention_calls == []
    sweep(ops, now=NOW)
    assert len(ops.retention_calls) == 1


def test_the_summary_has_a_duration_and_warns_on_enqueue_and_cancel_failures(world):
    put(world, "queued", received_at=ago(minutes=5))
    enqueuer = RecordingEnqueuer()
    enqueuer.fail = True
    report = sweep(enqueuer=enqueuer)
    assert report.duration_ms > 0 and report.truncated_phases == []
    assert report.reenqueue_failed == 1 and report.needs_attention


def test_the_reenqueue_phase_stops_at_its_time_budget_and_is_reported_as_truncated(world, monkeypatch):
    from services.input_channels import maintenance_phases

    ids = [put(world, "queued", received_at=ago(minutes=5), ext=f"slow-{i}") for i in range(4)]
    enqueuer = RecordingEnqueuer()
    monkeypatch.setattr(maintenance_phases, "REENQUEUE_BUDGET_S", 0.0)
    report = sweep(enqueuer=enqueuer)
    assert enqueuer.calls == [] and report.reenqueued == 0
    assert report.truncated_phases == ["reenqueue"] and report.needs_attention
    assert all(row(i).enqueued_at is None for i in ids)
    monkeypatch.setattr(maintenance_phases, "REENQUEUE_BUDGET_S", 40.0)
    report = sweep(enqueuer=enqueuer)  # the next run finishes the backlog
    assert report.reenqueued == 4 and report.truncated_phases == []
