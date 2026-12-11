"""Agent half of a turn with the provider and the agent simulated (step_018)."""

from types import SimpleNamespace

import pytest
from services.input_channels import agent_turn, turn_processor
from services.input_channels import system_messages as sm
from services.input_channels.runtime_errors import RuntimeBusyError, TurnStorageError
from services.input_channels.step_results import (
    AgentTurnResult,
)
from services.input_channels.system_messages import SystemMessageKey as K

# ------------------------------------------------------------------ run_agent_for_event orchestration


@pytest.fixture
def steps(monkeypatch):
    calls = {"execute": 0, "store": [], "typing": []}
    state = {"prepare": AgentTurnResult(0)}

    def prepare(event_id):
        return state["prepare"]

    async def execute(plan):
        calls["execute"] += 1
        return agent_turn.TurnOutcome(["part"], None)

    def store(event_id, parts, code):
        calls["store"].append((event_id, parts, code))
        return AgentTurnResult(len(parts), code)

    monkeypatch.setattr(agent_turn, "prepare_turn", prepare)
    monkeypatch.setattr(agent_turn, "execute_turn", execute)
    monkeypatch.setattr(agent_turn, "store_reply", store)
    return SimpleNamespace(calls=calls, state=state)


@pytest.mark.asyncio
async def test_a_stored_reply_is_returned_without_running_the_agent(steps):
    stored = AgentTurnResult(
        2, "AGENT_ERROR"
    )  # prepare_turn found pending_reply with 2 parts and its error code
    steps.state["prepare"] = stored
    assert await turn_processor.run_agent_for_event(7) == stored
    assert await turn_processor.run_agent_for_event(7) == stored
    assert steps.calls["execute"] == 0 and steps.calls["store"] == []


@pytest.mark.asyncio
async def test_gone_event_returns_zero_without_any_work(steps):
    steps.state["prepare"] = AgentTurnResult(0)
    assert await turn_processor.run_agent_for_event(7) == AgentTurnResult(0)
    assert steps.calls["execute"] == 0


@pytest.mark.asyncio
async def test_a_plan_runs_the_agent_once_and_stores_the_reply(steps, monkeypatch):
    plan = SimpleNamespace(runtime=SimpleNamespace(), reply_ref={})
    steps.state["prepare"] = plan
    started = []
    monkeypatch.setattr(
        turn_processor, "start_typing", lambda runtime, ref: started.append(1)
    )
    stopped = []

    async def stop(task):
        stopped.append(task)

    monkeypatch.setattr(turn_processor, "stop_typing", stop)
    assert await turn_processor.run_agent_for_event(7) == AgentTurnResult(1, None)
    assert steps.calls["execute"] == 1 and steps.calls["store"] == [(7, ["part"], None)]
    assert started == [1] and stopped == [None]  # the indicator is always stopped


@pytest.mark.asyncio
async def test_typing_is_stopped_when_the_agent_raises(steps, monkeypatch):
    steps.state["prepare"] = SimpleNamespace(runtime=SimpleNamespace(), reply_ref={})
    stopped = []

    async def boom(plan):
        raise RuntimeError("x")

    async def stop(task):
        stopped.append(task)

    monkeypatch.setattr(agent_turn, "execute_turn", boom)
    monkeypatch.setattr(turn_processor, "start_typing", lambda runtime, ref: "task")
    monkeypatch.setattr(turn_processor, "stop_typing", stop)
    with pytest.raises(RuntimeError):
        await turn_processor.run_agent_for_event(7)
    assert stopped == ["task"]


@pytest.mark.asyncio
async def test_finish_event_rejects_a_non_terminal_status():
    with pytest.raises(ValueError, match="terminal"):
        await turn_processor.finish_event(1, "running", None)


# ------------------------------------------------------------------ execute_turn / typing (provider and agent simulated)


def _plan():
    runtime = SimpleNamespace(
        channel_id=3,
        agent_id=9,
        provider_key="p",
        reply_language="es",
        caps=SimpleNamespace(max_reply_chars=1000),
    )
    return agent_turn.TurnPlan(
        event_id=1,
        runtime=runtime,
        user_context={"billing_user_id": 1},
        conversation_id=5,
        message="the question",
        reply_ref={},
        correlation_id="corr-9",
        event_hash="abc",
        attachments_ignored=False,
    )


@pytest.mark.asyncio
async def test_execute_turn_maps_a_failure_to_a_localised_system_message(monkeypatch):
    class Boom:
        async def execute_agent_chat_with_file_refs(self, **kwargs):
            raise RuntimeError("SECRET provider text")

    monkeypatch.setattr(agent_turn, "AgentExecutionService", Boom)
    outcome = await agent_turn.execute_turn(_plan())
    assert outcome.error_code == "AGENT_ERROR"
    assert outcome.parts == [sm.render(K.AGENT_ERROR, "es", correlation_id="corr-9")]
    assert "SECRET" not in repr(outcome) + outcome.parts[0]


@pytest.mark.asyncio
async def test_execute_turn_never_swallows_cancellation(monkeypatch):
    import asyncio

    class Cancelled:
        async def execute_agent_chat_with_file_refs(self, **kwargs):
            raise asyncio.CancelledError

    monkeypatch.setattr(agent_turn, "AgentExecutionService", Cancelled)
    with pytest.raises(asyncio.CancelledError):
        await agent_turn.execute_turn(_plan())


@pytest.mark.asyncio
async def test_execute_turn_outer_timeout_is_a_generic_error(monkeypatch):
    import asyncio

    class Hung:
        async def execute_agent_chat_with_file_refs(self, **kwargs):
            await asyncio.sleep(5)

    monkeypatch.setattr(agent_turn, "AgentExecutionService", Hung)
    monkeypatch.setattr(agent_turn, "AGENT_RUN_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(agent_turn, "OUTER_TIMEOUT_MARGIN_SECONDS", 0.05)
    outcome = await agent_turn.execute_turn(_plan())
    assert outcome.error_code == "AGENT_ERROR"


# ------------------------------------------------------------------ store_reply retry


def _flaky(monkeypatch, errors):
    calls = []

    def once(event_id, parts, code):
        calls.append(1)
        if errors:
            raise errors.pop(0)
        return AgentTurnResult(len(parts), code)

    slept = []
    monkeypatch.setattr(agent_turn, "_store_once", once)
    monkeypatch.setattr(agent_turn, "_sleep", slept.append)
    return calls, slept


def test_store_reply_retries_transient_errors_with_backoff(monkeypatch):
    from services.input_channels.runtime_errors import (
        RuntimeBusyError,
        TurnStorageError,
    )

    calls, slept = _flaky(monkeypatch, [RuntimeBusyError(), TurnStorageError(True)])
    assert agent_turn.store_reply(1, ["a"], "X") == AgentTurnResult(1, "X")
    assert len(calls) == 3 and slept == [0.5, 1.0]


def test_store_reply_gives_up_after_three_retries(monkeypatch):
    calls, slept = _flaky(monkeypatch, [TurnStorageError(True) for _ in range(5)])
    with pytest.raises(TurnStorageError):
        agent_turn.store_reply(1, ["a"], None)
    assert len(calls) == 4 and slept == [0.5, 1.0, 2.0]


def test_store_reply_does_not_retry_a_permanent_error(monkeypatch):
    calls, slept = _flaky(monkeypatch, [TurnStorageError(False)])
    with pytest.raises(TurnStorageError):
        agent_turn.store_reply(1, ["a"], None)
    assert len(calls) == 1 and slept == []


def test_the_outer_timeout_covers_the_hitl_reject_budget(monkeypatch):
    monkeypatch.setattr(agent_turn, "AGENT_RUN_TIMEOUT_SECONDS", 100)
    monkeypatch.setattr(agent_turn, "OUTER_TIMEOUT_MARGIN_SECONDS", 7)
    assert (
        agent_turn.agent_turn_timeout() == 207
    )  # two run budgets (run + in-place reject) plus the margin


@pytest.mark.asyncio
async def test_execute_turn_really_times_out_at_the_budget(monkeypatch):
    import asyncio

    class Hung:
        async def execute_agent_chat_with_file_refs(self, **kwargs):
            await asyncio.sleep(30)

    monkeypatch.setattr(agent_turn, "AgentExecutionService", Hung)
    monkeypatch.setattr(agent_turn, "agent_turn_timeout", lambda: 0.05)
    started = asyncio.get_running_loop().time()
    outcome = await agent_turn.execute_turn(_plan())
    assert asyncio.get_running_loop().time() - started < 5
    assert outcome.error_code == "AGENT_ERROR"


def test_the_holder_budget_covers_the_sum_of_its_parts():
    from services.input_channels import turn_budget
    from utils.input_channels_config import get_input_channels_config

    cfg = get_input_channels_config()
    total = turn_budget.turn_holder_budget(cfg)
    parts = (
        turn_budget.PREPARE_BUDGET_SECONDS,
        agent_turn.agent_turn_timeout(),
        turn_budget.store_budget(),
        turn_budget.TYPING_STOP_SECONDS,
        turn_budget.sends_budget(cfg),
    )
    assert total >= sum(parts) and all(p > 0 for p in parts)
    assert turn_budget.sends_budget(
        cfg
    ) >= cfg.max_reply_messages * cfg.reply_max_attempts * (
        turn_budget.PROVIDER_SEND_BUDGET_SECONDS
    )
    assert turn_budget.store_budget() >= sum(agent_turn.STORE_RETRY_BACKOFF_SECONDS)


@pytest.mark.asyncio
async def test_execute_turn_falls_back_when_the_conversion_fails(monkeypatch):
    class Fine:
        async def execute_agent_chat_with_file_refs(self, **kwargs):
            return {"response": "ok"}

    def boom(*args, **kwargs):
        raise ValueError("secret")

    monkeypatch.setattr(agent_turn, "AgentExecutionService", Fine)
    monkeypatch.setattr(agent_turn.reply_builder, "build_reply_parts", boom)
    outcome = await agent_turn.execute_turn(_plan())
    assert outcome.error_code == "AGENT_ERROR"
    assert outcome.parts == [sm.render(K.AGENT_ERROR, "es", correlation_id="corr-9")]


def test_the_store_lock_wait_matches_the_repository_lock_timeout():
    from repositories.input_channel_repository import LOCK_TIMEOUT
    from services.input_channels import turn_budget

    assert turn_budget.STORE_LOCK_WAIT_SECONDS == float(LOCK_TIMEOUT.rstrip("s"))
    assert LOCK_TIMEOUT.endswith("s")


# ------------------------------------------------------------------ preparation retries (step_019)


@pytest.fixture
def prepare_attempts(monkeypatch):
    """``prepare_turn`` raising the queued exceptions, then returning ``AgentTurnResult(0)``; sleeps are recorded."""
    state = {"raises": [], "calls": 0, "slept": []}

    def prepare(event_id):
        state["calls"] += 1
        if state["raises"]:
            raise state["raises"].pop(0)
        return AgentTurnResult(0)

    async def sleep(delay):
        state["slept"].append(delay)

    monkeypatch.setattr(agent_turn, "prepare_turn", prepare)
    monkeypatch.setattr(turn_processor.asyncio, "sleep", sleep)
    return state


@pytest.mark.asyncio
async def test_a_lock_timeout_in_the_preparation_is_retried_before_the_agent_starts(prepare_attempts):
    prepare_attempts["raises"] = [RuntimeBusyError(), TurnStorageError(transient=True)]
    assert await turn_processor.run_agent_for_event(7) == AgentTurnResult(0)
    assert prepare_attempts["calls"] == 3
    assert prepare_attempts["slept"] == list(agent_turn.STORE_RETRY_BACKOFF_SECONDS[:2])


@pytest.mark.asyncio
async def test_a_permanent_storage_error_in_the_preparation_is_not_retried(prepare_attempts):
    prepare_attempts["raises"] = [TurnStorageError(transient=False)]
    with pytest.raises(TurnStorageError):
        await turn_processor.run_agent_for_event(7)
    assert prepare_attempts["calls"] == 1 and prepare_attempts["slept"] == []


@pytest.mark.asyncio
async def test_the_preparation_gives_up_after_its_retries(prepare_attempts):
    prepare_attempts["raises"] = [RuntimeBusyError() for _ in range(10)]
    with pytest.raises(RuntimeBusyError):
        await turn_processor.run_agent_for_event(7)
    assert prepare_attempts["calls"] == len(agent_turn.STORE_RETRY_BACKOFF_SECONDS) + 1


@pytest.mark.asyncio
async def test_a_failing_reply_write_after_the_agent_ran_never_runs_the_agent_again(steps, monkeypatch):
    steps.state["prepare"] = SimpleNamespace(runtime=SimpleNamespace(), reply_ref={})
    monkeypatch.setattr(turn_processor, "start_typing", lambda runtime, ref: None)

    async def stop(task):
        return None

    monkeypatch.setattr(turn_processor, "stop_typing", stop)

    def store(event_id, parts, code):
        raise RuntimeBusyError

    monkeypatch.setattr(agent_turn, "store_reply", store)
    with pytest.raises(RuntimeBusyError):
        await turn_processor.run_agent_for_event(7)
    assert steps.calls["execute"] == 1  # the error propagates (the agent step is not retried by DBOS either)
