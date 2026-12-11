"""What the step functions log, return and raise (NFR-8, AC-33 for the processing half, AC-44 contract) (step_018)."""

from __future__ import annotations

import httpx
import pytest
from services.input_channels import reply_sender, turn_processor
from services.input_channels.reply_sender import RetryableReplyError

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import arun, post_event, run_turn
from tests.integration.input_channels.webhook_support import (
    CONVERSATION,
    NAME,
    TEXT,
    capture_app_logs,
)
from tests.support.connectors import teams_bot_fakes as tb

pytestmark = pytest.mark.integration

ANSWER = "the secret agent answer 5521"
LLM_ERROR = "provider said: key sk-LEAK-0001 at http://internal.example/trace"
LEAKS = (
    TEXT,
    NAME,
    ANSWER,
    LLM_ERROR,
    "sk-LEAK-0001",
    tb.SERVICE_URL,
    tb.ACCESS_TOKEN,
    CONVERSATION,
    "29:sender-0123456789",
    "aad-object-0123456789",
    tb.TENANT_ID,
)


def test_a_flow_with_success_failure_and_retries_logs_no_message_data(
    hook, agent, server, sleeps
):
    with capture_app_logs() as lines:
        agent.result = {"response": ANSWER}
        run_turn(post_event(hook))
        agent.error = RuntimeError(LLM_ERROR)
        run_turn(post_event(hook))
        agent.error = None
        event_id = post_event(hook)
        server.script.append(
            httpx.Response(429, headers={"Retry-After": "2"}, text=LLM_ERROR)
        )
        arun(turn_processor.begin_event(event_id))
        arun(turn_processor.run_agent_for_event(event_id))
        with pytest.raises(RetryableReplyError):
            arun(reply_sender.send_part(event_id, 0))
        arun(turn_processor.finish_event(event_id, "failed", "PROVIDER_THROTTLED"))
    blob = "\n".join(lines)
    assert [leak for leak in LEAKS if leak in blob] == []
    for outcome in ("outcome=executed", "outcome=replied", "outcome=failed"):
        assert outcome in blob
    assert f"channel_id={hook.channel_id}" in blob and "correlation_id=" in blob


def test_step_results_are_plain_picklable_values(hook, agent, server):
    import dataclasses
    import enum
    import pickle

    event_id = post_event(hook)

    async def chain():
        begin = await turn_processor.begin_event(event_id)
        turn = await turn_processor.run_agent_for_event(event_id)
        part = await reply_sender.send_part(event_id, 0)
        done = await turn_processor.finish_event(event_id, "replied", None)
        return begin, turn, part, done

    values = arun(chain())
    assert values[3] is None
    for value in values[:3]:
        assert pickle.loads(pickle.dumps(value)) == value
        for f in dataclasses.fields(value):
            assert isinstance(getattr(value, f.name), (enum.Enum, int, str, type(None)))
    begin, turn, part, _ = values
    assert (begin.action.value, turn.parts, turn.error_code, part.outcome.value) == (
        "run",
        1,
        None,
        "accepted",
    )


def test_an_agent_error_ends_failed_through_the_step_results(hook, agent, server):
    agent.error = RuntimeError(LLM_ERROR)
    event_id = post_event(hook)
    outcome = run_turn(event_id)
    assert outcome.turn.error_code == "AGENT_ERROR" and outcome.results == ["accepted"]
    ev = row(event_id)
    assert (ev.status, ev.error_code) == ("failed", "AGENT_ERROR")
    assert hook.channel().last_error_code == "AGENT_ERROR"
    assert LLM_ERROR not in str(ev.__dict__)


def test_finish_event_does_exactly_what_it_is_told(hook, agent, server):
    """No hidden rewrite: a stored agent error does not turn an explicit ``replied`` into ``failed``."""
    agent.error = RuntimeError(LLM_ERROR)
    event_id = post_event(hook)

    async def until_sent():
        await turn_processor.begin_event(event_id)
        await turn_processor.run_agent_for_event(event_id)
        await reply_sender.send_part(event_id, 0)

    arun(until_sent())
    arun(turn_processor.finish_event(event_id, "replied", None))
    assert row(event_id).status == "replied"


def test_reentry_with_a_stored_reply_returns_the_same_error_code(hook, agent, server):
    agent.error = RuntimeError(LLM_ERROR)
    event_id = post_event(hook)

    async def twice():
        await turn_processor.begin_event(event_id)
        return (
            await turn_processor.run_agent_for_event(event_id),
            await turn_processor.run_agent_for_event(event_id),
        )

    first, second = arun(twice())
    assert first == second and second.error_code == "AGENT_ERROR" and second.parts == 1
    assert len(agent.calls) == 1
