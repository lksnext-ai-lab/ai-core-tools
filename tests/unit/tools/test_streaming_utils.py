"""Unit tests for streaming_utils — focuses on the chunk-mapping logic.

The critical regression these tests guard against is the SummarizationMiddleware
leak: middleware-internal LLM calls tag their config with
``{"metadata": {"lc_source": "summarization"}}``, and the streaming layer must
suppress those chunks so the summary text never reaches the SSE token stream.
"""

from unittest.mock import MagicMock

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from tools.streaming_utils import (
    SSE_THINKING,
    SSE_TOKEN,
    SSE_TOOL_END,
    SSE_TOOL_START,
    _map_messages_chunk,
    map_stream_event,
)


def _ai_chunk(content: str) -> AIMessageChunk:
    return AIMessageChunk(content=content)


class TestMapMessagesChunk:
    def test_emits_token_for_plain_ai_chunk(self):
        chunk = (_ai_chunk("hello"), {"langgraph_node": "agent"})

        result = _map_messages_chunk(chunk)

        assert result == [{"type": SSE_TOKEN, "data": {"content": "hello"}}]

    def test_drops_summarization_chunk_top_level_metadata(self):
        # SummarizationMiddleware tags its model.ainvoke() with
        # config={"metadata": {"lc_source": "summarization"}}; LangGraph may
        # surface the value at the top level of the metadata dict.
        chunk = (
            _ai_chunk("## SESSION INTENT\nThe user is asking..."),
            {"langgraph_node": "agent", "lc_source": "summarization"},
        )

        assert _map_messages_chunk(chunk) is None

    def test_drops_summarization_chunk_nested_metadata(self):
        # LangGraph also surfaces config metadata under a nested "metadata" key.
        chunk = (
            _ai_chunk("## SUMMARY\n..."),
            {
                "langgraph_node": "agent",
                "metadata": {"lc_source": "summarization"},
            },
        )

        assert _map_messages_chunk(chunk) is None

    def test_drops_llm_pii_detector_chunk(self):
        # LLMPIIMiddleware tags its detector model.ainvoke() with
        # config={"metadata": {"lc_source": "pii"}}; the raw structured-output
        # JSON must never reach the SSE token stream shown to the user.
        chunk = (
            _ai_chunk('{"findings":[{"type":"last name","value":"Martinez"}]}'),
            {"langgraph_node": "agent", "lc_source": "pii"},
        )

        assert _map_messages_chunk(chunk) is None

    def test_unknown_lc_source_is_not_dropped(self):
        # Only known internal sources are filtered; unknown values pass through
        # so that a future, unrelated `lc_source` does not silently break the stream.
        chunk = (
            _ai_chunk("regular reply"),
            {"langgraph_node": "agent", "lc_source": "user_facing_thing"},
        )

        result = _map_messages_chunk(chunk)

        assert result == [{"type": SSE_TOKEN, "data": {"content": "regular reply"}}]

    def test_skips_tool_message(self):
        msg = ToolMessage(content="result", tool_call_id="abc")
        chunk = (msg, {"langgraph_node": "tools"})

        assert _map_messages_chunk(chunk) is None

    def test_skips_human_message(self):
        msg = HumanMessage(content="hi")
        chunk = (msg, {"langgraph_node": "agent"})

        assert _map_messages_chunk(chunk) is None

    def test_skips_pure_tool_call_chunk(self):
        ai = MagicMock()
        ai.__class__.__name__ = "AIMessageChunk"
        ai.tool_calls = [{"name": "search", "id": "1", "args": {}}]
        ai.content = ""

        # Patch isinstance check by routing through the public dispatcher.
        # Direct unit on _map_messages_chunk uses type().__name__, so a real
        # AIMessageChunk wrapper is more faithful here.
        chunk_obj = AIMessageChunk(
            content="",
            tool_call_chunks=[{"name": "search", "id": "1", "args": "{}", "index": 0}],
        )
        chunk = (chunk_obj, {"langgraph_node": "agent"})

        assert _map_messages_chunk(chunk) is None

    def test_skips_empty_content(self):
        chunk = (_ai_chunk(""), {"langgraph_node": "agent"})

        assert _map_messages_chunk(chunk) is None

    def test_handles_malformed_chunk(self):
        assert _map_messages_chunk("not a tuple") is None
        assert _map_messages_chunk((_ai_chunk("x"),)) is None

    def test_handles_missing_metadata(self):
        # If metadata is None or non-dict, the filter must still pass through
        # legitimate tokens rather than crashing.
        chunk = (_ai_chunk("ok"), None)

        result = _map_messages_chunk(chunk)

        assert result == [{"type": SSE_TOKEN, "data": {"content": "ok"}}]


class TestMapStreamEventDispatcher:
    def test_messages_mode_routes_to_messages_handler(self):
        chunk = (_ai_chunk("hi"), {"langgraph_node": "agent"})

        events = map_stream_event("messages", chunk)

        assert events == [{"type": SSE_TOKEN, "data": {"content": "hi"}}]

    def test_messages_mode_drops_summarization(self):
        chunk = (
            _ai_chunk("## SESSION INTENT\nleak"),
            {"metadata": {"lc_source": "summarization"}},
        )

        assert map_stream_event("messages", chunk) is None
from backend.tools.streaming_utils import SSE_CODE_OUTPUT, SSE_TOOL_START, map_stream_event


def test_code_output_custom_event_preserves_stream():
    events = map_stream_event(
        "custom",
        {"type": "code_output", "stream": "stderr", "line": "warn\n"},
    )

    assert events == [
        {
            "type": SSE_CODE_OUTPUT,
            "data": {"line": "warn\n", "stream": "stderr"},
        }
    ]


def test_code_output_custom_event_defaults_unknown_stream_to_stdout():
    events = map_stream_event(
        "custom",
        {"type": "code_output", "stream": "invalid", "line": "hello\n"},
    )

    assert events == [
        {
            "type": SSE_CODE_OUTPUT,
            "data": {"line": "hello\n", "stream": "stdout"},
        }
    ]


def test_code_output_custom_event_preserves_tool_name():
    events = map_stream_event(
        "custom",
        {
            "type": "code_output",
            "tool_name": "python_repl",
            "stream": "stdout",
            "line": "hello\n",
        },
    )

    assert events == [
        {
            "type": SSE_CODE_OUTPUT,
            "data": {
                "tool_name": "python_repl",
                "line": "hello\n",
                "stream": "stdout",
            },
        }
    ]


def test_custom_tool_event_is_forwarded():
    events = map_stream_event(
        "custom",
        {
            "type": "tool_start",
            "data": {
                "tool_name": "python_repl",
                "tool_call_id": "subagent:call-1",
                "subagent_name": "Research Agent",
            },
        },
    )

    assert events == [
        {
            "type": SSE_TOOL_START,
            "data": {
                "tool_name": "python_repl",
                "tool_call_id": "subagent:call-1",
                "subagent_name": "Research Agent",
            },
        }
    ]


def test_code_output_custom_event_preserves_subagent_context():
    events = map_stream_event(
        "custom",
        {
            "type": "code_output",
            "tool_name": "python_repl",
            "parent_tool_name": "Research_Agent",
            "subagent_name": "Research Agent",
            "subagent_id": 42,
            "stream": "stdout",
            "line": "hello\n",
        },
    )

    assert events == [
        {
            "type": SSE_CODE_OUTPUT,
            "data": {
                "tool_name": "python_repl",
                "parent_tool_name": "Research_Agent",
                "subagent_name": "Research Agent",
                "subagent_id": 42,
                "line": "hello\n",
                "stream": "stdout",
            },
        }
    ]


class TestMapUpdatesChunkHumanApproval:
    _TOOL_CALL = {"name": "search_docs", "args": {"q": "S3"}, "id": "call_1", "type": "tool_call"}

    def _hitl_update(self, *messages, edited=None):
        delta = {"messages": list(messages), "hitl_edited_tool_calls": edited or {}}
        return {"HumanInTheLoopMiddleware.after_model": delta}

    def test_model_node_announces_tool_calls(self):
        events = map_stream_event("updates", {"model": {"messages": [AIMessage(content="", tool_calls=[self._TOOL_CALL])]}})

        assert [e["type"] for e in events] == [SSE_TOOL_START, SSE_THINKING]

    def test_rejection_ends_the_tool_as_rejected_without_restarting_it(self):
        rejection = ToolMessage(content="User rejected the tool call", name="search_docs", tool_call_id="call_1", status="error")

        events = map_stream_event("updates", self._hitl_update(AIMessage(content="", tool_calls=[self._TOOL_CALL]), rejection))

        assert events == [{
            "type": SSE_TOOL_END,
            "data": {
                "tool_name": "search_docs",
                "tool_call_id": "call_1",
                "tool_output": "User rejected the tool call",
                "outcome": "rejected",
            },
        }]

    def test_approval_announces_the_call_that_will_run(self):
        events = map_stream_event("updates", self._hitl_update(AIMessage(content="", tool_calls=[self._TOOL_CALL])))

        assert [e["type"] for e in events] == [SSE_TOOL_START, SSE_THINKING]
        assert events[0]["data"]["tool_call_id"] == "call_1"

    def test_other_middleware_nodes_do_not_reannounce_tool_calls(self):
        update = {"PIIMiddleware[email].after_model": {"messages": [AIMessage(content="", tool_calls=[self._TOOL_CALL])]}}

        assert map_stream_event("updates", update) is None

    def test_edit_reannounces_the_tool_with_the_edited_args(self):
        edited = {"call_1": {"name": "search_docs", "args": {"q": "EBS"}}}

        events = map_stream_event("updates", self._hitl_update(AIMessage(content="", tool_calls=[self._TOOL_CALL]), edited=edited))

        assert events == [{
            "type": SSE_TOOL_START,
            "data": {
                "tool_name": "search_docs",
                "tool_call_id": "call_1",
                "args": {"q": "EBS"},
                "tool_input": '{"q": "EBS"}',
                "edited": True,
            },
        }]

    def test_executed_tool_result_has_no_outcome(self):
        result = ToolMessage(content="ok", name="search_docs", tool_call_id="call_1")

        events = map_stream_event("updates", {"tools": {"messages": [result]}})

        assert events == [{
            "type": SSE_TOOL_END,
            "data": {"tool_name": "search_docs", "tool_call_id": "call_1", "tool_output": "ok"},
        }]


# ---------------------------------------------------------------------------
# tool_denied (step_010)
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from tools.streaming_utils import (  # noqa: E402
    SSE_TOOL_DENIED,
    redact_tool_denied_for_public,
    sanitize_tool_denied,
)

_MARK = "VALUE-MARKER-7f3a"


def _denied_payload(**over):
    data = {
        "tool_call_id": "c1", "tool": "search_x_1", "ref": "abcd1234", "code": "constraint_violation",
        "field": "k", "mode": "enforce", "enforced": True,
    }
    data.update(over)
    return data


def test_custom_tool_denied_keeps_only_whitelisted_keys():
    chunk = {"type": "tool_denied", "data": _denied_payload(extra=_MARK, args={"k": _MARK}), "tool_call": {"args": {"k": _MARK}}}
    events = map_stream_event("custom", chunk)
    assert events == [{"type": SSE_TOOL_DENIED, "data": _denied_payload()}]
    assert _MARK not in str(events)


def test_tool_denied_types_are_checked_and_truncated():
    out = sanitize_tool_denied(_denied_payload(field="f" * 1000, enforced="yes", subagent_id="3", ref=5))
    assert len(out["field"]) == 255
    assert "enforced" not in out and "subagent_id" not in out and "ref" not in out
    assert sanitize_tool_denied("junk") == {}


def test_tool_denied_subagent_keys_pass():
    out = sanitize_tool_denied(_denied_payload(
        parent_tool_name="agent_x", subagent_name="X", subagent_id=7, raw_tool_call_id="r1"))
    assert out["subagent_id"] == 7 and out["raw_tool_call_id"] == "r1" and out["parent_tool_name"] == "agent_x"


def test_tool_end_denied_outcome():
    msg = ToolMessage(content="Tool call not authorized by policy (ref: abcd1234)", tool_call_id="c1", name="t",
                      status="error", response_metadata={"mattin_tool_policy": {"outcome": "denied", "ref": "abcd1234"}})
    events = map_stream_event("updates", {"tools": {"messages": [msg]}})
    assert events[0]["type"] == SSE_TOOL_END
    assert events[0]["data"]["outcome"] == "denied"


def test_tool_end_plain_has_no_outcome():
    msg = ToolMessage(content="ok", tool_call_id="c1", name="t")
    events = map_stream_event("updates", {"tools": {"messages": [msg]}})
    assert "outcome" not in events[0]["data"]


def test_redact_public_enforced_reduced():
    out = redact_tool_denied_for_public("tool_denied", _denied_payload(field="k", code="x"))
    assert out == {"tool_call_id": "c1", "tool": "search_x_1", "ref": "abcd1234"}


def test_redact_public_observe_dropped():
    assert redact_tool_denied_for_public("tool_denied", _denied_payload(mode="observe", enforced=False)) is None
    assert redact_tool_denied_for_public("tool_denied", _denied_payload(enforced=False)) is None
    assert redact_tool_denied_for_public("tool_denied", {"tool": "t"}) is None


def test_redact_passes_other_types_through():
    assert redact_tool_denied_for_public("tool_end", {"a": 1}) == {"a": 1}


def test_member_channels_are_internal_only():
    from models.hitl_approval import ApprovalChannel
    from services.agent_streaming_service import _MEMBER_POLICY_CHANNELS

    assert _MEMBER_POLICY_CHANNELS == {ApprovalChannel.PLAYGROUND, ApprovalChannel.INTERNAL_CHAT}


def test_schema_accepts_tool_denied():
    from schemas.streaming_schemas import StreamEventSchema

    assert StreamEventSchema(type="tool_denied", data={}).type == "tool_denied"


def test_iact_tool_forwards_tool_denied_with_prefixing():
    from tools.agentTools import IACTTool

    sent = []
    fake = SimpleNamespace(name="agent_x", agent=SimpleNamespace(name="X", agent_id=7))
    IACTTool._emit_subagent_stream_event(fake, sent.append, {"type": "tool_denied", "data": _denied_payload()})
    assert len(sent) == 1
    ev = sent[0]
    assert ev["type"] == "tool_denied"
    assert ev["data"]["parent_tool_name"] == "agent_x"
    assert ev["data"]["subagent_name"] == "X" and ev["data"]["subagent_id"] == 7
    assert ev["data"]["raw_tool_call_id"] == "c1"
    assert ev["data"]["tool_call_id"] == "agent_x:7:c1"
    # and it survives the custom-chunk mapper with the sub-agent keys
    mapped = map_stream_event("custom", ev)[0]["data"]
    assert mapped["subagent_id"] == 7 and mapped["raw_tool_call_id"] == "c1"


def test_custom_tool_denied_without_id_or_tool_emits_nothing():
    assert map_stream_event("custom", {"type": "tool_denied", "data": {"ref": "r"}}) is None
    assert map_stream_event("custom", {"type": "tool_denied", "data": {"tool": "t"}}) is None
    assert map_stream_event("custom", {"type": "tool_denied", "data": "junk"}) is None


def test_sanitize_strips_control_and_bidi_chars():
    out = sanitize_tool_denied(_denied_payload(field="a\x00b\nc\u202ed\u2067e\x7f"))
    assert out["field"] == "abcde"


def test_tool_denied_policy_message_overrides_hitl_rejected_in_middleware_node():
    msg = ToolMessage(content="x", tool_call_id="c1", name="t", status="error",
                      response_metadata={"mattin_tool_policy": {"outcome": "denied", "ref": "r"}})
    events = map_stream_event("updates", {"Mw.after_model": {"messages": [msg]}})
    assert events[0]["data"]["outcome"] == "denied"
    plain = ToolMessage(content="x", tool_call_id="c1", name="t", status="error")
    events = map_stream_event("updates", {"Mw.after_model": {"messages": [plain]}})
    assert events[0]["data"]["outcome"] == "rejected"
