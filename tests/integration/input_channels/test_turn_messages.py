"""Reply content of a turn: AC-21 (parts, notes, structured output) and AC-22 (every FR-9 case in en/es/eu) (step_018)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from services.hitl_approval_service import ApprovalNotSupportedError
from services.input_channels import system_messages as sm
from services.input_channels.system_messages import SystemMessageKey as K

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import (
    assert_no_payload,
    post_event,
    run_turn,
)

pytestmark = pytest.mark.integration

# ------------------------------------------------------------------ AC-21 / AC-22 through the real path


def _expect_reply(hook, agent, server, language, text):
    hook.update_channel(reply_language=language)
    server.requests.clear()
    run_turn(post_event(hook))
    assert server.replies == [text]


def _service_retired():
    from types import SimpleNamespace

    from utils.service_lifecycle import ServiceRetiredError

    service = SimpleNamespace(
        service_id=1,
        name="svc",
        end_of_service_at=datetime(2026, 1, 1, tzinfo=UTC),
        deprecation_notice=None,
    )
    return ServiceRetiredError(service, "ai")


def _step_limit():
    from langgraph.errors import GraphRecursionError

    try:
        try:
            raise GraphRecursionError("Recursion limit of 50 reached secret")
        except GraphRecursionError:
            raise HTTPException(
                500, detail="Agent execution failed: Recursion limit secret"
            )
    except HTTPException as exc:
        return exc


@pytest.mark.parametrize("language", ["en", "es", "eu"])
def test_every_agent_failure_answers_a_fixed_message_in_the_channel_language(
    hook, agent, server, language
):
    leak = "SECRET-LLM-TEXT http://internal.example/trace"
    cases = [
        (RuntimeError(leak), K.AGENT_ERROR),
        (HTTPException(500, detail=f"Agent execution failed: {leak}"), K.AGENT_ERROR),
        (TimeoutError(leak), K.AGENT_ERROR),
        (_service_retired(), K.SERVICE_RETIRED),
        (_step_limit(), K.STEP_LIMIT),
        (
            HTTPException(429, detail=f"Monthly system LLM quota exhausted {leak}"),
            K.QUOTA_EXCEEDED,
        ),
        (
            HTTPException(409, detail=ApprovalNotSupportedError(leak).to_dict()),
            K.APPROVAL_REQUIRED,
        ),
    ]
    hook.update_channel(reply_language=language)
    for error, key in cases:
        agent.error = error
        server.requests.clear()
        event_id = post_event(hook)
        run_turn(event_id)
        (text,) = server.replies
        correlation = row(event_id).correlation_id
        assert text == sm.render(key, language, correlation_id=correlation)
        for banned in (
            leak,
            "Traceback",
            "Error",
            "HTTP",
            "Recursion",
            "internal.example",
        ):
            assert banned not in text
    agent.error = None
    agent.result = {"response": "   "}
    _expect_reply(hook, agent, server, language, sm.render(K.NO_RESPONSE, language))


@pytest.mark.parametrize("language", ["en", "es", "eu"])
def test_notes_and_notices_in_the_channel_language(hook, agent, server, language):
    agent.result = {"response": "ok", "files_data": [{"file_id": "1"}]}
    _expect_reply(
        hook,
        agent,
        server,
        language,
        "ok\n\n" + sm.render(K.FILES_NOT_SENT_NOTE, language),
    )
    attachments = [
        {"contentType": "image/png", "contentUrl": "https://example.test/a.png"}
    ]
    agent.result = {"response": "ok"}
    server.requests.clear()
    run_turn(post_event(hook, hook.message(attachments=attachments)))
    assert server.replies == [
        "ok\n\n" + sm.render(K.ATTACHMENTS_IGNORED_NOTE, language)
    ]
    for payload, key in (
        (hook.message(text=""), K.EMPTY_MESSAGE),
        (hook.message(text="", attachments=attachments), K.ATTACHMENTS_ONLY),
    ):
        server.requests.clear()
        event_id = post_event(hook, payload)
        before = len(agent.calls)
        outcome = run_turn(event_id)
        assert (
            outcome.begin == "notice" and len(agent.calls) == before
        )  # the agent is not called
        assert server.replies == [sm.render(key, language)]
        assert row(event_id).status == "replied"


@pytest.mark.parametrize("language", ["en", "es", "eu"])
def test_busy_and_rate_limited_notices_end_discarded(hook, agent, server, language):
    hook.update_channel(reply_language=language)
    hook.configure(max_queued_per_conversation=1)
    first, busy = post_event(hook), post_event(hook)
    notice = row(busy)
    assert (notice.action, notice.notice_key) == ("notice", "busy")
    outcome = run_turn(busy)
    assert outcome.begin == "notice" and server.replies == [sm.render(K.BUSY, language)]
    assert row(busy).status == "discarded"
    assert_no_payload(busy)
    run_turn(first)
    hook.configure(sender_rate_limit_per_minute=1, max_queued_per_conversation=5)
    limited = post_event(
        hook
    )  # earlier messages of this sender already used the one-per-minute budget
    assert row(limited).notice_key == "rate_limited"
    server.requests.clear()
    run_turn(limited)
    assert (
        server.replies == [sm.render(K.RATE_LIMITED, language)]
        and row(limited).status == "discarded"
    )


def test_long_answer_is_split_in_order_with_the_truncation_note(hook, agent, server):
    words = " ".join(
        f"w{i:05d}" for i in range(6000)
    )  # about 42 000 characters, Teams takes 7000
    agent.result = {"response": words}
    outcome = run_turn(post_event(hook))
    assert outcome.parts == 3 and outcome.results == ["accepted"] * 3
    replies = server.replies
    assert len(replies) == 3 and all(len(r) <= 7000 for r in replies)
    assert (
        replies[0].startswith("w00000")
        and sm.render(K.TRUNCATED_NOTE, "en") in replies[-1]
    )
    assert "".join(replies[0].split()) < "".join(replies[1].split())  # in order


def test_output_parser_dict_is_a_json_block_and_markdown_is_neutralised(
    hook, agent, server
):
    agent.result = {"response": {"name": "x", "n": 1}}
    run_turn(post_event(hook))
    assert (
        server.replies[0].startswith("```json\n") and '"name": "x"' in server.replies[0]
    )
    agent.result = {"response": "[go](http://x.example/a) ![i](file://data/o/i.png)"}
    server.requests.clear()
    run_turn(post_event(hook))
    (text,) = server.replies
    assert (
        "](" not in text
        and "file://" not in text
        and sm.render(K.FILES_NOT_SENT_NOTE, "en") in text
    )
