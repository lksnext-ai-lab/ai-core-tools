"""ContinuityStore and continuity_lock without a database (step_012). The repository is faked."""

from __future__ import annotations

import asyncio
import gc
import threading
from unittest.mock import MagicMock

import pytest
from services.a2a_client import continuity
from services.a2a_client.continuity import (
    ContinuityState,
    ContinuityStore,
    continuity_lock,
)


class FakeRepo:
    def __init__(self):
        self.rows: dict[tuple[int, int], tuple[str, str | None]] = {}
        self.calls: list[str] = []
        self.threads: list[int] = []
        self.fail: Exception | None = None
        self.delay = 0.0

    def _enter(self, name):
        self.calls.append(name)
        self.threads.append(threading.get_ident())
        if self.delay:
            import time

            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail

    def get_for_agent(self, db, conversation_id, connection_id, agent_id):
        self._enter("get")
        row = self.rows.get((conversation_id, connection_id))
        return (
            MagicMock(remote_context_id=row[0], pending_task_id=row[1]) if row else None
        )

    def upsert(
        self,
        db,
        agent_id,
        conversation_id,
        connection_id,
        ctx,
        pending=None,
        expected_session_id=None,
    ):
        self.expected = expected_session_id
        self._enter("upsert")
        self.rows[(conversation_id, connection_id)] = (ctx, pending)
        return True

    def delete_for_agent(self, db, agent_id, conversation_id, connection_id):
        self._enter("delete")
        return 1 if self.rows.pop((conversation_id, connection_id), None) else 0


@pytest.fixture
def env(monkeypatch):
    repo = FakeRepo()
    db = MagicMock()
    monkeypatch.setattr(continuity, "A2AConnectionContextRepository", repo)
    monkeypatch.setattr(continuity, "set_local_timeouts", MagicMock())
    log = MagicMock()
    monkeypatch.setattr(continuity, "logger", log)
    return repo, db, ContinuityStore(session_factory=lambda: db), log


def test_same_key_same_lock_other_key_other_lock():
    async def run():
        a = continuity_lock(1, 2)
        assert continuity_lock(1, 2) is a
        assert continuity_lock(1, 3) is not a
        assert continuity_lock(2, 2) is not a

    asyncio.run(run())


def test_lock_registry_is_bounded_entries_vanish_when_unused():
    async def run():
        for i in range(500):
            async with continuity_lock(10_000 + i, 1):
                pass
        gc.collect()
        assert not [k for k in continuity._LOCKS if k[0] >= 10_000]

    asyncio.run(run())


def test_lock_serializes_two_coroutines():
    async def run():
        order: list[str] = []

        async def worker(name: str):
            async with continuity_lock(7, 7):
                order.append(f"{name}-in")
                await asyncio.sleep(0.05)
                order.append(f"{name}-out")

        await asyncio.gather(worker("a"), worker("b"))
        assert order in (
            ["a-in", "a-out", "b-in", "b-out"],
            ["b-in", "b-out", "a-in", "a-out"],
        )

    asyncio.run(run())


def test_lock_creation_is_thread_safe():
    results: list[asyncio.Lock] = []
    keep = continuity_lock(55, 66)
    threads = [
        threading.Thread(target=lambda: results.append(continuity_lock(55, 66)))
        for _ in range(16)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(lock is keep for lock in results)


def test_roundtrip_commits_and_closes_and_runs_off_loop(env):
    repo, db, store, _ = env

    async def run():
        assert await store.save(1, 2, 3, "ctx", "task") is True
        assert await store.get(1, 2, 3) == ContinuityState("ctx", "task")
        assert await store.clear(1, 2, 3) is True
        assert await store.get(1, 2, 3) is None
        return threading.get_ident()

    loop_thread = asyncio.run(run())
    assert loop_thread not in repo.threads
    assert db.commit.call_count == 2 and db.close.call_count == 4


@pytest.mark.parametrize("bad", ["a\x00b", "x" * 256, "", "line\nbreak", "tab\t"])
def test_unstorable_ids_are_rejected_and_clear_the_key(env, bad):
    repo, _, store, log = env
    repo.rows[(2, 3)] = ("old", None)

    async def run():
        assert await store.save(1, 2, 3, bad) is False
        assert await store.save(1, 2, 3, "ok", bad) is False

    asyncio.run(run())
    assert "upsert" not in repo.calls and (2, 3) not in repo.rows
    assert "invalid_id" in str(log.warning.call_args_list)


def test_non_sqlalchemy_failure_is_best_effort_logs_class_only_and_clears(env):
    repo, _, store, log = env
    repo.rows[(2, 3)] = ("old", None)
    repo.fail = RuntimeError("boom http://secret.example/?k=1")

    async def run():
        assert await store.get(1, 2, 3) is None
        assert await store.save(1, 2, 3, "new") is False
        assert await store.clear(1, 2, 3) is False

    asyncio.run(run())
    text = str(log.warning.call_args_list)
    assert "read_failed" in text and "write_failed" in text and "clear_failed" in text
    assert (
        "RuntimeError" in text and "secret.example" not in text and "boom" not in text
    )
    assert "delete" in repo.calls  # a failed save attempted to clear the stale key


def test_save_failure_rolls_back(env):
    repo, db, store, _ = env
    repo.fail = RuntimeError("x")
    asyncio.run(store.save(1, 2, 3, "c"))
    db.rollback.assert_called()
    db.commit.assert_not_called()


def test_cancelled_save_waits_for_the_write_to_finish(env):
    repo, _, store, _ = env
    repo.delay = 0.3

    async def run():
        task = asyncio.ensure_future(store.save(1, 2, 3, "slow"))
        await asyncio.sleep(0.05)  # the thread is inside the write
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return dict(repo.rows)

    rows = asyncio.run(run())
    assert rows == {
        (2, 3): ("slow", None)
    }  # the write was complete when the cancellation propagated


def test_lock_timeout_failure_does_not_clear_the_key(env):
    from sqlalchemy.exc import OperationalError

    repo, _, store, _ = env
    repo.rows[(2, 3)] = ("theirs", None)

    class Orig(Exception):
        pgcode = "55P03"

    repo.fail = OperationalError("s", {}, Orig())
    assert asyncio.run(store.save(1, 2, 3, "mine")) is False
    assert "delete" not in repo.calls and repo.rows[(2, 3)] == ("theirs", None)


def test_expected_session_id_is_passed_to_the_repository(env):
    repo, _, store, _ = env
    asyncio.run(store.save(1, 2, 3, "c", None, expected_session_id="sess-1"))
    assert repo.expected == "sess-1"


def test_cancel_wait_is_capped(env, monkeypatch):
    repo, _, store, _ = env
    repo.delay = 0.6
    monkeypatch.setattr(continuity, "_CANCEL_WAIT_S", 0.1)

    async def run():
        task = asyncio.ensure_future(store.save(1, 2, 3, "slow"))
        await asyncio.sleep(0.05)
        task.cancel()
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(asyncio.CancelledError):
            await task
        return loop.time() - started

    assert asyncio.run(run()) < 0.45
