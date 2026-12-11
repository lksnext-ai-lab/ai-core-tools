"""Turn processing over a real database and a simulated Bot Connector (step_018): AC-19, 20, 18, 9, 32, 45, FR-8.2b, reentrancy."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime

import pytest
from db.database import SessionLocal
from fastapi import HTTPException
from models.agent import Agent
from models.conversation import Conversation
from models.hitl_approval import ApprovalChannel, HITLApproval
from models.input_channel import InputChannel
from models.input_channel_runtime import InputChannelEvent
from services import agent_metrics_recorder
from services.hitl_approval_service import ApprovalNotSupportedError
from services.input_channels import agent_turn, turn_context, turn_processor
from services.input_channels import system_messages as sm
from services.input_channels.identity import BillingUserUnavailableError
from services.input_channels.system_messages import SystemMessageKey as K
from sqlalchemy import select
from utils.input_channels_config import get_input_channels_config

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import (
    arun,
    assert_no_payload,
    post_event,
    run_turn,
)
from tests.integration.input_channels.webhook_support import TEXT, capture_app_logs

pytestmark = pytest.mark.integration


# ------------------------------------------------------------------ the happy path, AC-19, AC-45


def test_a_turn_runs_the_agent_with_the_channel_identity_and_replies(
    hook, agent, server
):
    event_id = post_event(hook)
    seen = {}
    agent.on_call = lambda kw: seen.update(
        pending_text=row(event_id).pending_text, status=row(event_id).status
    )
    outcome = run_turn(event_id)
    assert (outcome.begin, outcome.parts, outcome.results) == ("run", 1, ["accepted"])
    (call,) = agent.calls
    ctx = call["user_context"]
    assert (
        ctx["user_id"] == f"input_channel_{hook.channel_id}"
        and ctx["app_id"] == hook.ids["app"]
    )
    assert (
        ctx["input_channel_id"] == hook.channel_id
        and ctx["billing_user_id"] == hook.ids["user"]
    )
    assert (
        ctx["caller_type_override"] == "INPUT_CHANNEL"
        and "api_key" not in ctx
        and "api_key_id" not in ctx
    )
    assert call["channel"] is ApprovalChannel.INPUT_CHANNEL
    assert (
        call["message"] == TEXT
        and call["agent_id"] == hook.ids["agent"]
        and call.get("file_references") is None
    )
    assert agent_metrics_recorder._detect_caller_type(ctx) == "INPUT_CHANNEL"
    assert seen == {
        "pending_text": TEXT,
        "status": "running",
    }  # AC-45: still there while the agent runs
    assert server.replies == ["agent answer"]
    ev = row(event_id)
    assert (
        ev.status == "replied"
        and ev.reply_attempts == 1
        and ev.agent_started_at is not None
    )
    assert_no_payload(event_id)
    channel = hook.channel()
    assert channel.last_reply_at is not None and channel.last_error_code is None


def test_conversation_is_bound_and_belongs_to_the_channel(hook, agent, server):
    run_turn(post_event(hook))
    (call,) = agent.calls
    s = SessionLocal()
    try:
        conv = s.get(Conversation, call["conversation_id"])
        assert (conv.input_channel_id, conv.user_id, conv.agent_id) == (
            hook.channel_id,
            None,
            hook.ids["agent"],
        )
    finally:
        s.close()


def test_the_typing_indicator_is_sent_while_the_agent_runs(hook, agent, server):
    typing_seen = (
        asyncio.Event()
    )  # set by the simulated connector when the indicator arrives

    async def wait_for_typing():
        await asyncio.wait_for(typing_seen.wait(), 10)

    agent.gate = (
        wait_for_typing  # the "agent" answers only after the indicator was sent
    )
    server.on_request = lambda r: r.body.get("type") == "typing" and typing_seen.set()
    run_turn(post_event(hook))
    assert len(server.typing) >= 1 and server.replies == ["agent answer"]


# ------------------------------------------------------------------ AC-20: HITL


def test_a_hitl_pause_is_rejected_and_answered_with_the_approval_message(
    hook, agent, server
):
    agent.error = HTTPException(
        409, detail=ApprovalNotSupportedError("secret tool args").to_dict()
    )
    event_id = post_event(hook)
    run_turn(event_id)
    assert server.replies == [sm.render(K.APPROVAL_REQUIRED, "en")]
    s = SessionLocal()
    try:
        pending = (
            s.execute(
                select(HITLApproval).where(HITLApproval.agent_id == hook.ids["agent"])
            )
            .scalars()
            .all()
        )
    finally:
        s.close()
    assert pending == []
    ev = row(event_id)
    assert (ev.status, ev.error_code) == ("failed", "APPROVAL_REQUIRED")
    assert hook.channel().last_error_code == "APPROVAL_REQUIRED"


# ------------------------------------------------------------------ reentrancy and recovery


def test_run_agent_twice_calls_the_agent_once_when_the_reply_is_stored(
    hook, agent, server
):
    event_id = post_event(hook)

    async def twice():
        assert (await turn_processor.begin_event(event_id)).action == "run"
        first = await turn_processor.run_agent_for_event(event_id)
        second = await turn_processor.run_agent_for_event(event_id)
        return first, second

    first, second = arun(twice())
    assert first.parts == second.parts == 1 and first == second
    assert len(agent.calls) == 1
    assert (
        row(event_id).pending_reply == ["agent answer"]
        and row(event_id).pending_text == TEXT
    )


def test_begin_event_is_reentrant_for_a_running_event(hook, agent, server):
    event_id = post_event(hook)
    assert arun(turn_processor.begin_event(event_id)).action == "run"
    started = row(event_id).started_at
    assert arun(turn_processor.begin_event(event_id)).action == "run"
    assert row(event_id).status == "running" and row(event_id).started_at == started


def test_a_recovered_execution_reruns_the_agent_on_the_same_conversation(
    hook, agent, server
):
    run_turn(post_event(hook))
    first_conversation = agent.calls[0]["conversation_id"]
    event_id = post_event(hook)
    assert arun(turn_processor.begin_event(event_id)).action == "run"
    s = SessionLocal()
    try:  # the crash: the agent had started and nothing was stored
        s.query(InputChannelEvent).filter_by(id=event_id).update(
            {"agent_started_at": datetime.now(UTC)}
        )
        s.commit()
    finally:
        s.close()
    with capture_app_logs() as lines:
        assert arun(turn_processor.run_agent_for_event(event_id)).parts == 1
    assert (
        len(agent.calls) == 2
        and agent.calls[1]["conversation_id"] == first_conversation
    )
    blob = "\n".join(lines)
    assert "outcome=recovered_rerun" in blob and TEXT not in blob


# ------------------------------------------------------------------ AC-18, AC-9


def test_changing_the_agent_starts_a_new_conversation_with_the_new_agent(
    hook, agent, server
):
    run_turn(post_event(hook))
    s = SessionLocal()
    try:
        second = Agent(name="second-agent", app_id=hook.ids["app"])
        s.add(second)
        s.commit()
        second_id = second.agent_id
    finally:
        s.close()
    hook.update_channel(agent_id=second_id)
    run_turn(post_event(hook))
    old, new = agent.calls
    assert (old["agent_id"], new["agent_id"]) == (hook.ids["agent"], second_id)
    assert old["conversation_id"] != new["conversation_id"]
    run_turn(post_event(hook))
    assert (
        agent.calls[2]["conversation_id"] == new["conversation_id"]
    )  # and it is reused afterwards


def test_a_mention_only_group_message_gets_the_empty_notice_and_never_runs_the_agent(
    hook, agent, server
):
    payload = hook.message(text="<at>Bot</at>")
    payload["conversation"]["conversationType"] = "groupChat"
    payload["entities"] = [
        {
            "type": "mention",
            "mentioned": {"id": "28:bot-0123456789", "name": "Bot"},
            "text": "<at>Bot</at>",
        }
    ]
    event_id = post_event(hook, payload)
    assert (row(event_id).action, row(event_id).notice_key) == (
        "notice",
        "empty_message",
    )
    run_turn(event_id)
    assert agent.calls == [] and server.replies == [sm.render(K.EMPTY_MESSAGE, "en")]


# ------------------------------------------------------------------ AC-32 and FR-8.2b


def _delete_channel(hook):
    s = SessionLocal()
    try:
        s.query(InputChannel).filter_by(id=hook.channel_id).delete()
        s.commit()
    finally:
        s.close()


def test_a_channel_deleted_after_the_agent_ran_sends_nothing(hook, agent, server):
    from services.input_channels import reply_sender

    event_id = post_event(hook)

    async def until_agent():
        await turn_processor.begin_event(event_id)
        return await turn_processor.run_agent_for_event(event_id)

    assert arun(until_agent()).parts == 1
    _delete_channel(hook)
    server.requests.clear()
    assert arun(reply_sender.send_part(event_id, 0)).outcome == "cancelled"
    assert server.requests == []  # no HTTP request of any kind
    assert arun(turn_processor.begin_event(event_id)).action == "stop"
    assert arun(turn_processor.run_agent_for_event(event_id)).parts == 0
    arun(
        turn_processor.finish_event(event_id, "replied", None)
    )  # nothing to finish: no error
    assert row_or_none(event_id) is None


def row_or_none(event_id):
    s = SessionLocal()
    try:
        return s.get(InputChannelEvent, event_id)
    finally:
        s.close()


def test_a_channel_disabled_before_begin_cancels_without_agent_or_reply(
    hook, agent, server
):
    event_id = post_event(hook)
    hook.update_channel(enabled=False)
    outcome = run_turn(event_id)
    assert outcome.begin == "stop" and agent.calls == [] and server.replies == []
    ev = row(event_id)
    assert ev.status == "cancelled"
    assert_no_payload(event_id)


def test_kill_switch_off_cancels_without_agent_or_reply(
    hook, agent, server, monkeypatch
):
    event_id = post_event(hook)
    off = dataclasses.replace(get_input_channels_config(), enabled=False)
    monkeypatch.setattr(turn_context, "get_input_channels_config", lambda: off)
    outcome = run_turn(event_id)
    assert outcome.begin == "stop" and agent.calls == [] and server.replies == []
    assert row(event_id).status == "cancelled"
    assert_no_payload(event_id)


def test_disabling_after_begin_stops_the_run_and_the_send(hook, agent, server):
    event_id = post_event(hook)
    assert arun(turn_processor.begin_event(event_id)).action == "run"
    hook.update_channel(enabled=False)
    assert arun(turn_processor.run_agent_for_event(event_id)).parts == 0
    assert agent.calls == [] and row(event_id).status == "cancelled"
    assert server.replies == []


# ------------------------------------------------------------------ billing (step_012 amendment)


def test_no_billable_user_fails_the_event_with_config_invalid(
    hook, agent, server, monkeypatch
):
    def unavailable(db, channel):
        raise BillingUserUnavailableError

    monkeypatch.setattr(agent_turn, "channel_user_context", unavailable)
    event_id = post_event(hook)
    run_turn(event_id)
    assert agent.calls == [] and server.replies == []
    ev = row(event_id)
    assert (ev.status, ev.error_code) == ("failed", "CONFIG_INVALID")
    assert hook.channel().last_error_code == "CONFIG_INVALID"
    assert_no_payload(event_id)


def test_a_context_without_billing_user_is_refused(hook, agent, server, monkeypatch):
    real = agent_turn.channel_user_context

    def without(db, channel):
        context, warning = real(db, channel)
        return {**context, "billing_user_id": None}, warning

    monkeypatch.setattr(agent_turn, "channel_user_context", without)
    event_id = post_event(hook)
    run_turn(event_id)
    assert agent.calls == [] and row(event_id).status == "failed"
    assert hook.channel().last_error_code == "CONFIG_INVALID"


def test_the_billing_fallback_warning_is_stored_on_the_channel(hook, agent, server):
    s = SessionLocal()
    try:
        s.query(InputChannel).filter_by(id=hook.channel_id).update({"created_by": None})
        s.commit()
    finally:
        s.close()
    run_turn(post_event(hook))
    assert (
        agent.calls[0]["user_context"]["billing_user_id"] == hook.ids["user"]
    )  # the App owner
    assert hook.channel().warning_code == "BILLING_FALLBACK_OWNER"


# ------------------------------------------------------------------ AC-45: every terminal state clears the payload


def test_every_terminal_state_clears_text_reply_and_reference(hook, agent, server):
    ids = {}
    ids["replied"] = post_event(hook)
    run_turn(ids["replied"])
    agent.error = RuntimeError("x")
    ids["failed"] = post_event(hook)
    run_turn(ids["failed"])
    agent.error = None
    from httpx import ReadTimeout

    server.script.append(ReadTimeout("late"))
    ids["unknown"] = post_event(hook)
    run_turn(ids["unknown"])
    hook.configure(max_queued_per_conversation=0)
    ids["discarded"] = post_event(hook)
    run_turn(ids["discarded"])
    hook.configure(max_queued_per_conversation=5)
    ids["cancelled"] = post_event(hook)
    hook.update_channel(enabled=False)
    run_turn(ids["cancelled"])
    for expected, event_id in ids.items():
        assert row(event_id).status == expected, expected
        assert_no_payload(event_id)
    assert row(ids["failed"]).error_code == "AGENT_ERROR"
    assert row(ids["unknown"]).error_code == "TIMEOUT_AFTER_SEND"
    assert "ReadTimeout" not in str(hook.channel().last_error_code)


def test_finish_event_is_idempotent_and_never_reopens_a_terminal_event(
    hook, agent, server
):
    event_id = post_event(hook)
    run_turn(event_id)
    arun(turn_processor.finish_event(event_id, "failed", "AGENT_ERROR"))
    ev = row(event_id)
    assert (ev.status, ev.error_code) == ("replied", None)
