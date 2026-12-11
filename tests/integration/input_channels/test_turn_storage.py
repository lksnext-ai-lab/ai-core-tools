"""Database failures inside the step functions (step_018 fix round): no message data in exceptions, bounded retries of
the reply write, the stored reply wins, and lock waits stay bounded after a committing helper."""

from __future__ import annotations

import pickle

import pytest
from db.database import SessionLocal
from models.input_channel_runtime import InputChannelEvent
from repositories import input_channel_repository as repo_module
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import agent_turn, reply_sender, turn_processor
from services.input_channels.runtime_errors import RuntimeBusyError, TurnStorageError
from sqlalchemy.exc import OperationalError, ProgrammingError

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import (
    arun,
    begin_event,
    post_event,
    workflow_id_of,
)

pytestmark = pytest.mark.integration

MARKER = "reply text that must never reach DBOS 7731"


def _db_error(kind):
    return kind(
        "UPDATE input_channel_event SET pending_reply=%(p)s",
        {"p": [MARKER]},
        Exception(MARKER),
    )


def _chain(exc):
    seen = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    return seen


def _assert_clean(exc):
    assert isinstance(exc, (TurnStorageError, RuntimeBusyError))
    for item in _chain(exc):
        assert MARKER not in str(item) and MARKER not in repr(item)
        assert MARKER.encode() not in pickle.dumps(item)
    assert (
        len(_chain(exc)) == 1
    )  # no __cause__ / __context__ reaches the original error


@pytest.mark.parametrize("kind", [OperationalError, ProgrammingError])
def test_store_reply_leaves_only_a_fixed_message(
    hook, agent, server, monkeypatch, kind
):
    event_id = post_event(hook)
    arun(begin_event(event_id))

    def boom(*args, **kwargs):
        raise _db_error(kind)

    monkeypatch.setattr(Repo, "store_pending_reply", boom)
    monkeypatch.setattr(agent_turn, "_sleep", lambda delay: None)
    with pytest.raises(TurnStorageError) as info:
        agent_turn.store_reply(event_id, [MARKER], None)
    _assert_clean(info.value)
    assert info.value.transient is (kind is OperationalError)


@pytest.mark.parametrize(
    "call",
    [
        lambda eid: turn_processor._begin(eid, workflow_id_of(eid)),
        lambda eid: agent_turn.prepare_turn(eid),
        lambda eid: turn_processor._finish(eid, "replied", None),
        lambda eid: reply_sender._prepare(eid, 0),
    ],
    ids=["begin", "prepare_turn", "finish", "send_prepare"],
)
def test_every_step_body_maps_database_errors(hook, agent, server, monkeypatch, call):
    event_id = post_event(hook)

    def boom(*args, **kwargs):
        raise _db_error(OperationalError)

    monkeypatch.setattr(Repo, "get_event", boom)
    with pytest.raises(TurnStorageError) as info:
        call(event_id)
    _assert_clean(info.value)


def test_a_transient_failure_after_the_write_returns_the_stored_reply(
    hook, agent, server, monkeypatch
):
    event_id = post_event(hook)
    arun(begin_event(event_id))
    real = agent_turn._store_once.__wrapped__
    state = {"n": 0}

    def commit_then_lose_the_connection(eid, parts, code):
        state["n"] += 1
        result = real(eid, parts, code)
        if state["n"] == 1:
            raise TurnStorageError(True)
        return result

    monkeypatch.setattr(agent_turn, "_store_once", commit_then_lose_the_connection)
    monkeypatch.setattr(agent_turn, "_sleep", lambda delay: None)
    result = agent_turn.store_reply(event_id, ["answer"], "AGENT_ERROR")
    assert (result.parts, result.error_code) == (1, "AGENT_ERROR") and state["n"] == 2
    assert row(event_id).pending_reply == ["answer"]


def test_the_stored_reply_wins_over_a_second_writer(hook, agent, server):
    event_id = post_event(hook)
    arun(begin_event(event_id))
    first = agent_turn.store_reply(event_id, ["one", "two"], "AGENT_ERROR")
    second = agent_turn.store_reply(event_id, ["other"], None)
    assert first.parts == 2 and (second.parts, second.error_code) == (2, "AGENT_ERROR")
    assert row(event_id).pending_reply == ["one", "two"]


def test_store_reply_for_a_gone_or_terminal_event_is_zero(hook, agent, server):
    event_id = post_event(hook)
    arun(turn_processor.finish_event(event_id, "cancelled", None))
    assert agent_turn.store_reply(event_id, ["x"], None).parts == 0
    assert agent_turn.store_reply(event_id + 10_000_000, ["x"], None).parts == 0


def test_agent_started_at_update_has_a_bounded_lock_wait(
    hook, agent, server, monkeypatch
):
    """The SET LOCAL of the first transaction lapsed when ``bind_conversation`` committed: the update re-arms it."""
    event_id = post_event(hook)
    arun(begin_event(event_id))
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "300ms")
    holder = SessionLocal()
    try:
        holder.query(InputChannelEvent).filter_by(id=event_id).with_for_update().one()
        with pytest.raises(RuntimeBusyError):
            agent_turn.prepare_turn(event_id)
    finally:
        holder.rollback()
        holder.close()
    assert row(event_id).agent_started_at is None  # nothing written
