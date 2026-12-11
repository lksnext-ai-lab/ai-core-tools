"""Event registry on the real database, with real concurrency: dedupe, capacity, notices, terminal writes.

Rows are committed through independent ``SessionLocal()`` sessions (threads) and removed by the ``world`` fixture.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter
from datetime import timedelta

import pytest
from db.database import SessionLocal
from models.input_channel import InputChannel
from models.input_channel_runtime import InputChannelEvent, InputChannelThread
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from schemas.input_channel_schemas import InputChannelUpdate
from services.input_channels import event_registry as registry
from services.input_channels import purge
from services.input_channels.attribution import AgentInput
from services.input_channels.channel_service import InputChannelService
from services.input_channels.event_registry import (
    Duplicate,
    Registered,
    RegisterFlags,
    Silent,
)
from services.input_channels.hashing import conversation_key_hash, event_key_hash
from services.input_channels.runtime_errors import RuntimeBusyError
from services.input_channels.system_messages import SystemMessageKey
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

from tests.integration.input_channels.runtime_support import (
    EXT,
    NOW,
    SECRET_TEXT,
    count_events,
    do_register,
    message,
    row,
    run_in_threads,
    seed,
    wait_for_lock_waiter,
)

pytestmark = pytest.mark.integration

# ------------------------------------------------------------- dedupe (AC-14)


def test_same_event_registered_from_two_threads_gives_one_row_one_registered_one_duplicate(
    world,
):
    results = run_in_threads([lambda: do_register(world, "act-1")] * 2)
    kinds = Counter(type(r) for r in results)
    assert kinds == {Registered: 1, Duplicate: 1}, results
    dup = next(r for r in results if isinstance(r, Duplicate))
    reg = next(r for r in results if isinstance(r, Registered))
    assert dup.event_id == reg.event_id and dup.event_key_hash == event_key_hash(
        EXT, "act-1"
    )
    assert (
        dup.partition_key == conversation_key_hash(world["a"], EXT)
        and dup.terminal is False
    )
    assert count_events(world) == 1


def test_duplicate_of_a_terminal_event_is_reported_terminal(world):
    first = do_register(world, "act-t")
    s = SessionLocal()
    assert registry.finish(s, first.event_id, "failed", "AGENT_ERROR", NOW)
    s.close()
    again = do_register(world, "act-t")
    assert (
        isinstance(again, Duplicate)
        and again.terminal is True
        and again.event_id == first.event_id
    )


# ------------------------------------------------------ capacity (AC-15 DB)


def test_capacity_with_one_running_and_five_queued_gives_a_busy_notice_without_text(
    world,
):
    seed(world, ["running"] + ["queued"] * 5)
    out = do_register(world, "new")
    assert isinstance(out, Registered) and out.notice is True
    ev = row(out.event_id)
    assert (ev.action, ev.notice_key, ev.status, ev.pending_text) == (
        "notice",
        "busy",
        "queued",
        None,
    )


def test_capacity_with_five_queued_and_none_running_is_busy_too(world):
    seed(world, ["queued"] * 5)
    out = do_register(world, "new")
    assert out.notice is True and row(out.event_id).notice_key == "busy"


def test_four_queued_still_accepts_a_turn_and_the_running_one_does_not_count(world):
    seed(world, ["running", "replying"] + ["queued"] * 4)
    out = do_register(world, "new")
    assert isinstance(out, Registered) and out.notice is False
    ev = row(out.event_id)
    assert (ev.action, ev.status, ev.pending_text, ev.notice_key) == (
        "run_agent",
        "queued",
        SECRET_TEXT,
        None,
    )
    assert ev.reply_ref == {
        "service_url": "https://smba.trafficmanager.net/emea/",
        "conversation_id": EXT,
    }


def test_six_concurrent_registers_with_four_queued_give_exactly_one_more_turn(world):
    seed(world, ["queued"] * 4)
    results = run_in_threads(
        [(lambda i=i: do_register(world, f"burst-{i}")) for i in range(6)]
    )
    assert all(isinstance(r, Registered) for r in results), results
    assert Counter(r.notice for r in results) == {False: 1, True: 5}
    s = SessionLocal()
    waiting = Repo.count_waiting_run_events(
        s, s.query(InputChannelThread).filter_by(input_channel_id=world["a"]).one().id
    )
    s.close()
    assert waiting == 5  # the 4 seeded + the single accepted turn; notices do not count


def test_another_conversation_has_its_own_capacity(world):
    seed(world, ["queued"] * 5)
    out = do_register(world, "other", ext="19:other@thread.v2")
    assert out.notice is False


# ----------------------------------------------- rate decisions and notices


def test_rate_limited_gets_one_notice_per_window_and_the_rest_are_silent_discarded_rows(
    world,
):
    first = do_register(world, "limited-1", rate_limited=True)
    assert isinstance(first, Registered) and first.notice is True
    out = do_register(world, "limited-2", rate_limited=True)
    assert isinstance(out, Silent)
    s = SessionLocal()
    ev = (
        s.query(InputChannelEvent)
        .filter_by(
            input_channel_id=world["a"], event_key_hash=event_key_hash(EXT, "limited-2")
        )
        .one()
    )
    s.close()
    assert (ev.status, ev.pending_text, ev.pending_reply, ev.reply_ref) == (
        "discarded",
        None,
        None,
        None,
    )
    assert ev.finished_at is not None and ev.notice_key == "rate_limited"
    # A retried silent event stays a (terminal) duplicate and a duplicate never burns the window.
    again = do_register(world, "limited-2", rate_limited=True)
    assert (
        isinstance(again, Duplicate) and again.terminal is True and again.notice is True
    )
    dup_of_first = do_register(
        world, "limited-1", rate_limited=True, now=NOW + timedelta(seconds=500)
    )
    assert (
        isinstance(dup_of_first, Duplicate)
        and dup_of_first.terminal is False
        and dup_of_first.notice is True
    )
    # Inside the window: silent; once the window has passed: a new notice.
    assert isinstance(
        do_register(
            world, "limited-3", rate_limited=True, now=NOW + timedelta(seconds=59)
        ),
        Silent,
    )
    later = do_register(
        world, "limited-4", rate_limited=True, now=NOW + timedelta(seconds=61)
    )
    assert isinstance(later, Registered) and later.notice is True


def test_concurrent_rate_limited_registers_produce_exactly_one_notice(world):
    results = run_in_threads(
        [
            (lambda i=i: do_register(world, f"rl-{i}", rate_limited=True))
            for i in range(5)
        ]
    )
    kinds = Counter(type(r) for r in results)
    assert kinds == {Registered: 1, Silent: 4}, results
    s = SessionLocal()
    rows = s.query(InputChannelEvent).filter_by(input_channel_id=world["a"]).all()
    s.close()
    assert Counter(r.status for r in rows) == {"queued": 1, "discarded": 4}
    assert all(r.pending_text is None for r in rows)


def test_duplicate_reports_whether_it_is_a_notice(world):
    turn = do_register(world, "turn-1")
    notice = do_register(
        world,
        "notice-1",
        flags=RegisterFlags(notice_key=SystemMessageKey.EMPTY_MESSAGE),
        with_input=False,
    )
    assert do_register(world, "turn-1").notice is False
    assert do_register(world, "notice-1").notice is True
    assert isinstance(turn, Registered) and isinstance(notice, Registered)


def test_rate_notice_and_empty_message_notices_never_carry_text(world):
    limited = do_register(world, "r1", rate_limited=True)
    empty = do_register(
        world,
        "e1",
        flags=RegisterFlags(notice_key=SystemMessageKey.EMPTY_MESSAGE),
        with_input=False,
    )
    assert limited.notice and empty.notice
    assert (
        row(limited.event_id).notice_key == "rate_limited"
        and row(empty.event_id).notice_key == "empty_message"
    )
    assert (
        row(limited.event_id).pending_text is None
        and row(empty.event_id).pending_text is None
    )


# ------------------------------------------------- AC-45 at registry level


def test_pending_text_lives_until_a_terminal_state_then_everything_is_cleared(world):
    for i, terminal in enumerate(
        ["replied", "failed", "unknown", "discarded", "cancelled"]
    ):
        out = do_register(world, f"t-{i}")
        eid = out.event_id
        assert row(eid).pending_text == SECRET_TEXT  # queued
        s = SessionLocal()
        # running and replying keep the text (a recovered execution re-reads it)
        assert Repo.transition(s, eid, frozenset({"queued"}), "running", started_at=NOW)
        s.commit()
        assert row(eid).pending_text == SECRET_TEXT
        assert Repo.transition(
            s,
            eid,
            frozenset({"running"}),
            "replying",
            pending_reply=["part"],
            reply_ref={"k": "v"},
        )
        s.commit()
        ev = row(eid)
        assert (
            ev.pending_text == SECRET_TEXT
            and ev.pending_reply == ["part"]
            and ev.reply_ref == {"k": "v"}
        )
        assert registry.finish(
            s, eid, terminal, "SOME_CODE" if terminal == "failed" else None, NOW
        )
        s.close()
        ev = row(eid)
        assert ev.status == terminal and ev.finished_at is not None
        assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)


def test_finish_is_a_cas_and_updates_the_channel_status(world):
    out = do_register(world, "f1")
    s = SessionLocal()
    assert registry.finish(s, out.event_id, "failed", "AGENT_ERROR", NOW)
    assert (
        registry.finish(s, out.event_id, "replied", None, NOW) is False
    )  # already terminal: stop
    assert registry.finish(s, 10**12, "replied", None, NOW) is False  # no such event
    with pytest.raises(ValueError):
        registry.finish(s, out.event_id, "running", None, NOW)
    channel = s.get(InputChannel, world["a"])
    assert (
        channel.last_error_code == "AGENT_ERROR" and channel.last_error_at is not None
    )
    ok = do_register(world, "f2")
    assert (
        registry.finish(s, ok.event_id, "replied", None, NOW) is False
    )  # queued cannot jump to replied
    assert Repo.transition(s, ok.event_id, frozenset({"queued"}), "running")
    assert Repo.transition(s, ok.event_id, frozenset({"running"}), "replying")
    s.commit()
    assert registry.finish(s, ok.event_id, "replied", None, NOW)
    s.refresh(channel)
    assert channel.last_reply_at is not None
    s.close()


def test_finish_refuses_a_terminal_status_the_source_state_cannot_reach(world):
    queued = do_register(world, "unk-1").event_id
    s = SessionLocal()
    try:
        assert registry.finish(s, queued, "unknown", None, NOW) is False
        assert registry.finish(s, queued, "discarded", None, NOW) is False
    finally:
        s.close()
    ev = row(queued)
    assert (
        ev.status == "queued"
        and ev.pending_text == SECRET_TEXT
        and ev.finished_at is None
    )


def test_cancel_queued_for_channel_clears_text_and_leaves_running_and_other_channels_alone(
    world,
):
    queued = [do_register(world, f"q{i}").event_id for i in range(2)]
    running = seed(world, ["running"])[0]
    other = do_register(world, "o1", channel="b").event_id
    s = SessionLocal()
    assert registry.cancel_queued_for_channel(s, world["a"], NOW) == 2
    s.commit()
    s.close()
    for eid in queued:
        ev = row(eid)
        assert (ev.status, ev.pending_text, ev.pending_reply, ev.reply_ref) == (
            "cancelled",
            None,
            None,
            None,
        )
        assert ev.finished_at is not None
    assert row(running).status == "running" and row(running).pending_text == SECRET_TEXT
    assert row(other).status == "queued" and row(other).pending_text == SECRET_TEXT


def test_disabling_a_channel_through_the_service_cancels_its_queued_events_only(world):
    mine = do_register(world, "d1").event_id
    theirs = do_register(world, "d2", channel="b").event_id
    s = SessionLocal()
    try:
        cfg = InputChannelsConfig(
            **{
                **get_input_channels_config().__dict__,
                "public_base_url": "https://b.example.com",
            }
        )
        read = asyncio.run(
            InputChannelService(s, cfg).update(
                world["app"], world["a"], InputChannelUpdate(enabled=False)
            )
        )
        assert read.enabled is False
    finally:
        s.close()
    assert row(mine).status == "cancelled" and row(mine).pending_text is None
    assert row(theirs).status == "queued" and row(theirs).pending_text == SECRET_TEXT


def test_register_on_a_locked_channel_row_is_a_bounded_retryable_busy_and_writes_nothing(
    world, short_waits
):
    running = seed(world, ["running"])[0]
    holder = SessionLocal()
    try:
        holder.query(InputChannel).filter_by(
            id=world["a"]
        ).with_for_update().one()  # purge-style lock
        started = time.monotonic()
        with pytest.raises(RuntimeBusyError):
            do_register(world, "blocked")
        assert time.monotonic() - started < 5
        with pytest.raises(RuntimeBusyError):
            s = SessionLocal()
            try:
                registry.finish(s, running, "failed", "X", NOW)
            finally:
                s.close()
    finally:
        holder.rollback()
        holder.close()
    assert count_events(world) == 1  # only the seeded one


def test_register_for_a_deleted_channel_is_silent(world):
    s = SessionLocal()
    channel = s.get(InputChannel, world["b"])
    s.expunge(channel)
    s.query(InputChannel).filter_by(id=world["b"]).delete()
    s.commit()
    s.close()
    s = SessionLocal()
    try:
        out = registry.register(
            s,
            channel_id=channel.id,
            message=message("gone"),
            agent_input=AgentInput(text="x", truncated=False),
            flags=RegisterFlags(),
            max_waiting=5,
            now=NOW,
        )
    finally:
        s.close()
    assert isinstance(out, Silent)


# ------------------------------------------- finish versus the purge of the channel


@pytest.fixture
def long_waits(monkeypatch):
    from repositories import input_channel_repository as repo_module

    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")


def test_purge_waits_for_a_finish_in_flight_then_removes_the_finished_row(
    world, long_waits, monkeypatch
):
    event_id = seed(world, ["replying"])[0]
    inside, release = threading.Event(), threading.Event()
    original = Repo.transition

    def paused(db, *args, **kwargs):
        inside.set()  # the channel is locked FOR NO KEY UPDATE by now (lock order: channel before the event CAS)
        assert release.wait(20)
        return original(db, *args, **kwargs)

    monkeypatch.setattr(Repo, "transition", staticmethod(paused))
    out: dict = {}

    def finisher():
        s = SessionLocal()
        try:
            out["finish"] = registry.finish(s, event_id, "replied", None, NOW)
        except Exception as exc:  # noqa: BLE001
            out["finish_error"] = exc
        finally:
            s.close()

    def purger():
        s = SessionLocal()
        try:
            out["purged"] = purge.purge_channel(s, s.get(InputChannel, world["a"]))
        except Exception as exc:  # noqa: BLE001
            out["purge_error"] = exc
        finally:
            s.close()

    t1 = threading.Thread(target=finisher)
    t1.start()
    assert inside.wait(15)
    t2 = threading.Thread(target=purger)
    t2.start()
    wait_for_lock_waiter()  # the purge is provably blocked behind the finish
    release.set()
    t1.join(30)
    t2.join(30)
    assert not t1.is_alive() and not t2.is_alive()
    assert (
        out.get("finish") is True
        and "finish_error" not in out
        and "purge_error" not in out
    ), out
    s = SessionLocal()
    assert s.query(InputChannel).filter_by(id=world["a"]).count() == 0
    assert s.query(InputChannelEvent).filter_by(id=event_id).count() == 0
    s.close()


def test_finish_waits_for_a_purge_in_flight_then_reports_cancelled(world, long_waits):
    event_id = seed(world, ["replying"])[0]
    purger = SessionLocal()
    out: dict = {}
    try:
        purger.query(InputChannel).filter_by(
            id=world["a"]
        ).with_for_update().one()  # the purge's lock

        def finisher():
            s = SessionLocal()
            try:
                out["finish"] = registry.finish(s, event_id, "replied", None, NOW)
            except Exception as exc:  # noqa: BLE001
                out["error"] = exc
            finally:
                s.close()

        t = threading.Thread(target=finisher)
        t.start()
        wait_for_lock_waiter()
        purger.query(InputChannel).filter_by(id=world["a"]).delete()
        purger.commit()
        t.join(30)
        assert not t.is_alive()
    finally:
        purger.close()
    assert out == {"finish": False}


def test_purge_and_finish_racing_never_deadlock(world, long_waits):
    from tests.integration.input_channels.runtime_support import make_victim

    for i in range(5):
        _, channel_id = make_victim(world, f"race-{i}")
        ids = {"x": channel_id}
        event_id = seed(ids, ["replying"], channel="x")[0]

        def finisher(event_id=event_id):
            s = SessionLocal()
            try:
                return registry.finish(s, event_id, "replied", None, NOW)
            finally:
                s.close()

        def purger(channel_id=channel_id):
            s = SessionLocal()
            try:
                return purge.purge_channel(s, s.get(InputChannel, channel_id))
            finally:
                s.close()

        finished, purged = run_in_threads([finisher, purger])
        assert finished in (True, False) and isinstance(purged, list), (
            finished,
            purged,
        )
        s = SessionLocal()
        assert s.query(InputChannel).filter_by(id=channel_id).count() == 0
        assert s.query(InputChannelEvent).filter_by(id=event_id).count() == 0
        s.close()


def test_rate_budget_is_consumed_only_for_new_events_after_the_duplicate_check(world):
    spent = []

    def budget() -> bool:
        spent.append(1)
        return False

    def register(activity_id):
        s = SessionLocal()
        try:
            return registry.register(
                s,
                channel_id=world["a"],
                message=message(activity_id),
                agent_input=AgentInput(text="x", truncated=False),
                flags=RegisterFlags(),
                consume_rate_budget=budget,
                max_waiting=5,
                now=NOW,
            )
        finally:
            s.close()

    assert isinstance(register("budget-1"), Registered)
    assert isinstance(register("budget-1"), Duplicate)
    assert isinstance(register("budget-1"), Duplicate)
    assert len(spent) == 1
    assert isinstance(register("budget-2"), Registered)
    assert len(spent) == 2
