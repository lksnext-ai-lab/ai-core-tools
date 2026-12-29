"""Typing indicator task: renewals, stop conditions, cancellation (step_018)."""

from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_typing_is_renewed_at_most_forty_times_and_stops_on_cancel(monkeypatch):
    import asyncio

    from services.input_channels import typing_indicator as ti

    sent = []

    class Provider:
        def restore_reply_reference(self, scope, data):
            return "ref"

        async def send_typing(self, settings, scope, ref):
            sent.append(ref)

    real_sleep = asyncio.sleep

    async def no_wait(delay):
        await real_sleep(0)

    runtime = SimpleNamespace(
        channel_id=3,
        provider=Provider(),
        scope=None,
        settings=None,
        caps=SimpleNamespace(typing_indicator=True, typing_refresh_seconds=8.0),
    )
    monkeypatch.setattr(ti.asyncio, "sleep", no_wait)
    monkeypatch.setattr(ti, "channel_is_active", lambda channel_id: True)
    task = ti.start_typing(runtime, {})
    await asyncio.wait_for(task, 5)
    assert len(sent) == ti.MAX_TYPING_RENEWALS + 1
    sent.clear()
    monkeypatch.undo()
    task = ti.start_typing(runtime, {})  # real sleep of 8 s: cancelled long before
    await real_sleep(0.05)
    await ti.stop_typing(task)
    assert task.cancelled() or task.done()
    assert len(sent) == 1


def test_no_typing_task_without_the_capability():
    from services.input_channels import typing_indicator as ti

    runtime = SimpleNamespace(caps=SimpleNamespace(typing_indicator=False))
    assert ti.start_typing(runtime, {}) is None


@pytest.mark.asyncio
async def test_a_typing_failure_never_raises(monkeypatch):
    import asyncio

    from services.input_channels import typing_indicator as ti

    class Provider:
        def restore_reply_reference(self, scope, data):
            raise ValueError("secret serviceUrl")

    runtime = SimpleNamespace(
        channel_id=3,
        provider=Provider(),
        scope=None,
        settings=None,
        caps=SimpleNamespace(typing_indicator=True, typing_refresh_seconds=1.0),
    )
    task = ti.start_typing(runtime, {})
    await asyncio.wait_for(task, 5)
    assert task.exception() is None


@pytest.mark.asyncio
async def test_typing_stops_on_a_rejected_reply_and_when_the_channel_goes(monkeypatch):
    import asyncio

    from connectors.core.inbound_types import InboundErrorCode, ReplyResult, ReplyStatus
    from services.input_channels import typing_indicator as ti

    sent = []

    class Provider:
        answer = ReplyResult(ReplyStatus.FAILED, InboundErrorCode.CREDENTIALS_REJECTED)

        def restore_reply_reference(self, scope, data):
            return "ref"

        async def send_typing(self, settings, scope, ref):
            sent.append(1)
            return self.answer

    real_sleep = asyncio.sleep

    async def no_wait(delay):
        await real_sleep(0)

    runtime = SimpleNamespace(
        channel_id=3,
        provider=Provider(),
        scope=None,
        settings=None,
        caps=SimpleNamespace(typing_indicator=True, typing_refresh_seconds=8.0),
    )
    monkeypatch.setattr(ti.asyncio, "sleep", no_wait)
    monkeypatch.setattr(ti, "channel_is_active", lambda channel_id: True)
    await asyncio.wait_for(ti.start_typing(runtime, {}), 5)
    assert len(sent) == 1  # a 401/403/404 stops the indicator
    sent.clear()
    Provider.answer = ReplyResult(ReplyStatus.ACCEPTED)
    monkeypatch.setattr(ti, "channel_is_active", lambda channel_id: False)
    await asyncio.wait_for(ti.start_typing(runtime, {}), 5)
    assert (
        len(sent) == ti.ACTIVE_CHECK_EVERY
    )  # checked every N renewals; stops when the channel is gone
    sent.clear()
    monkeypatch.setattr(ti, "channel_is_active", lambda channel_id: True)
    monkeypatch.setattr(ti, "kill_switch_active", lambda: False)
    await asyncio.wait_for(ti.start_typing(runtime, {}), 5)
    assert sent == []  # kill switch off: nothing is sent


@pytest.mark.asyncio
async def test_stop_typing_propagates_a_timeout_around_it():
    import asyncio

    from services.input_channels import typing_indicator as ti

    async def slow_cancel():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.5)  # a cancel handler that takes its time
            raise

    task = asyncio.create_task(slow_cancel())
    await asyncio.sleep(0)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await ti.stop_typing(task)
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_typing_does_not_swallow_the_callers_cancellation():
    import asyncio

    from services.input_channels import typing_indicator as ti

    async def slow_cancel():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            raise

    inner = asyncio.create_task(slow_cancel())
    await asyncio.sleep(0)
    caller = asyncio.create_task(ti.stop_typing(inner))
    await asyncio.sleep(0.05)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await asyncio.gather(inner, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_typing_returns_normally_for_an_ordinary_stop():
    import asyncio

    from services.input_channels import typing_indicator as ti

    task = asyncio.create_task(asyncio.sleep(30))
    await asyncio.sleep(0)
    await ti.stop_typing(task)
    assert task.cancelled()
    await ti.stop_typing(None)


@pytest.mark.asyncio
async def test_stop_typing_abandons_a_task_that_does_not_stop_in_time(monkeypatch):
    import asyncio

    from services.input_channels import typing_indicator as ti

    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await release.wait()  # ignores the cancellation until released

    monkeypatch.setattr(ti, "TYPING_STOP_SECONDS", 0.1)
    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    started = asyncio.get_running_loop().time()
    await ti.stop_typing(
        task
    )  # returns after the timeout instead of waiting for the task
    assert asyncio.get_running_loop().time() - started < 5 and not task.done()
    release.set()
    await asyncio.gather(task, return_exceptions=True)


def test_the_budget_counts_the_same_typing_stop_wait():
    from services.input_channels import turn_budget, typing_indicator

    assert turn_budget.TYPING_STOP_SECONDS == typing_indicator.TYPING_STOP_SECONDS
