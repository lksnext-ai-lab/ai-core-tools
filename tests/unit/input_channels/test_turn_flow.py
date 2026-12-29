"""Workflow body of a turn and a notice (step_019) with plain doubles of the steps: no DBOS, no database."""

from contextlib import asynccontextmanager

import pytest
from services.input_channels import error_codes, turn_flow
from services.input_channels.conversation_guard import ConversationBusyTimeout
from services.input_channels.runtime_errors import (
    GuardUnavailableError,
    TurnStorageError,
)
from services.input_channels.step_results import (
    AgentTurnResult,
    BeginAction,
    BeginOutcome,
    PartResult,
    ReplyOutcome,
)

ACCEPTED = PartResult(ReplyOutcome.ACCEPTED)
RUN = BeginOutcome(BeginAction.RUN, conversation_key="k" * 64)


class Recorder:
    """Doubles of the steps; ``log`` holds every call in order (the determinism of the body is what it shows)."""

    def __init__(self):
        self.log = []
        self.begin_result = RUN
        self.turn = AgentTurnResult(2)
        self.sends = [ACCEPTED, ACCEPTED]
        self.running = True
        self.guard_failures = []  # exceptions the next guard entries raise
        self.fail_at = None
        self.unstarted_result = True

    async def begin(self, event_id):
        self.log.append("begin")
        self._maybe_fail("begin")
        return self.begin_result

    async def run_agent(self, event_id):
        self.log.append("agent")
        self._maybe_fail("agent")
        return self.turn

    async def send(self, event_id, index):
        self.log.append(f"send{index}")
        self._maybe_fail("send")
        return self.sends[index]

    async def finish(self, event_id, status, code):
        self.log.append(("finish", status, code))

    async def fail_unstarted(self, event_id, code):
        self.log.append(("fail_unstarted", code))
        return self.unstarted_result

    def _maybe_fail(self, name):
        if self.fail_at == name:
            raise TurnStorageError

    def guard(self, key, *, wait_s):
        @asynccontextmanager
        async def cm():
            if self.guard_failures:
                raise self.guard_failures.pop(0)
            self.log.append("guard-in")
            try:
                yield
            finally:
                self.log.append("guard-out")

        return cm()

    def steps(self):
        return turn_flow.TurnSteps(
            begin=self.begin,
            run_agent=self.run_agent,
            send=self.send,
            finish=self.finish,
            fail_unstarted=self.fail_unstarted,
            guard=self.guard,
            is_running=lambda: self.running,
        )


@pytest.fixture(autouse=True)
def fast_guard_retry(monkeypatch):
    monkeypatch.setattr(turn_flow, "GUARD_RETRY_SECONDS", 0.0)
    turn_flow.reset_draining()
    yield
    turn_flow.reset_draining()  # a test that drained must not stop the next one


async def test_the_steps_run_in_a_fixed_order_and_the_event_is_finished_inside_the_guard():
    rec = Recorder()
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == [
        "begin",
        "guard-in",
        "agent",
        "send0",
        "send1",
        ("finish", "replied", None),
        "guard-out",
    ]


async def test_the_same_inputs_give_the_same_step_sequence_every_time():
    runs = []
    for _ in range(3):
        rec = Recorder()
        await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
        runs.append(rec.log)
    assert runs[0] == runs[1] == runs[2]


async def test_a_stopped_begin_does_nothing_else():
    rec = Recorder()
    rec.begin_result = BeginOutcome(BeginAction.STOP)
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == ["begin"]


async def test_a_turn_without_a_conversation_key_ends_the_workflow_before_the_guard():
    rec = Recorder()
    rec.begin_result = BeginOutcome(BeginAction.RUN)
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == ["begin"]


async def test_parts_stop_at_the_first_one_that_was_not_accepted():
    rec = Recorder()
    rec.turn = AgentTurnResult(3)
    rec.sends = [
        ACCEPTED,
        PartResult(ReplyOutcome.FAILED, "CREDENTIALS_REJECTED"),
        ACCEPTED,
    ]
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert (
        rec.log[-2] == ("finish", "failed", "CREDENTIALS_REJECTED")
        and "send2" not in rec.log
    )


async def test_an_agent_failure_code_ends_failed_after_its_system_message_was_sent():
    rec = Recorder()
    rec.turn = AgentTurnResult(1, "SERVICE_RETIRED")
    rec.sends = [ACCEPTED]
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert ("finish", "failed", "SERVICE_RETIRED") in rec.log


async def test_nothing_to_send_and_no_error_means_cancelled():
    rec = Recorder()
    rec.turn = AgentTurnResult(0)
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert ("finish", "cancelled", None) in rec.log


@pytest.mark.parametrize("where", ["agent", "send"])
async def test_an_exception_inside_the_guard_ends_the_event_failed_with_the_generic_code(
    where,
):
    rec = Recorder()
    rec.fail_at = where
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert ("finish", "failed", error_codes.AGENT_ERROR) in rec.log
    # we hold the conversation: the event is finished, never "released as unstarted"
    assert not any(isinstance(e, tuple) and e[0] == "fail_unstarted" for e in rec.log)


async def test_an_exception_before_the_guard_ends_only_an_event_nobody_started():
    rec = Recorder()
    rec.fail_at = "begin"
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == ["begin", ("fail_unstarted", error_codes.AGENT_ERROR)]


async def test_a_guard_timeout_never_finishes_the_event_directly():
    rec = Recorder()
    rec.guard_failures = [ConversationBusyTimeout()]
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == [
        "begin",
        ("fail_unstarted", error_codes.CONVERSATION_BUSY_TIMEOUT),
    ]


async def test_an_exhausted_guard_pool_is_asked_again_and_then_the_turn_runs():
    rec = Recorder()
    rec.guard_failures = [GuardUnavailableError(), GuardUnavailableError()]
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert ("finish", "replied", None) in rec.log


async def test_a_guard_pool_that_stays_exhausted_gives_up_as_unstarted():
    rec = Recorder()
    rec.guard_failures = [GuardUnavailableError() for _ in range(50)]
    await turn_flow.run_turn(1, rec.steps(), wait_s=0.0, workflow_id="wf")
    assert rec.log == ["begin", ("fail_unstarted", error_codes.AGENT_ERROR)]


async def test_a_notice_is_sent_and_finished_without_agent_or_guard():
    rec = Recorder()
    rec.begin_result = BeginOutcome(BeginAction.NOTICE, "empty_message")
    rec.sends = [ACCEPTED]
    await turn_flow.run_notice(1, rec.steps(), workflow_id="wf")
    assert rec.log == ["begin", "send0", ("finish", "replied", None)]


async def test_a_busy_notice_ends_discarded():
    rec = Recorder()
    rec.begin_result = BeginOutcome(BeginAction.NOTICE, "busy")
    rec.sends = [ACCEPTED]
    await turn_flow.run_notice(1, rec.steps(), workflow_id="wf")
    assert rec.log[-1] == ("finish", "discarded", None)


async def test_a_failing_notice_send_ends_failed():
    rec = Recorder()
    rec.begin_result = BeginOutcome(BeginAction.NOTICE, "busy")
    rec.fail_at = "send"
    await turn_flow.run_notice(1, rec.steps(), workflow_id="wf")
    assert rec.log[-1] == ("finish", "failed", error_codes.AGENT_ERROR)


async def test_a_notice_workflow_stops_when_begin_stops():
    rec = Recorder()
    rec.begin_result = BeginOutcome(BeginAction.STOP)
    await turn_flow.run_notice(1, rec.steps(), workflow_id="wf")
    assert rec.log == ["begin"]


# ------------------------------------------------------------------ shutdown and unknown failures


async def test_an_unknown_exception_before_the_guard_propagates_and_fails_nothing():
    rec = Recorder()
    rec.fail_at = None

    async def boom(event_id):
        rec.log.append("begin")
        raise RuntimeError("cannot schedule new futures after shutdown")

    steps = rec.steps()
    object.__setattr__(steps, "begin", boom)
    with pytest.raises(RuntimeError):
        await turn_flow.run_turn(1, steps, wait_s=5, workflow_id="wf")
    assert rec.log == [
        "begin"
    ]  # no fail_unstarted for an exception we do not understand


async def test_a_typed_failure_is_not_settled_once_processing_has_stopped():
    rec = Recorder()
    rec.fail_at = "begin"
    rec.running = False  # DBOS was destroyed: the event belongs to the recovery
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == ["begin"]


async def test_an_exception_inside_the_guard_after_shutdown_propagates_and_finishes_nothing():
    rec = Recorder()

    async def agent_then_stop(event_id):
        rec.log.append("agent")
        rec.running = False
        raise RuntimeError("No DBOS was created yet")

    object.__setattr__(steps := rec.steps(), "run_agent", agent_then_stop)
    with pytest.raises(RuntimeError):
        await turn_flow.run_turn(1, steps, wait_s=5, workflow_id="wf")
    assert not any(isinstance(e, tuple) for e in rec.log)


async def test_a_guard_timeout_after_shutdown_does_not_end_the_event():
    rec = Recorder()
    rec.guard_failures = [ConversationBusyTimeout()]
    rec.running = False
    await turn_flow.run_turn(1, rec.steps(), wait_s=5, workflow_id="wf")
    assert rec.log == ["begin"]


async def test_cancelling_a_turn_takes_no_failure_path_and_cancel_running_workflows_cancels_it():
    import asyncio

    rec = Recorder()
    started = asyncio.Event()

    async def hang(event_id):
        rec.log.append("agent")
        started.set()
        await asyncio.sleep(60)

    object.__setattr__(steps := rec.steps(), "run_agent", hang)
    task = asyncio.ensure_future(turn_flow.run_turn(1, steps, wait_s=5, workflow_id="wf"))
    await started.wait()
    assert await turn_flow.cancel_running_workflows(timeout=5) == 0
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(isinstance(e, tuple) for e in rec.log)  # neither finished nor failed
    assert rec.log[-1] == "guard-out"  # and the guard was released


async def test_a_workflow_that_starts_while_draining_is_cancelled_before_running_anything():
    import asyncio

    rec = Recorder()
    started = asyncio.Event()

    async def hang(event_id):
        started.set()
        await asyncio.sleep(60)

    object.__setattr__(steps := rec.steps(), "run_agent", hang)
    first = asyncio.ensure_future(turn_flow.run_turn(1, steps, wait_s=5, workflow_id="wf"))
    await started.wait()
    try:
        assert await turn_flow.cancel_running_workflows(timeout=5) == 0
        rec.log.clear()
        late = asyncio.ensure_future(
            turn_flow.run_turn(2, rec.steps(), wait_s=5, workflow_id="wf")
        )
        with pytest.raises(asyncio.CancelledError):
            await late
        assert rec.log == []  # no step ran, nothing failed: the workflow stays PENDING
    finally:
        turn_flow.reset_draining()
    with pytest.raises(asyncio.CancelledError):
        await first
    await turn_flow.run_turn(3, rec.steps(), wait_s=5, workflow_id="wf")  # runs again after the reset
    assert "agent" in rec.log


async def test_draining_drops_an_entry_whose_loop_is_closed():
    import asyncio

    class Task:
        def cancel(self):
            return False

    class ClosedLoop:
        def call_soon_threadsafe(self, *_a):
            raise RuntimeError("Event loop is closed")

    entry = (ClosedLoop(), object.__new__(Task))
    turn_flow._running.add(entry)
    try:
        assert await turn_flow.cancel_running_workflows(timeout=1) == 0
    finally:
        turn_flow._running.discard(entry)
        turn_flow.reset_draining()
    assert asyncio  # keep the import used
