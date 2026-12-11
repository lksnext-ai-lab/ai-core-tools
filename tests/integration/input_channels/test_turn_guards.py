"""Event ownership rules of the turn workflow (step_019): the workflow-id check and "end only an unstarted event"."""

from __future__ import annotations

import pytest
from db.database import SessionLocal
from models.input_channel_runtime import InputChannelEvent
from repositories.input_channel_runtime_repository import utcnow
from services.input_channels import turn_processor
from services.input_channels.step_results import BeginAction
from services.input_channels.workflow_port import workflow_id_for

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import (
    arun,
    begin_event,
    post_event,
    workflow_id_of,
)

pytestmark = pytest.mark.integration


def _set(event_id: int, status: str | None = None, **fields) -> None:
    s = SessionLocal()
    try:
        values = dict(fields)
        if status is not None:
            values["status"] = status
        s.query(InputChannelEvent).filter_by(id=event_id).update(values)
        s.commit()
    finally:
        s.close()


def test_begin_checks_the_workflow_id_against_the_event(hook):
    event_id = post_event(hook)
    ev = row(event_id)
    wrong = workflow_id_for(ev.input_channel_id, "0" * 64)
    assert arun(turn_processor.begin_event(event_id, wrong)).action is BeginAction.STOP
    assert row(event_id).status == "queued"  # untouched
    other_channel = workflow_id_for(ev.input_channel_id + 1, ev.event_key_hash)
    assert (
        arun(turn_processor.begin_event(event_id, other_channel)).action
        is BeginAction.STOP
    )
    assert arun(turn_processor.begin_event(event_id, "")).action is BeginAction.STOP
    assert row(event_id).status == "queued"
    first = arun(begin_event(event_id))
    assert first.action is BeginAction.RUN and row(event_id).status == "running"
    assert arun(begin_event(event_id)).action is BeginAction.RUN  # reentrant


def test_a_turn_begin_carries_the_conversation_key_of_its_thread(hook):
    event_id = post_event(hook)
    outcome = arun(begin_event(event_id))
    assert outcome.action is BeginAction.RUN
    assert (
        len(outcome.conversation_key) == 64 and int(outcome.conversation_key, 16) >= 0
    )
    s = SessionLocal()
    try:
        from repositories.input_channel_runtime_repository import (
            InputChannelRuntimeRepository as Repo,
        )

        assert (
            outcome.conversation_key
            == Repo.get_thread(s, row(event_id).thread_id).conversation_key_hash
        )
    finally:
        s.close()


def test_a_queued_or_just_begun_event_is_ended_by_the_guard_timeout_path(hook):
    queued = post_event(hook)
    assert arun(
        turn_processor.fail_unstarted_event(
            queued, "CONVERSATION_BUSY_TIMEOUT", workflow_id_of(queued)
        )
    )
    ev = row(queued)
    assert (ev.status, ev.error_code, ev.pending_text) == (
        "failed",
        "CONVERSATION_BUSY_TIMEOUT",
        None,
    )
    assert hook.channel().last_error_code == "CONVERSATION_BUSY_TIMEOUT"
    begun = post_event(hook)
    arun(begin_event(begun))
    assert (
        arun(
            turn_processor.fail_unstarted_event(
                begun, "AGENT_ERROR", workflow_id_of(begun)
            )
        )
        is True
    )
    assert row(begun).status == "failed"


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "running", "agent_started_at": utcnow()},
        {"status": "running", "pending_reply": ["a reply"]},
        {"status": "replying"},
    ],
    ids=["agent_started", "reply_stored", "replying"],
)
def test_an_event_another_holder_works_on_is_never_ended_from_the_timeout_path(
    hook, fields
):
    event_id = post_event(hook)
    _set(event_id, **fields)
    before = row(event_id)
    assert not arun(
        turn_processor.fail_unstarted_event(
            event_id, "CONVERSATION_BUSY_TIMEOUT", workflow_id_of(event_id)
        )
    )
    after = row(event_id)
    assert (after.status, after.error_code) == (before.status, None)
    assert after.pending_text is not None  # the payload of a live event is kept


def test_the_agent_starting_between_the_read_and_the_write_keeps_the_event_alive(
    hook, monkeypatch
):
    """The compare-and-set is one statement: a holder that commits ``agent_started_at`` just before it wins."""
    event_id = post_event(hook)
    arun(begin_event(event_id))
    real = turn_processor.registry.finish_unstarted

    def holder_starts_first(db, eid, code, now):
        _set(eid, agent_started_at=utcnow())
        return real(db, eid, code, now)

    monkeypatch.setattr(
        turn_processor.registry, "finish_unstarted", holder_starts_first
    )
    assert not arun(
        turn_processor.fail_unstarted_event(
            event_id, "AGENT_ERROR", workflow_id_of(event_id)
        )
    )
    ev = row(event_id)
    assert ev.status == "running" and ev.pending_text is not None


def test_a_foreign_workflow_id_cannot_end_the_event(hook):
    event_id = post_event(hook)
    wrong = workflow_id_for(row(event_id).input_channel_id, "1" * 64)
    assert not arun(turn_processor.fail_unstarted_event(event_id, "AGENT_ERROR", wrong))
    assert row(event_id).status == "queued"


def test_a_terminal_or_missing_event_is_left_alone(hook):
    event_id = post_event(hook)
    wid = workflow_id_of(event_id)
    arun(turn_processor.finish_event(event_id, "cancelled", None))
    assert not arun(turn_processor.fail_unstarted_event(event_id, "AGENT_ERROR", wid))
    assert row(event_id).status == "cancelled"
    assert not arun(turn_processor.fail_unstarted_event(10**12, "AGENT_ERROR", wid))
