"""Step exception conversion, bounded enqueue, final guard dispose and orphan detection (step_019 fix round 1)."""

import asyncio
import pickle
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from services.input_channels import (
    conversation_guard,
    ingest_effects,
    orphan_cleanup,
    reply_sender,
    workflow_port,
)
from services.input_channels.runtime_errors import (
    GuardUnavailableError,
    RuntimeBusyError,
    TurnStepError,
    TurnStorageError,
    step_safe,
)

SECRET = "SECRET-text-4711 https://smba.example/service"


@pytest.mark.parametrize("name", ["begin", "agent", "send", "finish"])
async def test_an_unexpected_step_error_leaves_as_a_fixed_error_without_the_message(
    name,
):
    @step_safe
    async def step(event_id):
        raise ValueError(SECRET)

    with pytest.raises(TurnStepError) as caught:
        await step(1)
    error = caught.value
    assert (
        error.__cause__ is None
        and error.__context__ is None
        or SECRET not in repr(error.__context__)
    )
    blob = repr(error) + str(error) + repr(pickle.loads(pickle.dumps(error)).args)
    assert "SECRET" not in blob and pickle.loads(pickle.dumps(error)).code == error.code


@pytest.mark.parametrize(
    "error",
    [
        RuntimeBusyError(),
        TurnStorageError(True),
        GuardUnavailableError(),
        reply_sender.RetryableReplyError("X", 1.0),
    ],
)
async def test_fixed_message_and_retryable_errors_pass_unchanged(error):
    @step_safe
    async def step():
        raise error

    with pytest.raises(type(error)) as caught:
        await step()
    assert caught.value is error


async def test_the_step_wrapper_keeps_the_function_identity():
    @step_safe
    async def ic_something(event_id: int):
        return 5

    assert ic_something.__name__ == "ic_something" and await ic_something(1) == 5


# ------------------------------------------------------------------ bounded enqueue


def _enqueue():
    return ingest_effects.enqueue(
        None,
        event_id=1,
        channel_id=2,
        event_key_hash="a" * 64,
        partition_key="b" * 64,
        notice=False,
        touch_last_event=False,
        now=datetime.now(UTC),
        deadline_s=1.0,
    )


async def test_a_saturated_enqueue_answers_unavailable_without_starting_a_thread(
    monkeypatch,
):
    monkeypatch.setattr(ingest_effects, "_enqueue_slots", threading.BoundedSemaphore(2))
    monkeypatch.setattr(ingest_effects, "_enqueue_executor", None)
    release = threading.Event()
    workflow_port.set_event_enqueuer(lambda **_k: release.wait(20))
    try:
        assert (
            await _enqueue() is False
        )  # timeout: the first call keeps its slot while stalled
        assert await _enqueue() is False  # second slot
        before = threading.active_count()
        started = time.monotonic()
        assert await _enqueue() is False  # saturated: immediate, no new thread
        assert time.monotonic() - started < 0.5
        assert threading.active_count() == before
    finally:
        release.set()
        workflow_port.set_event_enqueuer(None)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not ingest_effects._enqueue_slots.acquire(
        blocking=False
    ):
        await asyncio.sleep(0.05)
    ingest_effects._enqueue_slots.release()  # the stalled calls gave their slots back


async def test_cancelling_a_job_still_queued_in_the_executor_restores_its_slot(monkeypatch):
    monkeypatch.setattr(ingest_effects, "_enqueue_slots", threading.BoundedSemaphore(2))
    monkeypatch.setattr(ingest_effects, "ENQUEUE_MAX_THREADS", 1)
    monkeypatch.setattr(ingest_effects, "_enqueue_executor", ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    workflow_port.set_event_enqueuer(lambda **_k: release.wait(20))
    try:
        assert await _enqueue() is False  # the only worker thread is now stalled; its slot is held
        assert await _enqueue() is False  # queued behind it, then cancelled by the timeout: slot given back
        free = 0
        while ingest_effects._enqueue_slots.acquire(blocking=False):
            free += 1
        assert free == 1  # only the stalled call's slot is still held
        for _ in range(free):
            ingest_effects._enqueue_slots.release()
    finally:
        release.set()
        workflow_port.set_event_enqueuer(None)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        taken = [ingest_effects._enqueue_slots.acquire(blocking=False) for _ in range(2)]
        for ok in taken:
            if ok:
                ingest_effects._enqueue_slots.release()
        if all(taken):
            break
        await asyncio.sleep(0.05)
    assert all(taken)  # both slots are back, none leaked
    ingest_effects.shutdown_enqueue_executor()


async def test_a_sqlalchemy_error_of_the_guard_becomes_the_typed_unavailable_error(monkeypatch):
    from sqlalchemy.exc import OperationalError

    def boom(_key):
        raise OperationalError("SELECT secret", {}, Exception("SECRET-detail"))

    monkeypatch.setattr(conversation_guard, "_acquire", boom)
    with pytest.raises(GuardUnavailableError) as caught:
        async with conversation_guard.conversation_guard("a" * 64, wait_s=1):
            pass
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "SECRET" not in repr(caught.value)


# ------------------------------------------------------------------ guard engine after the final dispose


def test_a_final_dispose_stops_a_late_turn_from_rebuilding_the_pool():
    try:
        conversation_guard.dispose_guard_engine(final=True)
        with pytest.raises(GuardUnavailableError):
            conversation_guard.get_guard_engine()
        conversation_guard.reopen_guard_engine()
    finally:
        conversation_guard.reopen_guard_engine()
        conversation_guard.dispose_guard_engine()


# ------------------------------------------------------------------ orphan detection


@pytest.fixture
def orphan(monkeypatch):
    calls = SimpleNamespace(files=[], threads=[], gone=True)

    async def delete_thread_history(agent_id, session_id):
        calls.threads.append((agent_id, session_id))

    monkeypatch.setattr(orphan_cleanup, "_conversation_gone", lambda cid: calls.gone)
    monkeypatch.setattr(
        orphan_cleanup,
        "_delete_artifacts",
        lambda plan: calls.files.append(plan.conversation_id),
    )
    monkeypatch.setattr(
        orphan_cleanup.ConversationService,
        "delete_thread_history",
        staticmethod(delete_thread_history),
    )
    return calls


def _plan():
    return SimpleNamespace(
        conversation_id=5, session_id="s-1", runtime=SimpleNamespace(agent_id=9)
    )


async def test_a_turn_is_an_orphan_only_when_its_conversation_is_gone(orphan):
    assert await orphan_cleanup.discard_if_orphaned(_plan()) is True
    assert orphan.files == [5] and orphan.threads == [(9, "s-1")]


async def test_a_live_conversation_is_never_cleaned_even_if_the_event_is_gone(orphan):
    orphan.gone = False
    assert await orphan_cleanup.discard_if_orphaned(_plan()) is False
    assert orphan.files == [] and orphan.threads == []
