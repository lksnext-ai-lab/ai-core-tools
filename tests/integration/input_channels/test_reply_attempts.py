"""Classification of every reply attempt (AC-26) and the checks before each of them (step_018).

``send_part`` is called by hand, once per attempt, against the simulated Bot Connector. A retryable outcome raises
``RetryableReplyError`` (the workflow step's retry policy decides about the next attempt); nothing re-runs the agent.
"""

from __future__ import annotations

import httpx
import pytest
from services.input_channels import reply_sender, turn_processor
from services.input_channels.reply_sender import RetryableReplyError, send_part
from utils.input_channels_config import get_input_channels_config

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import (
    arun,
    post_event,
)
from tests.integration.input_channels.webhook_support import TEXT
from tests.support.connectors import teams_bot_fakes as tb

pytestmark = pytest.mark.integration


@pytest.fixture
def ready(hook, agent, server):
    """An event whose agent step is done: ``running`` with a stored reply, nothing sent yet."""
    event_id = post_event(hook)

    async def until_agent():
        assert (await turn_processor.begin_event(event_id)).action == "run"
        return await turn_processor.run_agent_for_event(event_id)

    assert arun(until_agent()).parts == 1
    server.requests.clear()
    return event_id


def _status(code, **headers):
    return httpx.Response(
        code, headers=headers, json={"message": "provider text that must not leak"}
    )


def test_2xx_is_accepted_and_moves_the_event_to_replying(ready, server, agent):
    assert arun(send_part(ready, 0)).outcome == "accepted"
    assert server.replies == ["agent answer"]
    ev = row(ready)
    assert (ev.status, ev.reply_attempts, ev.pending_text) == (
        "replying",
        1,
        TEXT,
    )  # AC-45: text kept until finish
    assert len(agent.calls) == 1


def test_429_waits_the_retry_after_and_raises_a_retryable_error(ready, server, sleeps):
    server.script.append(_status(429, **{"Retry-After": "3"}))
    with pytest.raises(RetryableReplyError) as info:
        arun(send_part(ready, 0))
    assert sleeps == [3.0]
    assert info.value.error_code == "PROVIDER_THROTTLED" and info.value.retry_after == 3
    assert str(info.value) == "input channel reply is retryable"  # fixed message
    assert row(ready).reply_attempts == 1
    assert arun(send_part(ready, 0)).outcome == "accepted"  # the step's next attempt
    assert row(ready).reply_attempts == 2


def test_retry_after_is_capped(ready, server, sleeps):
    server.script.append(_status(429, **{"Retry-After": "999"}))
    with pytest.raises(RetryableReplyError):
        arun(send_part(ready, 0))
    assert sleeps == [float(get_input_channels_config().reply_max_retry_delay_seconds)]


def test_503_raises_without_waiting(ready, server, sleeps):
    server.script.append(_status(503))
    with pytest.raises(RetryableReplyError) as info:
        arun(send_part(ready, 0))
    assert sleeps == [] and info.value.error_code == "PROVIDER_UNAVAILABLE"


def test_a_connection_failure_is_retryable(ready, server, sleeps):
    server.script.append(httpx.ConnectError("no route 10.0.0.1"))
    with pytest.raises(RetryableReplyError) as info:
        arun(send_part(ready, 0))
    assert (
        "10.0.0.1" not in repr(info.value) and info.value.error_code == "NETWORK_ERROR"
    )


def test_401_is_terminal_and_refreshes_the_token(ready, server):
    before = server.token_requests
    server.script.append(_status(401))
    assert arun(send_part(ready, 0)).error_code == "CREDENTIALS_REJECTED"
    # The token cache does not outlive the event loop (each ``arun`` is a new loop), so the call fetches a token
    # and, because the 401 invalidated it, asks once more; the result stays terminal.
    assert server.token_requests - before == 2
    assert len(server.replies) == 1


def test_403_is_terminal_without_a_token_refresh(ready, server):
    before = server.token_requests
    server.script.append(_status(403))
    assert arun(send_part(ready, 0)).error_code == "CREDENTIALS_REJECTED"
    assert (
        server.token_requests - before == 1
    )  # only the initial token request: a 403 does not invalidate it


def test_404_is_terminal_conversation_not_found(ready, server):
    server.script.append(_status(404))
    assert arun(send_part(ready, 0)).error_code == "CONVERSATION_NOT_FOUND"
    assert len(server.replies) == 1  # not retried


def test_a_timeout_after_sending_is_unknown_and_not_retried(ready, server, sleeps):
    server.script.append(httpx.ReadTimeout("late"))
    assert arun(send_part(ready, 0)).outcome == "unknown"
    assert sleeps == [] and len(server.replies) == 1


def test_other_4xx_is_a_terminal_provider_rejection(ready, server):
    server.script.append(_status(400))
    assert arun(send_part(ready, 0)).error_code == "PROVIDER_REJECTED"


def test_the_checks_run_before_every_attempt(ready, hook, server):
    server.script.append(_status(503))
    with pytest.raises(RetryableReplyError):
        arun(send_part(ready, 0))
    hook.update_channel(enabled=False)  # disabled between two attempts of the same part
    server.requests.clear()
    assert arun(send_part(ready, 0)).outcome == "cancelled"
    assert server.requests == []


def test_a_terminal_event_is_never_sent(ready, server):
    arun(turn_processor.finish_event(ready, "cancelled", None))
    server.requests.clear()
    assert arun(send_part(ready, 0)).outcome == "cancelled" and server.requests == []


def test_a_part_that_does_not_exist_is_an_error_code_not_a_request(ready, server):
    assert (
        arun(send_part(ready, 5)).error_code == "AGENT_ERROR" and server.requests == []
    )


def test_a_notice_is_rendered_from_the_catalogue_in_the_channel_language(hook, server):
    hook.update_channel(reply_language="es")
    event_id = post_event(hook, hook.message(text=""))
    assert arun(turn_processor.begin_event(event_id)).action == "notice"
    assert arun(send_part(event_id, 0)).outcome == "accepted"
    assert server.replies == ["Escribe una pregunta, por favor."]
    assert row(event_id).status == "replying"


def test_the_token_never_appears_in_the_error_or_the_result(ready, server):
    server.script.append(_status(503))
    with pytest.raises(RetryableReplyError) as info:
        arun(send_part(ready, 0))
    blob = repr(info.value) + str(info.value) + repr(info.value.__dict__)
    assert (
        tb.ACCESS_TOKEN not in blob and tb.SERVICE_URL not in blob and TEXT not in blob
    )


def test_exhausted_retries_map_to_a_throttled_or_unavailable_code():
    assert (
        reply_sender.exhausted_error_code("PROVIDER_THROTTLED") == "PROVIDER_THROTTLED"
    )
    for code in ("PROVIDER_UNAVAILABLE", "NETWORK_ERROR", None):
        assert reply_sender.exhausted_error_code(code) == "PROVIDER_UNAVAILABLE"
