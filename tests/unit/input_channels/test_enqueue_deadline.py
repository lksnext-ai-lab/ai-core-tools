"""The enqueue never stretches the platform-facing request (step_019)."""

import threading
import time
from datetime import UTC, datetime

import pytest
from services.input_channels import ingest_effects, workflow_port


@pytest.fixture(autouse=True)
def restore_enqueuer():
    yield
    workflow_port.set_event_enqueuer(None)


def _enqueue(deadline_s=None):
    return ingest_effects.enqueue(
        None,
        event_id=1,
        channel_id=2,
        event_key_hash="a" * 64,
        partition_key="b" * 64,
        notice=False,
        touch_last_event=False,
        now=datetime.now(UTC),
        deadline_s=deadline_s,
    )


async def test_a_hanging_enqueuer_is_abandoned_after_the_time_the_request_has_left():
    release = threading.Event()

    def hangs(**_kwargs):
        release.wait(15)
        return "never used"

    workflow_port.set_event_enqueuer(hangs)
    started = time.monotonic()
    try:
        assert await _enqueue(deadline_s=1.0) is False
        assert time.monotonic() - started < 2.0
    finally:
        release.set()


async def test_the_wait_is_capped_even_without_a_request_deadline(monkeypatch):
    monkeypatch.setattr(ingest_effects, "ENQUEUE_TIMEOUT_S", 0.3)
    release = threading.Event()
    workflow_port.set_event_enqueuer(lambda **_kwargs: release.wait(15))
    started = time.monotonic()
    try:
        assert await _enqueue() is False
        assert time.monotonic() - started < 2.0
    finally:
        release.set()


async def test_a_quick_enqueuer_is_not_affected(monkeypatch):
    monkeypatch.setattr(ingest_effects, "_after_enqueue", lambda *args: None)
    workflow_port.set_event_enqueuer(lambda **_kwargs: "id")
    assert await _enqueue(deadline_s=5.0) is True
