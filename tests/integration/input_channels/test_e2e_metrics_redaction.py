"""A failed channel turn stores no user text in the metrics tables (fix of the step_021 review, MEDIUM).

The real failure path (``AgentExecutionService._execute_agent_async`` with a chain that raises) and the real
``record_agent_execution`` / ``persist_metrics_payload`` write ``agent_execution_event`` and ``agent_tool_call`` rows
in PostgreSQL; ``GET /internal/apps/{app}/agents/{agent}/metrics/errors`` is what editors read. A parser, validation
or tool error that echoes the Teams user's text must reach none of them. Control: a caller that is not redacted (the
public API) DOES store the same text, so the scan can see it.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from db.database import SessionLocal
from models.agent_execution_event import AgentExecutionEvent
from models.agent_tool_call import AgentToolCall
from services import agent_metrics_recorder as recorder
from services.agent_execution_service import AgentExecutionService
from sqlalchemy import select

from tests.integration.input_channels.e2e_support import (
    columns_of,
    needles_in,
    needles_in_text,
    owner_headers_of,
    remove_collaborators,
    unique,
    variants,
)

pytestmark = pytest.mark.integration


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)  # the columns are naive UTC


@pytest.fixture
def world(hook):
    headers = owner_headers_of(hook)
    yield SimpleNamespace(hook=hook, headers=headers)
    s = SessionLocal()
    try:
        s.query(AgentToolCall).filter(
            AgentToolCall.event_id.in_(
                select(AgentExecutionEvent.event_id).where(AgentExecutionEvent.agent_id == hook.ids["agent"])
            )
        ).delete(synchronize_session=False)
        s.query(AgentExecutionEvent).filter(AgentExecutionEvent.agent_id == hook.ids["agent"]).delete()
        s.commit()
    finally:
        s.close()
    remove_collaborators(hook.ids["app"])


def _fake_agent(app_id: int, agent_id: int) -> MagicMock:
    agent = MagicMock()
    agent.agent_id, agent.app_id, agent.name, agent.type = agent_id, app_id, "agent", "agent"
    agent.has_memory, agent.silo_id, agent.output_parser_id = False, None, None
    agent.ai_service, agent.ai_service_id, agent.is_frozen, agent.request_count = None, None, False, 0
    agent.app = MagicMock()
    agent.app.langsmith_api_key = None
    return agent


async def _failing_turn(hook, user_context: dict, needle: str) -> None:
    chain = MagicMock()
    chain.ainvoke = AsyncMock(side_effect=ValueError(f"parser echoed {needle}"))
    with patch("tools.agentTools.create_agent", new=AsyncMock(return_value=(chain, None))), patch(
        "tools.agentTools.prepare_agent_config", return_value={"configurable": {}}
    ), patch("tools.agentTools.build_human_message", return_value=MagicMock()):
        svc = AgentExecutionService.__new__(AgentExecutionService)
        with pytest.raises(ValueError):
            await svc._execute_agent_async(
                fresh_agent=_fake_agent(hook.ids["app"], hook.ids["agent"]),
                message="hello",
                user_context=user_context,
            )
    await asyncio.gather(*list(recorder._pending_writes))  # the real background write, to PostgreSQL


async def _tool_failure(hook, user_context: dict, needle: str) -> None:
    collector = SimpleNamespace(
        llm_calls=0,
        tool_calls=[
            {
                "tool_name": "lookup",
                "tool_type": "MCP",
                "status": "ERROR",
                "error_message": f"tool echoed {needle}",
                "started_at": _now().isoformat(),
            }
        ],
    )
    import uuid

    recorder.record_agent_execution(
        event_id=str(uuid.uuid4()),
        fresh_agent=_fake_agent(hook.ids["app"], hook.ids["agent"]),
        user_context=user_context,
        started_at=_now(),
        finished_at=_now(),
        duration_ms=1,
        status="ERROR",
        error_code="ToolException",
        error_message="tool failed",
        result=None,
        image_files=[],
        message="hello",
        collector=collector,
    )
    await asyncio.gather(*list(recorder._pending_writes))


def _stored(hook) -> list[dict]:
    s = SessionLocal()
    try:
        events = list(s.execute(select(AgentExecutionEvent).where(AgentExecutionEvent.agent_id == hook.ids["agent"])).scalars())
        ids = [e.event_id for e in events]
        calls = list(s.execute(select(AgentToolCall).where(AgentToolCall.event_id.in_(ids))).scalars()) if ids else []
        return [columns_of(o) for o in (*events, *calls)]
    finally:
        s.close()


def _errors_api(world) -> str:
    hook = world.hook
    response = hook.client.get(
        f"/internal/apps/{hook.ids['app']}/agents/{hook.ids['agent']}/metrics/errors?range=7d", headers=world.headers
    )
    assert response.status_code == 200
    return response.text


@pytest.mark.parametrize(
    ("caller", "stored"),
    [("INPUT_CHANNEL", False), ("PUBLIC_API", True)],  # the second is the control: not redacted, so it is visible
)
@pytest.mark.asyncio
async def test_failed_turn_text_reaches_the_metrics_tables_only_for_callers_that_are_not_redacted(
    world, caller, stored
):
    hook = world.hook
    needle = unique("metrics-needle")
    context = {"caller_type_override": caller, "user_id": f"input_channel_{hook.channel_id}"}
    await _failing_turn(hook, context, needle)
    await _tool_failure(hook, context, needle)
    rows = _stored(hook)
    assert len(rows) == 3  # two events and one tool call row: the scan reads real rows
    found = needles_in(rows, variants(needle))
    api = needles_in_text(_errors_api(world), variants(needle))
    assert bool(found) is stored and bool(api) is stored
    events = [r for r in rows if "tool_name" not in r]
    tool_rows = [r for r in rows if "tool_name" in r]
    assert len(events) == 2 and len(tool_rows) == 1
    if not stored:
        assert {r["error_message"] for r in events} == {
            "ValueError (details withheld)",
            "ToolException (details withheld)",
        }
        assert tool_rows[0]["error_message"] == "Tool error (details withheld)"
        assert {r["caller_type"].value for r in events} == {"INPUT_CHANNEL"}
