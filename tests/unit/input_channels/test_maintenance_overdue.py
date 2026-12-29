"""Conservativeness of maintenance phase (c2): only a live workflow far past its deadline is touched."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from repositories.input_channel_maintenance_repository import OpenEventRef
from services.input_channels import maintenance_common as mc
from services.input_channels import maintenance_workflows as mw
from services.input_channels.maintenance_report import MaintenanceReport
from services.input_channels.maintenance_workflows import (
    OVERDUE_MARGIN_S,
    WorkflowOps,
    WorkflowState,
    workflow_overdue,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
TIMEOUT = 3600.0
MARGIN = timedelta(seconds=OVERDUE_MARGIN_S)


def overdue(state, *, received=None, started=None, max_queued=5):
    return workflow_overdue(
        state,
        received_at=received if received is not None else NOW,
        started_at=started,
        now=NOW,
        timeout_s=TIMEOUT,
        max_queued=max_queued,
    )


@pytest.mark.parametrize("status", ["SUCCESS", "ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED", "DELAYED", "X"])
def test_only_live_workflows_can_be_overdue(status):
    assert overdue(WorkflowState(status), received=NOW - timedelta(days=30)) is False


def test_a_pending_workflow_within_its_timeout_is_never_touched():
    started = NOW - timedelta(seconds=TIMEOUT - 1)
    assert overdue(WorkflowState("PENDING"), received=started, started=started) is False


def test_a_pending_workflow_past_its_timeout_but_inside_the_margin_is_not_touched():
    started = NOW - timedelta(seconds=TIMEOUT) - MARGIN + timedelta(seconds=1)
    assert overdue(WorkflowState("PENDING"), received=started, started=started) is False


def test_a_pending_workflow_past_timeout_and_margin_is_overdue():
    started = NOW - timedelta(seconds=TIMEOUT) - MARGIN - timedelta(seconds=1)
    assert overdue(WorkflowState("PENDING"), received=started, started=started) is True


def test_the_dbos_deadline_wins_over_the_event_times_for_a_pending_workflow():
    old = NOW - timedelta(days=2)
    future = int((NOW + timedelta(seconds=30)).timestamp() * 1000)
    past_inside_margin = int((NOW - MARGIN + timedelta(seconds=5)).timestamp() * 1000)
    past_beyond_margin = int((NOW - MARGIN - timedelta(seconds=5)).timestamp() * 1000)
    assert overdue(WorkflowState("PENDING", future), received=old, started=old) is False
    assert overdue(WorkflowState("PENDING", past_inside_margin), received=old, started=old) is False
    assert overdue(WorkflowState("PENDING", past_beyond_margin), received=old, started=old) is True


def test_an_enqueued_workflow_may_wait_behind_the_whole_queue_of_its_conversation():
    waiting = NOW - timedelta(seconds=TIMEOUT * 6) + timedelta(seconds=60) - MARGIN
    assert overdue(WorkflowState("ENQUEUED"), received=waiting, max_queued=5) is False
    too_old = NOW - timedelta(seconds=TIMEOUT * 6) - MARGIN - timedelta(seconds=1)
    assert overdue(WorkflowState("ENQUEUED"), received=too_old, max_queued=5) is True
    # A shorter conversation queue shortens the wait.
    assert overdue(WorkflowState("ENQUEUED"), received=too_old, max_queued=0) is True
    assert overdue(WorkflowState("ENQUEUED"), received=NOW - timedelta(seconds=TIMEOUT * 2), max_queued=5) is False


async def test_reconcile_cancels_only_overdue_workflows_and_fails_only_what_it_cancelled(monkeypatch):
    fresh = NOW - timedelta(minutes=5)
    stale = NOW - timedelta(days=2)
    refs = [
        OpenEventRef(1, 7, "a" * 64, fresh, fresh),  # PENDING within its timeout
        OpenEventRef(2, 7, "b" * 64, stale, stale),  # PENDING far past it
        OpenEventRef(3, 7, "c" * 64, fresh, None),  # ENQUEUED, recent
        OpenEventRef(4, 7, "d" * 64, stale, None),  # ENQUEUED, ancient: cancel fails
        OpenEventRef(5, 7, "e" * 64, fresh, fresh),  # SUCCESS: lost
        OpenEventRef(6, 7, "f" * 64, fresh, None),  # unknown to DBOS: untouched
    ]
    wid = {r.id: mw.workflow_id_for(r.input_channel_id, r.event_key_hash) for r in refs}
    states = {
        wid[1]: WorkflowState("PENDING"),
        wid[2]: WorkflowState("PENDING"),
        wid[3]: WorkflowState("ENQUEUED"),
        wid[4]: WorkflowState("ENQUEUED"),
        wid[5]: WorkflowState("SUCCESS"),
    }
    cancelled: list[str] = []
    failed: list[tuple[list[int], str]] = []

    async def lookup(ids):
        return {i: states[i] for i in ids if i in states}

    async def cancel(workflow_id):
        if workflow_id == wid[4]:
            raise RuntimeError("DBOS exploded with text 4711")
        cancelled.append(workflow_id)

    async def retention(before, limit):
        return 0

    mw.reset_cursor()
    monkeypatch.setattr(mw, "_open_page", lambda after_id: refs if after_id == 0 else [])
    monkeypatch.setattr(mw, "_fail", lambda ids, code, now: failed.append((list(ids), code)) or len(ids))
    result = MaintenanceReport()
    await mw.reconcile_workflows(
        NOW, WorkflowOps(lookup, cancel, retention), timeout_s=TIMEOUT, max_queued=5, report=result
    )
    assert cancelled == [wid[2]]  # never the fresh PENDING, the recent ENQUEUED or the unknown one
    assert sorted(failed) == [([2], "WORKFLOW_LOST"), ([5], "WORKFLOW_LOST")]
    assert (result.workflow_lost, result.workflow_overdue_cancelled, result.workflow_cancel_failed) == (1, 1, 1)


def test_every_clock_starts_at_the_dbos_creation_time_not_at_the_event():
    ancient = NOW - timedelta(days=30)
    just_created = int(NOW.timestamp() * 1000)
    # A workflow the sweep just re-enqueued for an ancient event is brand new in DBOS: never overdue.
    assert overdue(WorkflowState("ENQUEUED", None, just_created), received=ancient) is False
    assert overdue(WorkflowState("PENDING", None, just_created), received=ancient) is False
    old_created = int((NOW - timedelta(days=2)).timestamp() * 1000)
    assert overdue(WorkflowState("ENQUEUED", None, old_created), received=NOW) is True


def _ms(moment):
    return int(moment.timestamp() * 1000)


_KW = {"received_at": NOW, "started_at": None, "now": NOW, "timeout_s": TIMEOUT, "max_queued": 5}


def test_the_application_version_of_a_workflow_never_changes_its_clock():
    created = NOW - timedelta(seconds=TIMEOUT) - MARGIN - timedelta(seconds=5)  # past one lifetime + the margin
    for version in ("old", "new", None):
        # ENQUEUED: the normal clock (created + (max_queued + 1) * timeout + margin), whatever the version
        assert workflow_overdue(WorkflowState("ENQUEUED", None, _ms(created), version), **_KW) is False
    far = NOW - timedelta(seconds=6 * TIMEOUT) - MARGIN - timedelta(seconds=5)
    for version in ("old", "new", None):
        assert workflow_overdue(WorkflowState("ENQUEUED", None, _ms(far), version), **_KW) is True


def test_an_other_version_pending_workflow_within_its_dbos_deadline_is_not_overdue():
    # Created long ago (it waited in the queue), but DBOS set its deadline at dequeue time and it is still ahead.
    created = NOW - timedelta(seconds=TIMEOUT) - MARGIN - timedelta(seconds=5)
    deadline = NOW + timedelta(seconds=60)
    state = WorkflowState("PENDING", _ms(deadline), _ms(created), "old-pod-version")
    assert workflow_overdue(state, **_KW) is False
    past = WorkflowState("PENDING", _ms(NOW - MARGIN - timedelta(seconds=5)), _ms(created), "old-pod-version")
    assert workflow_overdue(past, **_KW) is True


async def test_a_workflow_that_moved_on_before_the_cancel_is_left_alone(monkeypatch):
    stale = NOW - timedelta(days=2)
    ref = OpenEventRef(1, 7, "a" * 64, stale, stale)
    wid = mw.workflow_id_for(7, "a" * 64)
    answers = iter([WorkflowState("PENDING"), WorkflowState("SUCCESS")])  # first the scan, then the re-check
    cancelled: list[str] = []

    async def lookup(ids):
        return {wid: next(answers)}

    async def cancel(workflow_id):
        cancelled.append(workflow_id)

    async def retention(before, limit):
        return 0

    mw.reset_cursor()
    monkeypatch.setattr(mw, "_open_page", lambda after_id: [ref] if after_id == 0 else [])
    monkeypatch.setattr(mw, "_fail", lambda ids, code, now: len(ids))
    report = MaintenanceReport()
    await mw.reconcile_workflows(
        NOW, WorkflowOps(lookup, cancel, retention), timeout_s=TIMEOUT, max_queued=5, report=report
    )
    assert cancelled == [] and report.workflow_overdue_cancelled == 0


async def test_the_cursor_resumes_after_a_full_budget_and_wraps_on_a_short_page(monkeypatch):
    monkeypatch.setattr(mw, "BATCH", 2)
    monkeypatch.setattr(mw, "MAX_BATCHES", 1)
    pages = {0: [OpenEventRef(1, 7, "a" * 64, NOW, None), OpenEventRef(2, 7, "b" * 64, NOW, None)], 2: [OpenEventRef(3, 7, "c" * 64, NOW, None)]}
    seen: list[int] = []

    def page(after_id):
        seen.append(after_id)
        return pages.get(after_id, [])

    async def lookup(ids):
        return {}

    async def never(*_a):
        raise AssertionError

    monkeypatch.setattr(mw, "_open_page", page)
    mw.reset_cursor()
    ops = WorkflowOps(lookup, never, never)
    report = MaintenanceReport()
    await mw.reconcile_workflows(NOW, ops, timeout_s=TIMEOUT, max_queued=5, report=report)
    assert seen == [0] and report.truncated_phases == ["workflows"]  # budget used up: resumes after id 2
    await mw.reconcile_workflows(NOW, ops, timeout_s=TIMEOUT, max_queued=5, report=report)
    assert seen == [0, 2]  # short page: wrapped
    await mw.reconcile_workflows(NOW, ops, timeout_s=TIMEOUT, max_queued=5, report=report)
    assert seen == [0, 2, 0]


async def test_a_phase_that_uses_its_whole_batch_budget_is_reported_as_truncated(monkeypatch):
    monkeypatch.setattr(mc, "MAX_BATCHES", 2)
    monkeypatch.setattr(mc, "transaction", lambda work: work(None))
    report = MaintenanceReport()
    assert await mc.drain(lambda db: mc.BATCH, report, "retention") == 2 * mc.BATCH
    assert report.truncated_phases == ["retention"]
    quiet = MaintenanceReport()
    assert await mc.drain(lambda db: 3, quiet, "retention") == 3 and quiet.truncated_phases == []


def test_a_truncated_phase_needs_attention_and_is_named_once():
    report = MaintenanceReport()
    assert report.needs_attention is False
    report.truncate("retention")
    report.truncate("retention")  # the retention phase drains twice: still one name
    report.truncate("reenqueue")
    assert report.truncated_phases == ["retention", "reenqueue"]
    assert report.needs_attention is True
    assert report.as_fields()["truncated_phases"] == "retention,reenqueue"
