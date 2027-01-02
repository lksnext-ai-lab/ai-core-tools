"""The indexing job of a turn: one file per pool task, and no share lost when a job cannot be started."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from services import agent_file_save_service as service
from services import bulkheads


@pytest.fixture
def share(monkeypatch):
    made = bulkheads.Bulkhead("busy", 10, per_app=2)
    monkeypatch.setattr(bulkheads, "INDEXING", made)
    return made


def test_a_third_apps_file_gets_its_turn(share, monkeypatch):
    order, release = [], threading.Event()

    def index(resource_id):
        assert release.wait(10)
        order.append(resource_id)
        return True

    monkeypatch.setattr(service, "_index_unfinished", index)
    with ThreadPoolExecutor(2) as pool:
        monkeypatch.setattr(service, "_INDEXING_POOL", pool)
        turns = [service.TurnIndexing(app_id) for app_id in (1, 2, 3)]
        jobs = [turns[0].add(n)[0] for n in (10, 11, 12)] + [turns[1].add(n)[0] for n in (20, 21, 22)]
        jobs.append(turns[2].add(30)[0])
        assert [share._held[app_id] for app_id in (1, 2, 3)] == [1, 1, 1]
        release.set()
        assert [job.result(10) for job in jobs] == [True] * 7

    assert order.index(30) < 4, f"behind whole queues: {order}"
    assert sorted(order) == [10, 11, 12, 20, 21, 22, 30] and share.in_use == 0


class _Closed:
    def submit(self, *args):
        raise RuntimeError("cannot schedule new futures after shutdown")


def test_a_job_that_cannot_start_takes_no_share(share, monkeypatch):
    turn = service.TurnIndexing(1)
    with monkeypatch.context() as closed:
        closed.setattr(service, "_INDEXING_POOL", _Closed())
        assert turn.add(10) is None

    assert share.in_use == 0 and not turn._running and not turn._queue

    monkeypatch.setattr(service, "_index_unfinished", lambda resource_id: True)
    job, _ = turn.add(11)
    assert job.result(10) is True


def test_a_job_that_cannot_go_on_gives_its_share_back_and_leaves_the_rest(share, monkeypatch):
    indexed, release = [], threading.Event()

    def index(resource_id):
        assert release.wait(10)
        monkeypatch.setattr(service, "_INDEXING_POOL", _Closed())  # shutting down by now
        indexed.append(resource_id)
        return True

    monkeypatch.setattr(service, "_index_unfinished", index)
    with ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(service, "_INDEXING_POOL", pool)
        turn = service.TurnIndexing(1)
        first, second, third = (turn.add(n)[0] for n in (10, 11, 12))
        release.set()
        assert (first.result(10), second.result(10), third.result(10)) == (True, False, False)

    assert indexed == [10] and share.in_use == 0 and not turn._running and not turn._queue
