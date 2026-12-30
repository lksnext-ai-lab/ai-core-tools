"""The slots of repository uploads and deletes: per-app share, bounded queue, release before the response."""

import asyncio
from unittest.mock import MagicMock

import pytest
from db.database import get_db
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from routers.controls import upload_bulkhead
from routers.controls.upload_bulkhead import Bulkhead


@pytest.fixture(autouse=True)
def short_wait(monkeypatch):
    monkeypatch.setattr(upload_bulkhead, "WAIT_SECONDS", 0.3)


async def refused(bulkhead, app_id):
    with pytest.raises(HTTPException) as exc:
        async with bulkhead.slot(app_id, MagicMock()):
            pass
    assert exc.value.status_code == 503
    assert exc.value.headers["Retry-After"]


async def test_an_app_at_its_share_does_not_block_the_others():
    bulkhead = Bulkhead("test", 3, per_app=2)
    async with bulkhead.slot(1, MagicMock()), bulkhead.slot(1, MagicMock()):
        await refused(bulkhead, 1)
        async with bulkhead.slot(2, MagicMock()):
            assert bulkhead.in_use == 3
            await refused(bulkhead, 3)  # no slot left for anybody
    assert (bulkhead.in_use, bulkhead.waiting) == (0, 0)


@pytest.mark.parametrize("name", ["UPLOADS", "DELETIONS"])
async def test_one_app_cannot_take_every_slot(name):
    bulkhead = getattr(upload_bulkhead, name)
    async with bulkhead.slot(1, MagicMock()), bulkhead.slot(1, MagicMock()):
        await refused(bulkhead, 1)
        async with bulkhead.slot(2, MagicMock()):
            assert bulkhead.in_use == 3
    assert (bulkhead.in_use, bulkhead.waiting) == (0, 0)


async def test_the_queue_is_bounded():
    bulkhead = Bulkhead("test", 1, max_waiting=1)

    async def use():
        async with bulkhead.slot(1, MagicMock()):
            pass

    async with bulkhead.slot(1, MagicMock()):
        queued = asyncio.create_task(use())
        await asyncio.sleep(0.05)
        assert bulkhead.waiting == 1
        start = asyncio.get_running_loop().time()
        await refused(bulkhead, 2)
        assert asyncio.get_running_loop().time() - start < 0.2  # refused without waiting
    await queued
    assert (bulkhead.in_use, bulkhead.waiting) == (0, 0)


async def test_a_cancelled_waiter_leaves_the_queue():
    bulkhead = Bulkhead("test", 1, max_waiting=1)

    async def use():
        async with bulkhead.slot(1, MagicMock()):
            pass

    async with bulkhead.slot(1, MagicMock()):
        waiter = asyncio.create_task(use())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    assert (bulkhead.in_use, bulkhead.waiting) == (0, 0)


@pytest.mark.parametrize("fails", [False, True], ids=["success", "error"])
def test_the_slot_is_free_again_before_the_response_is_sent(monkeypatch, fails):
    bulkhead = Bulkhead("test", 1)
    monkeypatch.setattr(upload_bulkhead, "UPLOADS", bulkhead)
    app = FastAPI()
    app.dependency_overrides[get_db] = lambda: MagicMock()
    held = {}

    @app.post("/{app_id}", dependencies=[upload_bulkhead.UPLOAD_SLOT])
    def upload(app_id: int):
        held["in the handler"] = bulkhead.in_use
        if fails:
            raise HTTPException(status_code=400)

    async def watching(scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start":
                held["when the response starts"] = bulkhead.in_use
            await send(message)

        await app(scope, receive, observe)

    response = TestClient(watching).post("/1")

    assert response.status_code == (400 if fails else 200)
    assert held == {"in the handler": 1, "when the response starts": 0}
