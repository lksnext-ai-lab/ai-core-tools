"""Agent failure -> system message and code (AD-12, step_018)."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from langgraph.errors import GraphRecursionError
from services.hitl_approval_service import ApprovalNotSupportedError
from services.input_channels import error_codes
from services.input_channels.error_mapping import map_agent_failure
from services.input_channels.system_messages import SystemMessageKey as K
from utils.service_lifecycle import ServiceRetiredError

# ------------------------------------------------------------------ error mapping


def _http(status, detail="boom secret text"):
    return HTTPException(status_code=status, detail=detail)


def test_approval_pause_maps_to_approval_required():
    exc = _http(409, {"code": ApprovalNotSupportedError.code, "message": "x"})
    mapped = map_agent_failure(exc)
    assert (mapped.message_key, mapped.error_code) == (
        K.APPROVAL_REQUIRED,
        error_codes.APPROVAL_REQUIRED,
    )


def test_quota_429_maps_to_quota_exceeded():
    assert (
        map_agent_failure(
            _http(429, "Monthly system LLM quota exhausted (9/9)")
        ).error_code
        == "QUOTA_EXCEEDED"
    )


def test_service_retired_maps_to_service_retired():
    service = SimpleNamespace(
        service_id=1,
        name="svc",
        end_of_service_at=datetime(2026, 1, 1, tzinfo=UTC),
        deprecation_notice=None,
    )
    mapped = map_agent_failure(ServiceRetiredError(service, "ai"))
    assert (mapped.message_key, mapped.error_code) == (
        K.SERVICE_RETIRED,
        "SERVICE_RETIRED",
    )


def test_step_exhaustion_wrapped_in_http_500_is_found_through_the_context_chain():
    """Outside the App Chat the route raises HTTPException(500) inside ``except`` (GraphRecursionError is __context__)."""
    try:
        try:
            raise GraphRecursionError("Recursion limit of 50 reached")
        except GraphRecursionError:
            raise _http(500, "Agent execution failed: Recursion limit of 50 reached")
    except HTTPException as exc:
        assert exc.__cause__ is None and isinstance(
            exc.__context__, GraphRecursionError
        )
        mapped = map_agent_failure(exc)
    assert (mapped.message_key, mapped.error_code) == (
        K.STEP_LIMIT,
        "STEP_LIMIT_REACHED",
    )


def test_chat_step_limit_error_maps_too():
    from services.internal_chat.errors import ChatStepLimitError

    assert map_agent_failure(ChatStepLimitError()).error_code == "STEP_LIMIT_REACHED"


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError(),
        RuntimeError("secret"),
        _http(500, "Agent execution failed: secret"),
        ValueError(),
    ],
)
def test_anything_else_is_a_generic_agent_error(exc):
    mapped = map_agent_failure(exc)
    assert (mapped.message_key, mapped.error_code) == (K.AGENT_ERROR, "AGENT_ERROR")


def test_a_plain_500_is_not_taken_for_a_quota():
    assert map_agent_failure(_http(500)).error_code == "AGENT_ERROR"


# ------------------------------------------------------------------ error mapping: chain rules


def test_raise_from_none_hides_the_context():
    try:
        try:
            raise GraphRecursionError("limit")
        except GraphRecursionError:
            raise _http(500, "Agent execution failed") from None
    except HTTPException as exc:
        assert map_agent_failure(exc).error_code == "AGENT_ERROR"


def test_an_unrelated_429_in_the_chain_is_not_a_quota():
    try:
        try:
            raise _http(429, "tool said slow down")
        except HTTPException:
            raise RuntimeError("secret")
    except RuntimeError as exc:
        assert map_agent_failure(exc).error_code == "AGENT_ERROR"
    try:
        try:
            raise _http(429, "tool said slow down")
        except HTTPException:
            raise _http(500, "Agent execution failed")
    except HTTPException as exc:
        assert map_agent_failure(exc).error_code == "AGENT_ERROR"


def test_the_innermost_known_cause_wins_over_an_outer_one():
    service = SimpleNamespace(
        service_id=1,
        name="svc",
        end_of_service_at=datetime(2026, 1, 1, tzinfo=UTC),
        deprecation_notice=None,
    )
    try:
        try:
            raise ServiceRetiredError(service, "ai")
        except ServiceRetiredError:
            raise GraphRecursionError("wraps")
    except GraphRecursionError as exc:
        assert map_agent_failure(exc).error_code == "SERVICE_RETIRED"


def test_a_pending_approval_is_the_busy_message_with_its_own_code():
    from services.hitl_approval_service import ApprovalPendingError

    mapped = map_agent_failure(_http(409, ApprovalPendingError("blocked").to_dict()))
    assert (mapped.message_key, mapped.error_code) == (K.BUSY, "CONVERSATION_BUSY")
    assert "CONVERSATION_BUSY" in error_codes.ALL_ERROR_CODES
