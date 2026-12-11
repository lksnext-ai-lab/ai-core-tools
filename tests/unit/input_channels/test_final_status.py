"""final_status_for: the one source of truth of an event's end state (step_018)."""

import pytest
from services.input_channels import event_states as states
from services.input_channels import turn_processor
from services.input_channels.step_results import (
    AgentTurnResult,
    BeginAction,
    BeginOutcome,
    PartResult,
    ReplyOutcome,
)

RUN = BeginAction.RUN
NOTICE = BeginAction.NOTICE


def _part(value: str) -> PartResult:
    if value in ("accepted", "cancelled", "unknown"):
        return PartResult(ReplyOutcome(value))
    return PartResult(ReplyOutcome.FAILED, value)


@pytest.mark.parametrize(
    ("results", "agent_code", "action", "notice_key", "expected"),
    [
        (["accepted"], None, RUN, None, ("replied", None)),
        (["accepted", "accepted", "accepted"], None, RUN, None, ("replied", None)),
        (["accepted"], "AGENT_ERROR", RUN, None, ("failed", "AGENT_ERROR")),
        (
            ["accepted"],
            "STEP_LIMIT_REACHED",
            RUN,
            None,
            ("failed", "STEP_LIMIT_REACHED"),
        ),
        (["accepted"], None, NOTICE, "empty_message", ("replied", None)),
        (["accepted"], None, NOTICE, "attachments_only", ("replied", None)),
        (["accepted"], None, NOTICE, "busy", ("discarded", None)),
        (["accepted"], None, NOTICE, "rate_limited", ("discarded", None)),
        (["accepted", "cancelled"], None, RUN, None, ("cancelled", None)),
        (["cancelled", "unknown"], None, RUN, None, ("cancelled", None)),
        (["accepted", "unknown"], None, RUN, None, ("unknown", "TIMEOUT_AFTER_SEND")),
        (
            ["unknown", "CREDENTIALS_REJECTED"],
            None,
            RUN,
            None,
            ("unknown", "TIMEOUT_AFTER_SEND"),
        ),
        (["CREDENTIALS_REJECTED"], None, RUN, None, ("failed", "CREDENTIALS_REJECTED")),
        (
            ["accepted", "CONVERSATION_NOT_FOUND"],
            None,
            RUN,
            None,
            ("failed", "CONVERSATION_NOT_FOUND"),
        ),
        (
            ["REPLY_ENDPOINT_REJECTED", "CONVERSATION_NOT_FOUND"],
            None,
            RUN,
            None,
            ("failed", "REPLY_ENDPOINT_REJECTED"),
        ),
        (["PROVIDER_REJECTED"], None, NOTICE, "busy", ("failed", "PROVIDER_REJECTED")),
        ([], None, RUN, None, ("cancelled", None)),
        ([], "CONFIG_INVALID", RUN, None, ("failed", "CONFIG_INVALID")),
    ],
)
def test_final_status_for_table(results, agent_code, action, notice_key, expected):
    begin = BeginOutcome(action, notice_key)
    turn = None if action is NOTICE else AgentTurnResult(len(results), agent_code)
    assert (
        turn_processor.final_status_for([_part(r) for r in results], begin, turn)
        == expected
    )


def test_every_result_is_a_terminal_status():
    for result in (["accepted"], ["cancelled"], ["unknown"], ["X"], []):
        status, _ = turn_processor.final_status_for(
            [_part(r) for r in result],
            BeginOutcome(RUN),
            AgentTurnResult(len(result)),
        )
        assert status in states.TERMINAL
