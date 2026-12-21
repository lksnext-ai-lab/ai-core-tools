"""ToolPolicyError reason -> status / code / message, and the error_handlers pass-through."""
import logging

import pytest

from utils.error_handlers import handle_database_errors
from utils.tool_policy_errors import (
    TOOL_POLICY_ERROR_CODES,
    TOOL_POLICY_INVALID_CODE,
    TOOL_POLICY_INVALID_MESSAGE,
    TOOL_POLICY_UNAVAILABLE_CODE,
    TOOL_POLICY_UNAVAILABLE_MESSAGE,
    ToolPolicyError,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("reason", ["invalid_config", "duplicate_tool_name"])
def test_config_reasons_are_409_invalid(reason):
    exc = ToolPolicyError(agent_id=4, reason=reason)
    assert (exc.status_code, exc.error_code, exc.message) == (409, TOOL_POLICY_INVALID_CODE, TOOL_POLICY_INVALID_MESSAGE)


@pytest.mark.parametrize("reason", ["engine_unavailable", "mint_failed"])
def test_engine_reasons_are_503_unavailable(reason):
    exc = ToolPolicyError(agent_id=4, reason=reason)
    assert (exc.status_code, exc.error_code, exc.message) == (
        503, TOOL_POLICY_UNAVAILABLE_CODE, TOOL_POLICY_UNAVAILABLE_MESSAGE,
    )
    assert exc.reason == reason and exc.agent_id == 4
    assert "4" not in exc.message and reason not in exc.message


def test_error_code_set():
    assert TOOL_POLICY_ERROR_CODES == {"TOOL_POLICY_INVALID", "TOOL_POLICY_UNAVAILABLE"}


def test_error_handlers_decorator_does_not_log_it(caplog):
    @handle_database_errors("op")
    def boom():
        raise ToolPolicyError(reason="invalid_config")

    with caplog.at_level(logging.ERROR), pytest.raises(ToolPolicyError):
        boom()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_error_kind_vocabulary_and_retry_after_constant():
    from utils.tool_policy_errors import TOOL_POLICY_RETRY_AFTER_S

    assert ToolPolicyError(reason="invalid_config").error_kind == "tool_policy_invalid"
    assert ToolPolicyError(reason="mint_failed").error_kind == "tool_policy_unavailable"
    assert TOOL_POLICY_RETRY_AFTER_S == 30
