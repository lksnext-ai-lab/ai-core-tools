"""Turns and notices executed by a REAL DBOS (step_019): AC-12, AC-14, AC-15, AC-26, AC-44, AC-45 and the guard.

DBOS is launched on the test database by ``dbos_runtime`` (the production workflows, steps and queue registration);
the webhook is the real endpoint of ``main.app``, the agent is simulated and the Bot Connector is a MockTransport.
"""

from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest
from db.database import SessionLocal
from models.input_channel import InputChannel
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from scheduling import input_channel_turns as ict
from services.input_channels import (
    event_registry as registry,
)
from services.input_channels import (
    ingest,
    reply_sender,
    turn_flow,
    turn_processor,
    workflow_port,
)
from services.input_channels import system_messages as sm
from services.input_channels.event_registry import cancel_queued_for_channel
from services.input_channels.system_messages import SystemMessageKey as K

from tests.integration.input_channels.dbos_flow_support import (
    Gate,
    event_workflow_id,
    leaks_in,
    post_from_own_client,
    post_text,
    register_only,
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.runtime_support import hold_guard, row
from tests.integration.input_channels.turn_support import workflow_id_of
from tests.integration.input_channels.webhook_support import REAL_IS_AVAILABLE, TEXT
from tests.support.connectors import teams_bot_fakes as tb
from tests.support.dbos_runtime import (
    operation_rows,
    wait_until,
    workflow_rows,
    workflow_status_of,
)

pytestmark = pytest.mark.integration


def _channel_workflows(hook):
    return workflow_rows(f"input-channel-event-{hook.channel_id}-")


# ------------------------------------------------------------------ AC-12


def test_a_slow_agent_never_delays_the_webhook_and_the_answer_arrives_afterwards(
    flow, agent, server
):
    gate = Gate()
    agent.gate = gate
    started = time.monotonic()
    event_id = post_text(flow, TEXT)
    # The webhook does not wait for the agent (the gate holds it until released): the bound is far below the
    # gate's own limit, and loose enough for a loaded CI machine.
    assert time.monotonic() - started < 8.0
    assert gate.entered.wait(20)
    assert row(event_id).status == "running" and server.replies == []
    gate.release.set()
    assert wait_terminal(flow, event_id) == "replied"
    assert server.replies == ["agent answer"]
    assert wait_workflow_of(flow, event_id) == "SUCCESS"


# ------------------------------------------------------------------ AC-14 flow


def test_the_same_activity_five_times_two_in_parallel_runs_one_workflow_one_agent_call_one_reply(
    flow, agent, server
):
    payload = flow.message()
    token = tb.make_token()
    barrier = threading.Barrier(2)
    codes: list[int] = []

    def parallel():
        barrier.wait(10)
        codes.append(post_from_own_client(payload, token, flow.public_id))

    threads = [threading.Thread(target=parallel) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    codes += [post_from_own_client(payload, token, flow.public_id) for _ in range(3)]
    assert codes == [200] * 5
    (event,) = flow.events()
    assert wait_terminal(flow, event.id) == "replied"
    assert len(flow.events()) == 1
    workflows = _channel_workflows(flow)
    assert [w["workflow_uuid"] for w in workflows] == [
        event_workflow_id(flow, event.id)
    ]
    assert len(agent.calls) == 1 and server.replies == ["agent answer"]
    assert row(event.id).reply_attempts == 1
    assert flow.channel().last_reply_at is not None


# ------------------------------------------------------------------ AC-15 flow


def test_three_messages_of_one_conversation_run_one_after_the_other_in_order(
    flow, agent, server
):
    marks: list[tuple[str, str]] = []

    async def slow_agent() -> None:
        text = agent.calls[-1]["message"]
        marks.append(("start", text))
        await asyncio.sleep(0.4)
        marks.append(("end", text))

    agent.gate = slow_agent
    ids = [post_text(flow, f"question {i}") for i in range(3)]
    for event_id in ids:
        assert wait_terminal(flow, event_id) == "replied"
    expected = [(kind, f"question {i}") for i in range(3) for kind in ("start", "end")]
    assert marks == expected  # no overlap, FIFO


def test_with_one_running_and_five_waiting_the_next_message_gets_the_busy_notice_and_is_discarded(
    flow, agent, server
):
    gate = Gate()
    agent.gate = gate
    first = post_text(flow, "turn 0")
    assert gate.entered.wait(20)
    waiting = [post_text(flow, f"turn {i}") for i in range(1, 6)]
    busy = post_text(flow, "turn 6 (too many)")
    assert (row(busy).action, row(busy).notice_key) == ("notice", "busy")
    assert wait_terminal(flow, busy) == "discarded"
    assert server.replies == [sm.render(K.BUSY, "en")]
    gate.release.set()
    for event_id in [first, *waiting]:
        assert wait_terminal(flow, event_id) == "replied"
    assert [c["message"] for c in agent.calls] == [
        f"turn {i}" for i in range(6)
    ]  # the discarded one never ran


def test_two_conversations_advance_in_parallel(flow, agent, server):
    gate = Gate()
    first_only = {"blocked": False}

    async def block_the_first_conversation() -> None:
        if agent.calls[-1]["message"] == "slow one" and not first_only["blocked"]:
            first_only["blocked"] = True
            await gate()

    agent.gate = block_the_first_conversation
    slow = post_text(flow, "slow one", conversation="a:conversation-A")
    assert gate.entered.wait(20)
    fast = post_text(flow, "fast one", conversation="a:conversation-B")
    assert wait_terminal(flow, fast) == "replied"
    assert row(slow).status == "running"
    gate.release.set()
    assert wait_terminal(flow, slow) == "replied"


# ------------------------------------------------------------------ guard against the recovery anomaly


def _plain_steps(event_id: int) -> turn_flow.TurnSteps:
    """The steps without DBOS: what a second, concurrent execution of the same turn would call."""
    wid = workflow_id_of(event_id)

    async def begin(eid):
        return await turn_processor.begin_event(eid, wid)

    async def fail_unstarted(eid, code):
        return await turn_processor.fail_unstarted_event(eid, code, wid)

    return turn_flow.TurnSteps(
        begin=begin,
        run_agent=turn_processor.run_agent_for_event,
        send=reply_sender.send_part,
        finish=turn_processor.finish_event,
        fail_unstarted=fail_unstarted,
    )


def _second_execution(event_id: int, wait_s: float) -> threading.Thread:
    thread = threading.Thread(
        target=lambda: asyncio.run(
            turn_flow.run_turn(
                event_id, _plain_steps(event_id), wait_s=wait_s, workflow_id=workflow_id_of(event_id)
            )
        ),
        daemon=True,
    )
    thread.start()
    return thread


def _count_guard_attempts(monkeypatch) -> list[int]:
    """Every try of the advisory lock (any holder or waiter) after this call."""
    from services.input_channels import conversation_guard as guard_module

    attempts: list[int] = []
    real = guard_module._acquire

    def counting(key):
        attempts.append(key)
        return real(key)

    monkeypatch.setattr(guard_module, "_acquire", counting)
    return attempts


def test_a_second_execution_of_the_same_turn_waits_finds_it_terminal_and_does_nothing(
    flow, agent, server, monkeypatch
):
    gate = Gate()
    agent.gate = gate
    event_id = post_text(flow, TEXT)
    assert gate.entered.wait(20)
    attempts = _count_guard_attempts(monkeypatch)
    second = _second_execution(event_id, wait_s=60)
    wait_until(lambda: len(attempts) >= 3, 20, "the second execution polling the guard")
    assert second.is_alive() and len(agent.calls) == 1
    gate.release.set()
    assert wait_terminal(flow, event_id) == "replied"
    second.join(30)
    assert not second.is_alive()
    assert len(agent.calls) == 1 and server.replies == [
        "agent answer"
    ]  # no second agent run, no second reply
    assert row(event_id).status == "replied"


def test_a_guard_timeout_never_ends_an_event_another_holder_is_working_on(
    flow, agent, server
):
    gate = Gate()
    agent.gate = gate
    event_id = post_text(flow, TEXT)
    assert gate.entered.wait(20)
    second = _second_execution(event_id, wait_s=1.5)
    second.join(30)
    assert not second.is_alive()
    assert (
        row(event_id).status == "running" and row(event_id).error_code is None
    )  # left to its holder
    gate.release.set()
    assert wait_terminal(flow, event_id) == "replied"


def test_a_guard_timeout_ends_an_event_nobody_started_as_busy_timeout(
    flow, agent, server
):
    event_id = register_only(flow, TEXT)
    s = SessionLocal()
    try:
        key = Repo.get_thread(s, row(event_id).thread_id).conversation_key_hash
    finally:
        s.close()
    started, release, marks = threading.Event(), threading.Event(), []
    holder = threading.Thread(
        target=hold_guard, args=(key, started, release, marks, 30.0)
    )
    holder.start()
    assert started.wait(10)
    try:
        _second_execution(event_id, wait_s=1.5).join(30)
    finally:
        release.set()
        holder.join(30)
    ev = row(event_id)
    assert (ev.status, ev.error_code) == ("failed", "CONVERSATION_BUSY_TIMEOUT")
    assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)
    assert agent.calls == [] and server.replies == []


# ------------------------------------------------------------------ AC-26 with DBOS


def test_a_429_with_retry_after_is_retried_by_dbos_without_rerunning_the_agent(
    flow, agent, server, sleeps
):
    server.script = [
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(200, json={"id": "r"}),
    ]
    event_id = post_text(flow, TEXT)
    assert wait_terminal(flow, event_id) == "replied"
    assert (
        len(agent.calls) == 1 and len(server.replies) == 2
    )  # the same part sent twice, the agent once
    assert sleeps == [1.0]
    assert row(event_id).reply_attempts == 2


def test_a_503_on_every_attempt_fails_after_the_configured_attempts_and_leaks_nothing(
    flow, agent, server
):
    attempts = ict.get_input_channels_config().reply_max_attempts
    server.script = [httpx.Response(503) for _ in range(attempts)]
    event_id = post_text(flow, TEXT)
    assert wait_terminal(flow, event_id, 60) == "failed"
    ev = row(event_id)
    assert (ev.error_code, ev.reply_attempts) == ("PROVIDER_UNAVAILABLE", attempts)
    assert len(agent.calls) == 1 and len(server.replies) == attempts
    assert (
        wait_workflow_of(flow, event_id) == "SUCCESS"
    )  # the workflow handled the exhaustion itself
    assert (
        leaks_in(
            _channel_workflows(flow)
            + operation_rows(f"input-channel-event-{flow.channel_id}-")
        )
        == []
    )


def test_the_last_attempt_does_not_wait_for_retry_after_and_ends_throttled(
    flow, agent, server, sleeps
):
    attempts = ict.get_input_channels_config().reply_max_attempts
    server.script = [
        httpx.Response(429, headers={"Retry-After": "5"}) for _ in range(attempts)
    ]
    event_id = post_text(flow, TEXT)
    assert wait_terminal(flow, event_id, 60) == "failed"
    assert row(event_id).error_code == "PROVIDER_THROTTLED"
    assert sleeps == [5.0] * (
        attempts - 1
    )  # nothing retries after the last one: no wait


def test_a_401_fails_after_a_single_attempt(flow, agent, server):
    server.script = [httpx.Response(401)]
    event_id = post_text(flow, TEXT)
    assert wait_terminal(flow, event_id) == "failed"
    assert row(event_id).error_code == "CREDENTIALS_REJECTED"
    assert (
        len(server.replies) == 1
        and row(event_id).reply_attempts == 1
        and len(agent.calls) == 1
    )


# ------------------------------------------------------------------ AC-44


# ------------------------------------------------------------------ AC-45 flow


def test_the_payload_lives_until_the_terminal_state_for_every_ending(
    flow, agent, server
):
    gate = Gate()
    agent.gate = gate
    ended = {}
    ended["replied"] = post_text(flow, TEXT)
    assert gate.entered.wait(20)
    during = row(ended["replied"])
    assert (
        during.status == "running" and during.pending_text == TEXT
    )  # present while the agent works
    gate.release.set()
    agent.gate = None
    assert wait_terminal(flow, ended["replied"]) == "replied"

    server.script = [httpx.Response(401)]
    ended["failed"] = post_text(flow, TEXT)
    assert wait_terminal(flow, ended["failed"]) == "failed"

    server.script = [httpx.ReadTimeout("late")]
    ended["unknown"] = post_text(flow, TEXT)
    assert wait_terminal(flow, ended["unknown"]) == "unknown"

    flow.configure(max_queued_per_conversation=0)
    ended["discarded"] = post_text(flow, TEXT)
    assert wait_terminal(flow, ended["discarded"]) == "discarded"
    flow.configure(max_queued_per_conversation=5)

    for status, event_id in ended.items():
        ev = row(event_id)
        assert ev.status == status
        assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (
            None,
            None,
            None,
        ), status


def test_a_message_read_before_a_concurrent_disable_ends_cancelled_without_agent_or_reply(
    flow, agent, server, monkeypatch
):
    real = registry.register

    def disable_then_register(db, **kwargs):
        s = SessionLocal()
        try:
            flow.update_channel(enabled=False)
            cancel_queued_for_channel(s, flow.channel_id)
            s.commit()
        finally:
            s.close()
        return real(db, **kwargs)

    monkeypatch.setattr(ingest.registry, "register", disable_then_register)
    assert flow.post().status_code == 200
    (event,) = flow.events()
    assert wait_terminal(flow, event.id) == "cancelled"
    ev = row(event.id)
    assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)
    assert agent.calls == [] and server.replies == []
    assert wait_workflow_of(flow, event.id) == "SUCCESS"


# ------------------------------------------------------------------ the workflow id belongs to its event


# ------------------------------------------------------------------ a channel purged in the middle of a turn


def test_a_channel_purged_while_the_agent_runs_gets_its_checkpoint_and_files_removed_and_nothing_is_sent(
    flow, agent, server, monkeypatch
):
    from services.input_channels import orphan_cleanup, purge

    gate = Gate()
    agent.gate = gate
    event_id = post_text(flow, TEXT)
    assert gate.entered.wait(20)
    conversation_id = agent.calls[0]["conversation_id"]
    s = SessionLocal()
    try:
        purge.purge_channel(s, s.get(InputChannel, flow.channel_id))
    finally:
        s.close()
    cleaned: dict[str, list] = {"threads": [], "files": []}

    async def delete_thread_history(agent_id, session_id):
        cleaned["threads"].append((agent_id, session_id))

    monkeypatch.setattr(
        orphan_cleanup.ConversationService,
        "delete_thread_history",
        staticmethod(delete_thread_history),
    )
    monkeypatch.setattr(
        purge.FileManagementService,
        "delete_conversation_storage",
        lambda self, agent_id, user_context, conv_id: cleaned["files"].append(
            (agent_id, conv_id)
        ),
    )
    gate.release.set()
    wait_until(lambda: cleaned["threads"], 30, "orphan cleanup")
    assert cleaned["files"] == [(flow.ids["agent"], str(conversation_id))]
    assert [a for a, _ in cleaned["threads"]] == [flow.ids["agent"]]
    assert server.replies == []  # nothing is sent for a purged channel
    assert row_gone(event_id)


def row_gone(event_id: int) -> bool:
    s = SessionLocal()
    try:
        from models.input_channel_runtime import InputChannelEvent

        return s.get(InputChannelEvent, event_id) is None
    finally:
        s.close()


# ------------------------------------------------------------------ DBOS not running


def test_without_dbos_the_webhook_answers_503_and_registers_nothing(hook, monkeypatch):
    from scheduling import periodic_agent_task

    monkeypatch.setattr(workflow_port, "is_available", REAL_IS_AVAILABLE)
    monkeypatch.setattr(
        periodic_agent_task.initialize_dbos, "started", False, raising=False
    )
    workflow_port.set_event_enqueuer(None)
    resp = hook.post()
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    assert hook.events() == []


def test_the_run_status_helpers_see_the_workflow_after_a_flow(flow, agent, server):
    event_id = post_text(flow, TEXT)
    assert wait_terminal(flow, event_id) == "replied"
    assert wait_workflow_of(flow, event_id) == "SUCCESS"
    assert workflow_status_of(event_workflow_id(flow, event_id)) == "SUCCESS"
