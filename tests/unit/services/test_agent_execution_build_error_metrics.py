"""Non-stream path: an expected build-time error records one ERROR metrics row, exactly once."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.agent_execution_service import AgentExecutionService
from utils.service_lifecycle import ServiceRetiredError
from utils.tool_policy_errors import ToolPolicyError

pytestmark = pytest.mark.unit


def _agent() -> MagicMock:
    agent = MagicMock()
    agent.agent_id, agent.app_id, agent.has_memory = 1, 1, False
    agent.app.langsmith_api_key = None
    return agent


@pytest.mark.asyncio
async def test_build_time_tool_policy_error_is_recorded_once():
    exc = ToolPolicyError(agent_id=1, reason="engine_unavailable")
    with pytest.raises(ToolPolicyError):
        await _run_and_raise(AsyncMock(side_effect=exc), expect=exc)


async def _run_and_raise(create_agent, expect):
    svc = AgentExecutionService.__new__(AgentExecutionService)
    with (
        patch("tools.agentTools.create_agent", new=create_agent),
        patch("services.agent_execution_service.record_agent_execution") as record,
    ):
        try:
            await svc._execute_agent_async(fresh_agent=_agent(), message="hi", user_context={})
        finally:
            assert record.call_count == 1
            kwargs = record.call_args.kwargs
            assert kwargs["status"] == "ERROR"
            assert kwargs["error_code"] == expect.error_code
            assert kwargs["error_message"] == expect.message


@pytest.mark.asyncio
async def test_build_time_service_retired_is_recorded_once():
    service = SimpleNamespace(
        service_id=5, name="old", end_of_service_at=datetime.now(timezone.utc) - timedelta(days=1),
        deprecation_notice=None,
    )
    exc = ServiceRetiredError(service, "ai")
    with pytest.raises(ServiceRetiredError):
        await _run_and_raise(AsyncMock(side_effect=exc), expect=exc)


@pytest.mark.asyncio
async def test_error_inside_the_run_is_not_double_recorded():
    exc = ToolPolicyError(agent_id=1, reason="mint_failed")
    chain = MagicMock()
    chain.ainvoke = AsyncMock(side_effect=exc)
    svc = AgentExecutionService.__new__(AgentExecutionService)
    with (
        patch("tools.agentTools.create_agent", new=AsyncMock(return_value=(chain, None))),
        patch("tools.agentTools.prepare_agent_config", return_value={"configurable": {}}),
        patch("tools.agentTools.build_human_message", return_value=MagicMock()),
        patch("services.agent_execution_service.record_agent_execution") as record,
        pytest.raises(ToolPolicyError),
    ):
        await svc._execute_agent_async(fresh_agent=_agent(), message="hi", user_context={})
    assert record.call_count == 1
    assert record.call_args.kwargs["error_code"] == "TOOL_POLICY_UNAVAILABLE"
