"""Conversation guard (session advisory lock on its own small engine) with real concurrency."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from db.database import SessionLocal
from services.input_channels import conversation_guard as guard_module
from services.input_channels.conversation_guard import (
    ConversationBusyTimeout,
    conversation_guard,
    dispose_guard_engine,
    guard_key,
    reopen_guard_engine,
)
from services.input_channels.hashing import conversation_key_hash
from services.input_channels.runtime_errors import GuardUnavailableError
from sqlalchemy import text

from tests.integration.input_channels.runtime_support import (
    EXT,
    advisory_locks_for,
    hold_guard,
    run_in_threads,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fresh_guard_engine():
    # An earlier test that ran the application lifespan (TestClient) leaves the guard closed by its final
    # shutdown dispose; this module needs a usable guard whatever ran before it.
    reopen_guard_engine()
    dispose_guard_engine()
    yield
    dispose_guard_engine()


def test_guard_never_overlaps_on_the_same_key_and_leaves_no_lock(world):
    key = conversation_key_hash(world["a"], EXT)
    spans: list = []

    def worker():
        async def main():
            async with conversation_guard(key, wait_s=20, poll_s=0.02):
                begin = time.monotonic()
                await asyncio.sleep(0.15)
                spans.append((begin, time.monotonic()))

        asyncio.run(main())

    results = run_in_threads([worker] * 3)
    assert all(r is None for r in results), results
    spans.sort()
    assert len(spans) == 3 and all(spans[i][1] <= spans[i + 1][0] for i in range(2)), (
        spans
    )
    assert advisory_locks_for(key) == 0


def test_guard_with_different_keys_runs_in_parallel(world):
    k1, k2 = (
        conversation_key_hash(world["a"], "x1"),
        conversation_key_hash(world["a"], "x2"),
    )
    inside = threading.Barrier(2)

    def worker(k):
        async def main():
            async with conversation_guard(k, wait_s=10, poll_s=0.02):
                await asyncio.get_running_loop().run_in_executor(
                    None, inside.wait, 5
                )  # both inside at once

        asyncio.run(main())

    results = run_in_threads([lambda: worker(k1), lambda: worker(k2)])
    assert all(r is None for r in results), results


def test_guard_times_out_with_a_fixed_error_and_the_holder_is_unaffected(world):
    key = conversation_key_hash(world["a"], EXT)
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(target=hold_guard, args=(key, started, release, marks))
    holder.start()
    try:
        assert started.wait(10)

        async def contender():
            async with conversation_guard(key, wait_s=0.3, poll_s=0.05):
                pytest.fail("must not enter")

        with pytest.raises(ConversationBusyTimeout) as exc:
            asyncio.run(contender())
        assert key not in str(exc.value)
        assert advisory_locks_for(key) == 1  # only the holder's
    finally:
        release.set()
        holder.join(10)
    assert advisory_locks_for(key) == 0


def test_killing_the_holders_connection_releases_the_lock_and_the_second_enters(world):
    key = conversation_key_hash(world["a"], EXT)
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(target=hold_guard, args=(key, started, release, marks))
    holder.start()
    try:
        assert started.wait(10)
        from services.input_channels.conversation_guard import guard_key

        killer = SessionLocal()
        pid = killer.execute(
            text(
                "SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted "
                "AND (classid::int::bit(32) || objid::int::bit(32))::bit(64)::bigint = :k"
            ),
            {"k": guard_key(key)},
        ).scalar()
        assert pid
        killer.execute(
            text("SELECT pg_terminate_backend(:p)"), {"p": pid}
        )  # process crash: the session dies
        killer.commit()
        killer.close()
        entered = threading.Event()

        async def second():
            async with conversation_guard(key, wait_s=10, poll_s=0.05):
                entered.set()

        asyncio.run(second())
        assert entered.is_set()
    finally:
        release.set()
        holder.join(15)
        assert (
            not holder.is_alive()
        )  # the dead holder's unlock failure did not hang or leak
    assert advisory_locks_for(key) == 0


def test_cancelling_a_waiter_releases_its_connection_and_does_not_take_the_lock(world):
    key = conversation_key_hash(world["a"], EXT)
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(target=hold_guard, args=(key, started, release, marks))
    holder.start()
    try:
        assert started.wait(10)

        async def main():
            async def waiter():
                async with conversation_guard(key, wait_s=30, poll_s=0.05):
                    pytest.fail("must not enter")

            task = asyncio.ensure_future(waiter())
            await asyncio.sleep(0.3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(main())
        assert advisory_locks_for(key) == 1
    finally:
        release.set()
        holder.join(10)
    assert advisory_locks_for(key) == 0


def test_cancelling_the_holder_inside_the_block_releases_the_lock(world):
    key = conversation_key_hash(world["a"], EXT)

    async def main():
        async def holder():
            async with conversation_guard(key, wait_s=5, poll_s=0.05):
                await asyncio.sleep(30)

        task = asyncio.ensure_future(holder())
        await asyncio.sleep(0.4)
        assert advisory_locks_for(key) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert advisory_locks_for(key) == 0


def test_guard_connections_come_from_its_own_pool_tagged_in_pg_stat_activity(world):
    key = conversation_key_hash(world["a"], "tagged")
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(target=hold_guard, args=(key, started, release, marks))
    holder.start()
    try:
        assert started.wait(10)
        s = SessionLocal()
        try:
            name = s.execute(
                text(
                    "SELECT a.application_name FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                    "WHERE l.locktype = 'advisory' AND l.granted "
                    "AND (l.classid::int::bit(32) || l.objid::int::bit(32))::bit(64)::bigint = :k"
                ),
                {"k": guard_key(key)},
            ).scalar()
        finally:
            s.close()
        assert name == guard_module.GUARD_APPLICATION_NAME
    finally:
        release.set()
        holder.join(10)


def test_a_saturated_guard_pool_fails_fast_as_unavailable_not_busy_without_touching_the_http_pool(
    world, monkeypatch
):
    from db.database import engine as http_engine

    monkeypatch.setattr(guard_module, "GUARD_POOL_TIMEOUT_S", 1)
    pool = guard_module.get_guard_engine().pool
    capacity = pool.size() + guard_module.GUARD_MAX_OVERFLOW
    started = [threading.Event() for _ in range(capacity)]
    release = threading.Event()
    holders = [
        threading.Thread(
            target=hold_guard,
            args=(conversation_key_hash(world["a"], f"k{i}"), started[i], release, []),
        )
        for i in range(capacity)
    ]
    for t in holders:
        t.start()
    try:
        assert all(e.wait(15) for e in started)
        checked_out_http = http_engine.pool.checkedout()

        async def overflow():
            async with conversation_guard(
                conversation_key_hash(world["a"], "one-too-many"), wait_s=5, poll_s=0.05
            ):
                pytest.fail("must not enter")

        began = time.monotonic()
        with pytest.raises(GuardUnavailableError) as exc:
            asyncio.run(overflow())
        assert not isinstance(exc.value, ConversationBusyTimeout)
        assert time.monotonic() - began < 4
        assert (
            http_engine.pool.checkedout() == checked_out_http
        )  # the HTTP pool was never involved
    finally:
        release.set()
        for t in holders:
            t.join(15)
    assert all(
        advisory_locks_for(conversation_key_hash(world["a"], f"k{i}")) == 0
        for i in range(capacity)
    )


def test_waiters_outnumbering_the_pool_do_not_block_a_turn_on_another_key(
    world, monkeypatch
):
    """Waiters give their connection back between polls, so only holders occupy pool slots."""
    from services.input_channels.conversation_guard import get_guard_engine

    pool = get_guard_engine().pool
    n_waiters = pool.size() + guard_module.GUARD_MAX_OVERFLOW + 4
    busy_key = conversation_key_hash(world["a"], "busy")
    other_key = conversation_key_hash(world["a"], "other")
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(
        target=hold_guard, args=(busy_key, started, release, marks)
    )
    holder.start()
    entered: list = []

    def waiter():
        async def main():
            async with conversation_guard(busy_key, wait_s=30, poll_s=0.05):
                entered.append(time.monotonic())

        asyncio.run(main())

    waiters = [threading.Thread(target=waiter) for _ in range(n_waiters)]
    try:
        assert started.wait(10)
        for t in waiters:
            t.start()
        time.sleep(0.5)  # every waiter has polled several times
        assert (
            pool.checkedout() <= 1 + n_waiters
        )  # sanity: nothing leaked beyond the poll checkouts

        async def other():
            async with conversation_guard(other_key, wait_s=5, poll_s=0.05):
                return True

        began = time.monotonic()
        assert asyncio.run(other()) is True
        assert time.monotonic() - began < 3
        assert not entered  # the waiters are still waiting for the holder
    finally:
        release.set()
        holder.join(15)
        for t in waiters:
            t.join(30)
    assert (
        len(entered) == n_waiters
    )  # all got in one after the other once the holder left
    assert advisory_locks_for(busy_key) == 0
