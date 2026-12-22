"""Unit tests for AgentMetricsCollector using real LangChain runs (fake chat models).

Checks what the collector attributes to the agent itself: its direct LLM calls
and tool calls — never the calls a sub-agent makes inside an AGENT tool.
"""
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from services.agent_metrics_collector import (
    METRICS_SUB_AGENT_ID_KEY,
    METRICS_TOOL_TYPE_KEY,
    AgentMetricsCollector,
)


def _llm(inp: int, out: int, model: str) -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=iter([AIMessage(
        content="ok",
        usage_metadata={"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out},
        response_metadata={"model_name": model},
    )]))


def _tool(name, coroutine, tool_type=None, **metadata):
    if tool_type:
        metadata[METRICS_TOOL_TYPE_KEY] = tool_type
    return StructuredTool.from_function(coroutine=coroutine, name=name, description=name, metadata=metadata or None)


@pytest.mark.asyncio
async def test_counts_direct_llm_calls_and_sums_usage():
    collector = AgentMetricsCollector()
    config = {"callbacks": [collector]}

    await _llm(100, 20, "gpt-5-mini").ainvoke("a", config=config)
    await _llm(50, 10, "gpt-5-mini").ainvoke("b", config=config)

    assert collector.llm_calls == 2
    assert collector.token_usage() == (150, 30, 180)
    assert collector.model_name == "gpt-5-mini"


@pytest.mark.asyncio
async def test_records_tool_type_duration_and_errors():
    collector = AgentMetricsCollector()
    config = {"callbacks": [collector]}

    async def search(q: str) -> str:
        return "docs"

    async def broken(q: str) -> str:
        raise RuntimeError("mcp server down")

    await _tool("retrieve", search, "RETRIEVER").ainvoke({"q": "x"}, config=config)
    with pytest.raises(RuntimeError):
        await _tool("remote_lookup", broken, "MCP").ainvoke({"q": "x"}, config=config)
    await _tool("untagged_helper", search).ainvoke({"q": "x"}, config=config)

    calls = {c["tool_name"]: c for c in collector.tool_calls}
    assert calls["retrieve"]["tool_type"] == "RETRIEVER"
    assert calls["retrieve"]["status"] == "SUCCESS"
    assert calls["retrieve"]["duration_ms"] >= 0
    assert calls["remote_lookup"]["status"] == "ERROR"
    assert "mcp server down" in calls["remote_lookup"]["error_message"]
    assert calls["untagged_helper"]["tool_type"] == "BUILTIN"


@pytest.mark.asyncio
async def test_excludes_calls_made_inside_a_sub_agent():
    collector = AgentMetricsCollector()
    config = {"callbacks": [collector]}
    inner_llm = _llm(1000, 1000, "sub-model")

    async def inner(q: str) -> str:
        return "inner"

    inner_tool = _tool("inner_tool", inner, "BUILTIN")

    async def sub_agent(q: str) -> str:
        # Like IACTTool: nested runs are invoked without passing config.
        await inner_llm.ainvoke(q)
        await inner_tool.ainvoke({"q": q})
        return "sub-agent answer"

    await _llm(10, 5, "root-model").ainvoke("root", config=config)
    await _tool("helper_agent", sub_agent, "AGENT", **{METRICS_SUB_AGENT_ID_KEY: 42}).ainvoke(
        {"q": "delegate"}, config=config
    )

    assert collector.llm_calls == 1
    assert collector.token_usage() == (10, 5, 15)
    assert collector.model_name == "root-model"
    assert [c["tool_name"] for c in collector.tool_calls] == ["helper_agent"]
    assert collector.tool_calls[0]["sub_agent_id"] == 42


def test_no_usage_reported_yields_none():
    assert AgentMetricsCollector().token_usage() == (None, None, None)


# ── tool policy decisions (mattin.tool_policy custom events) ──────────────────

_MARKER = "SECRET-ARG-MARKER-123"


def _policy_event(outcome, *, call_id="call_1", name="web_search", reason="not_allowed", tool_type="BUILTIN", **extra):
    return {"tool_call_id": call_id, "tool_name": name, "tool_type": tool_type, "sub_agent_id": None,
            "outcome": outcome, "reason": reason, **extra}


def test_denied_event_records_denied_row_with_reason():
    from uuid import uuid4

    collector = AgentMetricsCollector()
    collector.on_custom_event("mattin.tool_policy", _policy_event("denied", reason="constraint_violation"),
                              run_id=uuid4())

    assert len(collector.tool_calls) == 1
    row = collector.tool_calls[0]
    assert row["status"] == "DENIED"
    assert row["policy_reason"] == "constraint_violation"
    assert row["policy_would_deny"] is False
    assert row["error_message"] is None and row["duration_ms"] == 0


def test_invalid_arguments_event_records_error_row():
    from uuid import uuid4

    collector = AgentMetricsCollector()
    collector.on_custom_event("mattin.tool_policy", _policy_event("invalid_arguments", reason="invalid_arguments"),
                              run_id=uuid4())

    row = collector.tool_calls[0]
    assert (row["status"], row["error_message"], row["policy_reason"]) == ("ERROR", "Invalid arguments",
                                                                           "invalid_arguments")


def test_unrelated_or_unknown_events_are_ignored():
    from uuid import uuid4

    collector = AgentMetricsCollector()
    collector.on_custom_event("other.event", _policy_event("denied"), run_id=uuid4())
    collector.on_custom_event("mattin.tool_policy", _policy_event("something_else"), run_id=uuid4())
    collector.on_custom_event("mattin.tool_policy", None, run_id=uuid4())
    assert collector.tool_calls == []


def test_tool_name_truncated_and_cap_respected():
    from uuid import uuid4

    from services.agent_metrics_collector import MAX_TOOL_CALLS

    collector = AgentMetricsCollector()
    collector.on_custom_event("mattin.tool_policy", _policy_event("denied", name="x" * 400), run_id=uuid4())
    assert len(collector.tool_calls[0]["tool_name"]) == 255
    for _ in range(MAX_TOOL_CALLS + 5):
        collector.on_custom_event("mattin.tool_policy", _policy_event("denied"), run_id=uuid4())
    assert len(collector.tool_calls) == MAX_TOOL_CALLS


def test_nested_decision_is_ignored():
    from uuid import uuid4

    collector = AgentMetricsCollector()
    agent_run, inner_chain = uuid4(), uuid4()
    collector.on_tool_start({"name": "helper"}, "", run_id=agent_run, metadata={METRICS_TOOL_TYPE_KEY: "AGENT"})
    collector.on_chain_start({}, {}, run_id=inner_chain, parent_run_id=agent_run)

    collector.on_custom_event("mattin.tool_policy", _policy_event("denied"), run_id=inner_chain)
    collector.on_custom_event("mattin.tool_policy", _policy_event("denied"), run_id=agent_run)

    assert collector.tool_calls == []


@pytest.mark.asyncio
async def test_execution_failure_stays_error_not_denied():
    collector = AgentMetricsCollector()

    async def broken(q: str) -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _tool("flaky", broken).ainvoke({"q": "x"}, config={"callbacks": [collector]})

    assert collector.tool_calls[0]["status"] == "ERROR"
    assert collector.tool_calls[0]["policy_reason"] is None
    assert collector.tool_calls[0]["policy_would_deny"] is False


@pytest.mark.asyncio
async def test_would_deny_flags_the_real_execution_row():
    from uuid import uuid4

    collector = AgentMetricsCollector()

    async def search(q: str) -> str:
        return "docs"

    collector.on_custom_event("mattin.tool_policy", _policy_event("would_deny", call_id="call_9", name="search",
                                                                  reason="constraint_violation"), run_id=uuid4())
    assert collector.tool_calls == []  # nothing recorded until the tool really runs

    await _tool("search", search).ainvoke(
        {"type": "tool_call", "name": "search", "args": {"q": _MARKER}, "id": "call_9"},
        config={"callbacks": [collector]})

    assert len(collector.tool_calls) == 1
    row = collector.tool_calls[0]
    assert row["status"] == "SUCCESS"
    assert row["policy_would_deny"] is True
    assert row["policy_reason"] == "constraint_violation"
    assert collector._would_deny == {}


@pytest.mark.asyncio
async def test_evaluation_error_in_observe_counts_as_would_deny():
    from uuid import uuid4

    collector = AgentMetricsCollector()

    async def search(q: str) -> str:
        return "docs"

    collector.on_custom_event("mattin.tool_policy", _policy_event("evaluation_error", call_id="c1", name="search",
                                                                  reason="evaluation_error"), run_id=uuid4())
    await _tool("search", search).ainvoke(
        {"type": "tool_call", "name": "search", "args": {"q": "x"}, "id": "c1"}, config={"callbacks": [collector]})

    assert collector.tool_calls[0]["policy_would_deny"] is True
    assert collector.tool_calls[0]["policy_reason"] == "evaluation_error"


def test_would_deny_without_reason_is_stored_as_none_not_evaluation_error():
    from uuid import uuid4

    collector = AgentMetricsCollector()
    collector.on_custom_event("mattin.tool_policy", _policy_event("would_deny", call_id="c1", reason=None),
                              run_id=uuid4())
    collector.on_custom_event("mattin.tool_policy", _policy_event("evaluation_error", call_id="c2", reason=None),
                              run_id=uuid4())

    assert collector._would_deny == {"c1": None, "c2": "evaluation_error"}


def test_would_deny_cap_is_enforced_and_logged_once(monkeypatch):
    from uuid import uuid4

    from services import agent_metrics_collector as amc

    messages = []
    monkeypatch.setattr(amc.logger, "debug", lambda msg, *a, **k: messages.append(msg % a))
    collector = AgentMetricsCollector()
    for i in range(amc._MAX_PENDING_WOULD_DENY + 5):
        collector.on_custom_event("mattin.tool_policy", _policy_event("would_deny", call_id=f"c{i}"),
                                  run_id=uuid4())

    assert len(collector._would_deny) == amc._MAX_PENDING_WOULD_DENY
    assert len(messages) == 1 and "cap" in messages[0]


@pytest.mark.asyncio
async def test_policy_rows_never_contain_argument_values():
    from uuid import uuid4

    collector = AgentMetricsCollector()

    async def search(q: str) -> str:
        return "docs"

    collector.on_custom_event("mattin.tool_policy", _policy_event("denied"), run_id=uuid4())
    collector.on_custom_event("mattin.tool_policy", _policy_event("would_deny", call_id="c2", name="search"),
                              run_id=uuid4())
    await _tool("search", search).ainvoke(
        {"type": "tool_call", "name": "search", "args": {"q": _MARKER}, "id": "c2"},
        config={"callbacks": [collector]})

    assert _MARKER not in repr(collector.tool_calls)
