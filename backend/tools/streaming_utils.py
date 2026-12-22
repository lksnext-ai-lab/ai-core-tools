"""
SSE (Server-Sent Events) utilities for streaming LangGraph agent responses.

Provides event type constants, formatting helpers, a typed event dataclass
(``AgentStreamEvent``), and a mapping function that translates raw LangGraph
astream chunks into our normalized SSE event dicts.

Usage example (the canonical streaming seam, ``AgentStreamingService.
stream_agent_events``):
    async for mode, chunk in agent_chain.astream(
        {"messages": messages},
        config=config,
        stream_mode=["messages", "updates", "custom"],
    ):
        events = map_stream_event(mode, chunk)
        if events:
            for event in events:
                yield AgentStreamEvent(event["type"], event["data"])

A thin SSE bridge then renders each ``AgentStreamEvent`` as
``format_sse_event(ev.type, ev.data)`` for HTTP/SSE clients.
"""

import json
import re
from dataclasses import dataclass
from typing import Any, Optional, TypedDict

from utils.logger import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Typed stream event (AD-5 streaming seam)
# ---------------------------------------------------------------------------


class DoneExtra(TypedDict):
    """``extra`` payload shape for a ``done`` :class:`AgentStreamEvent`."""

    structured: bool
    parsed_response: Any
    files_data: list
    conversation_id: Optional[int]


class ErrorExtra(TypedDict, total=False):
    """``extra`` payload shape for an ``error`` :class:`AgentStreamEvent`.

    ``error_kind`` is a stable, small, closed vocabulary a non-SSE consumer
    can switch on without string-matching ``error_code`` (which mirrors the
    raw exception class name or a specific internal code and is not meant to
    be exhaustive). ``status_code``/``detail`` are only present when
    ``error_kind == "http"``.
    """

    error_code: Optional[str]
    error_kind: str
    status_code: int
    detail: Optional[str]


@dataclass(frozen=True, slots=True)
class AgentStreamEvent:
    """A single typed event yielded by ``AgentStreamingService.stream_agent_events``.

    This is the canonical, non-SSE representation of one streamed agent
    update; a thin presentation-layer bridge renders each instance as a
    ``format_sse_event(ev.type, ev.data)`` string for HTTP/SSE clients, and
    other, non-SSE consumers can read this dataclass directly instead.

    Attributes:
        type: One of the ``SSE_*`` constants in this module (``metadata``,
            ``token``, ``thinking``, ``tool_start``, ``tool_end``,
            ``tool_denied``, ``code_output``, ``done``, ``error``).
        data: The exact payload that would be serialized under the SSE
            event's ``"data"`` key. Payload fields a consumer would also see
            over SSE always live here.
        extra: Side-channel data a non-SSE bridge needs but that is never
            serialized to SSE — see :class:`DoneExtra` and :class:`ErrorExtra`
            for the two shapes it takes. ``None`` for every intermediate
            event (``metadata``/``token``/``thinking``/``tool_start``/
            ``tool_end``/``code_output``).
    """

    type: str
    data: dict
    extra: DoneExtra | ErrorExtra | None = None


# ---------------------------------------------------------------------------
# SSE Event Type constants
# ---------------------------------------------------------------------------

#: A partial LLM text output token.
SSE_TOKEN: str = "token"

#: A tool invocation has started.
SSE_TOOL_START: str = "tool_start"

#: A tool invocation has finished.
SSE_TOOL_END: str = "tool_end"

#: A tool-authorization policy blocked (or, in observe mode, would block) a tool call.
SSE_TOOL_DENIED: str = "tool_denied"

#: A human-readable status message about what the agent is doing.
SSE_THINKING: str = "thinking"

#: Conversation / session metadata (e.g. conversation_id).
SSE_METADATA: str = "metadata"

#: A line of stdout emitted by the sandbox code interpreter in real time.
SSE_CODE_OUTPUT: str = "code_output"

#: An error occurred during streaming.
SSE_ERROR: str = "error"

#: The stream has completed.
SSE_DONE: str = "done"

#: A HumanInTheLoop interrupt is waiting for approval.
SSE_HITL_INTERRUPT: str = "hitl_interrupt"

#: Keys of a ``tool_denied`` payload that may reach a member's stream. Argument values never.
_TOOL_DENIED_STR_KEYS = (
    "tool_call_id", "tool", "ref", "code", "field", "mode",
    "parent_tool_name", "subagent_name", "raw_tool_call_id",
)
_TOOL_DENIED_MAX_STR = 255


_UNSAFE_CHARS = re.compile("[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def _clip(value: Any) -> str | None:
    if isinstance(value, str):
        return _UNSAFE_CHARS.sub("", value)[:_TOOL_DENIED_MAX_STR]
    return None


def sanitize_tool_denied(data: Any) -> dict:
    """Reduce a ``tool_denied`` payload to the whitelisted, type-checked keys.

    ``field`` is an argument *name*; no argument value is ever part of the result.
    """
    if not isinstance(data, dict):
        return {}
    out: dict = {}
    for key in _TOOL_DENIED_STR_KEYS:
        clipped = _clip(data.get(key))
        if clipped is not None:
            out[key] = clipped
    subagent_id = data.get("subagent_id")
    if isinstance(subagent_id, int) and not isinstance(subagent_id, bool):
        out["subagent_id"] = subagent_id
    if isinstance(data.get("enforced"), bool):
        out["enforced"] = data["enforced"]
    return out


def redact_tool_denied_for_public(event_type: str, data: Any) -> dict | None:
    """Reduce a ``tool_denied`` event for non-member channels (D-6).

    Observe-mode events (``mode == "observe"`` or ``enforced is False``) are dropped so that
    outsiders learn nothing about a policy that did not block anything; enforced ones keep only
    ``tool_call_id``, ``tool`` and ``ref``.

    Args:
        event_type: The event type; anything other than ``tool_denied`` is returned unchanged.
        data: The event payload.

    Returns:
        The payload to send, or ``None`` when the event must not be sent at all.
    """
    if event_type != SSE_TOOL_DENIED:
        return data
    clean = sanitize_tool_denied(data)
    if clean.get("mode") == "observe" or clean.get("enforced") is not True:
        return None
    return {k: clean[k] for k in ("tool_call_id", "tool", "ref") if k in clean}


# ---------------------------------------------------------------------------
# Thinking-message i18n map
# ---------------------------------------------------------------------------

# Keys are stable identifiers — values are the English display strings.
# When i18n support is added, map the keys to the appropriate locale string
# instead of replacing this dict.
_THINKING_MESSAGES: dict[str, str] = {
    "python_repl":              "Running code...",
    "code_interpreter":         "Running code...",
    "web_search":               "Searching the web...",
    "web_search_20250305":      "Searching the web...",
    "google_search":            "Searching the web...",
    "image_generation":         "Generating image...",
    "fetch_file_in_base64":     "Processing file...",
    "download_url_to_workspace":"Downloading file...",
    "skill_loader":             "Loading skill...",
    "load_skill":               "Loading skill...",
}

# ---------------------------------------------------------------------------
# Public helpers
# ---------------------------------------------------------------------------


def format_sse_event(event_type: str, data: dict) -> str:
    """Serialize a single SSE message line.

    The output follows the HTML Living Standard SSE format::

        data: {"type": "token", "data": {"content": "hello"}}\\n\\n

    Args:
        event_type: One of the ``SSE_*`` constants defined in this module.
        data: Arbitrary payload dict to nest under the ``"data"`` key.

    Returns:
        A fully-formed SSE line ready to be sent to the client.
    """
    payload = json.dumps({"type": event_type, "data": data}, ensure_ascii=False)
    return f"data: {payload}\n\n"


def get_thinking_message(tool_name: str, is_agent_tool: bool = False) -> str:
    """Return a human-friendly status message for a given tool name.

    The look-up is case-sensitive and exact for named tools.  Any tool whose
    name contains the substring ``"mcp"`` (case-insensitive) falls back to the
    "Using external tool..." message.  Everything else gets a generic fallback
    that includes the raw tool name.

    Args:
        tool_name: The ``name`` attribute of the tool being invoked.
        is_agent_tool: Pass ``True`` when the tool is an agent-as-tool
            (``IACTTool``).  The caller determines this; this function does
            not attempt to pattern-match agent names.

    Returns:
        A short English status string suitable for display in a chat UI.
    """
    if is_agent_tool:
        return f"Consulting agent {tool_name}..."

    if tool_name in _THINKING_MESSAGES:
        return _THINKING_MESSAGES[tool_name]

    # Dynamic retrieval tools follow the pattern search_{slug}_{silo_id} (AD-8).
    if tool_name.startswith("search_"):
        return "Searching knowledge base..."

    if "mcp" in tool_name.lower():
        return "Using external tool..."

    return f"Using tool {tool_name}..."


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

# LangChain agent middleware tags its internal LLM calls via
# `config={"metadata": {"lc_source": "<source>"}}` so downstream consumers can
# tell apart middleware-internal generations (e.g. summaries produced by
# `SummarizationMiddleware`) from the agent's user-facing tokens. We must
# suppress these chunks; otherwise the summary text leaks into the chat
# stream every time the conversation crosses the summarization threshold.
_INTERNAL_LC_SOURCES: frozenset[str] = frozenset({"summarization", "pii"})


def _get_lc_source(metadata: Any) -> str | None:
    """Extract ``lc_source`` from a LangGraph ``messages``-mode metadata dict.

    LangGraph may surface the value either at the top level of the metadata
    dict or nested inside a ``"metadata"`` key, depending on version. Check
    both locations so the filter is resilient across LangGraph upgrades.
    """
    if not isinstance(metadata, dict):
        return None
    direct = metadata.get("lc_source")
    if isinstance(direct, str):
        return direct
    nested = metadata.get("metadata")
    if isinstance(nested, dict):
        nested_source = nested.get("lc_source")
        if isinstance(nested_source, str):
            return nested_source
    return None


def _extract_text_content(content: Any) -> str | None:
    """Safely extract a plain-text string from a message content value.

    LangChain message content can be:
    - A plain string.
    - A list of content blocks (OpenAI multimodal format), each being a dict
      with a ``"type"`` key.  Only ``"text"`` blocks are extracted.

    Returns the concatenated text, or ``None`` if there is nothing to emit.
    """
    if isinstance(content, str):
        return content if content else None

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = block.get("text", "")
                if text:
                    parts.append(text)
        return "".join(parts) if parts else None

    return None


def _map_messages_chunk(chunk: Any) -> list[dict] | None:
    """Handle a single ``messages``-mode chunk from LangGraph astream.

    LangGraph emits chunks for **all** message types (AIMessage, ToolMessage,
    HumanMessage, etc.).  We only want to forward text tokens produced by the
    LLM itself (``AIMessageChunk``), so we explicitly skip every other type.
    This prevents tool call results, echoed user messages, and other non-LLM
    content from leaking into the streaming output.

    Args:
        chunk: A ``(message_chunk, metadata)`` tuple emitted by LangGraph in
            ``stream_mode="messages"`` mode.

    Returns:
        A list containing one ``token`` event dict, or ``None`` to skip.
    """
    if not isinstance(chunk, tuple) or len(chunk) != 2:
        logger.warning(
            "Unexpected messages chunk structure — expected (message_chunk, metadata), "
            "got %s",
            type(chunk).__name__,
        )
        return None

    message_chunk, metadata = chunk

    # Drop tokens generated by middleware-internal LLM calls — these are not
    # part of the agent's reply to the user (e.g. summarization output).
    lc_source = _get_lc_source(metadata)
    if lc_source in _INTERNAL_LC_SOURCES:
        return None

    # Only emit tokens from AI messages — skip ToolMessage, HumanMessage, etc.
    chunk_type = type(message_chunk).__name__
    if chunk_type not in ("AIMessageChunk", "AIMessage"):
        return None

    # Skip chunks that are pure tool-call invocations (no text content)
    tool_calls = getattr(message_chunk, "tool_calls", None) or []
    if tool_calls:
        return None

    content = getattr(message_chunk, "content", None)
    if content is None:
        return None

    text = _extract_text_content(content)
    if not text:
        return None

    return [{"type": SSE_TOKEN, "data": {"content": text}}]


# State key HumanInTheLoopMiddleware writes with the reviewer's edits ({tool_call_id: action}).
_HITL_EDITED_TOOL_CALLS_KEY = "hitl_edited_tool_calls"


def _map_edited_tool_calls(state_delta: dict) -> list[dict]:
    """Re-announce tool calls a reviewer edited, with the arguments that will actually run."""
    edited = state_delta.get(_HITL_EDITED_TOOL_CALLS_KEY)
    if not isinstance(edited, dict):
        return []
    events: list[dict] = []
    for tool_call_id, action in edited.items():
        if not isinstance(action, dict) or not action.get("name"):
            continue
        args = action.get("args") or {}
        events.append({
            "type": SSE_TOOL_START,
            "data": {
                "tool_name": action["name"],
                "tool_call_id": tool_call_id,
                "args": args,
                "tool_input": json.dumps(args, ensure_ascii=False) if args else None,
                "edited": True,
            },
        })
    return events


def _tc_id(tool_call: Any) -> str:
    return (tool_call.get("id") if isinstance(tool_call, dict) else getattr(tool_call, "id", "")) or ""


def _hitl_unannounced_ids(node_name: str, state_delta: dict, messages: list) -> set[str] | None:
    """For the human-approval node answering a pause: ids of calls that will not run as-is.

    Rejected calls already have their ToolMessage in the update and edited ones are
    announced with their new arguments. Returns None for any other node.
    """
    if not node_name.startswith("HumanInTheLoopMiddleware") or _HITL_EDITED_TOOL_CALLS_KEY not in state_delta:
        return None
    answered = {getattr(m, "tool_call_id", "") for m in messages if getattr(m, "type", "") == "tool"}
    edited = set((state_delta.get(_HITL_EDITED_TOOL_CALLS_KEY) or {}).keys())
    return answered | edited


def _map_updates_chunk(chunk: Any) -> list[dict] | None:
    """Handle a single ``updates``-mode chunk from LangGraph astream.

    LangGraph emits ``updates`` as a dict of ``{node_name: state_delta}``.
    We inspect the state delta for:
    - Messages with ``tool_calls`` from a non-middleware node → emit ``tool_start`` + ``thinking``.
    - Reviewer-edited tool calls → emit ``tool_start`` with ``edited: True`` and the new args.
    - ``ToolMessage`` in a "tools" or middleware node → emit ``tool_end``; a middleware's
      error ToolMessage (human-approval rejection) carries ``outcome: "rejected"``, and one the
      tool-authorization policy wrote (``response_metadata["mattin_tool_policy"]``) ``outcome: "denied"``.

    Args:
        chunk: A dict mapping node names to their state delta dicts.

    Returns:
        A list of event dicts, or ``None`` if nothing should be emitted.
    """
    if not isinstance(chunk, dict):
        logger.warning(
            "Unexpected updates chunk — expected dict, got %s",
            type(chunk).__name__,
        )
        return None

    events: list[dict] = []

    for node_name, state_delta in chunk.items():
        if not isinstance(state_delta, dict):
            continue

        # Middleware hook nodes ("PIIMiddleware[email].after_model", ...) re-emit the
        # model's AIMessage; its tool calls were already announced by the model node.
        # The exception is the human-approval node answering a pause: a resumed run
        # announces the calls that will now run (approved as-is; edited ones below).
        is_middleware_node = "." in node_name
        events.extend(_map_edited_tool_calls(state_delta))

        messages = state_delta.get("messages", [])
        if not isinstance(messages, list):
            # State delta may store a single message
            messages = [messages]

        not_running = _hitl_unannounced_ids(node_name, state_delta, messages)

        for msg in messages:
            if msg is None:
                continue

            # --- tool_start: AI message contains tool_calls ---
            if not is_middleware_node:
                tool_calls = getattr(msg, "tool_calls", None) or []
            elif not_running is not None:
                tool_calls = [tc for tc in (getattr(msg, "tool_calls", None) or []) if _tc_id(tc) not in not_running]
            else:
                tool_calls = []
            for tc in tool_calls:
                try:
                    tool_name: str = (
                        tc.get("name", "") if isinstance(tc, dict)
                        else getattr(tc, "name", "")
                    )
                    tool_call_id: str = (
                        tc.get("id", "") if isinstance(tc, dict)
                        else getattr(tc, "id", "")
                    )
                    tool_args: dict = (
                        tc.get("args", {}) if isinstance(tc, dict)
                        else getattr(tc, "args", {})
                    )
                    if not tool_name:
                        continue

                    # Emit tool_start
                    events.append({
                        "type": SSE_TOOL_START,
                        "data": {
                            "tool_name": tool_name,
                            "tool_call_id": tool_call_id,
                            "args": tool_args,
                            "tool_input": json.dumps(tool_args, ensure_ascii=False) if tool_args else None,
                        },
                    })

                    # Emit thinking status alongside tool_start
                    thinking_msg = get_thinking_message(tool_name)
                    events.append({
                        "type": SSE_THINKING,
                        "data": {"message": thinking_msg, "tool_name": tool_name},
                    })

                except Exception:
                    logger.warning(
                        "Could not extract tool call info from tool_calls entry",
                        exc_info=True,
                    )

            # --- tool_end: ToolMessage from the "tools" node, or one a middleware wrote in
            # place of running the tool (e.g. a human-approval rejection) ---
            msg_type = type(msg).__name__
            is_tool_message = msg_type in ("ToolMessage",) or (
                hasattr(msg, "type") and getattr(msg, "type", "") == "tool"
            )
            if is_tool_message and ("tool" in node_name.lower() or is_middleware_node):
                try:
                    tool_call_id = getattr(msg, "tool_call_id", "") or ""
                    tool_name_end = getattr(msg, "name", "") or ""
                    raw_output = getattr(msg, "content", None)
                    tool_output: str | None = None
                    if raw_output is not None:
                        tool_output = (
                            raw_output if isinstance(raw_output, str)
                            else json.dumps(raw_output, ensure_ascii=False)
                        )
                    end_data: dict = {
                        "tool_name": tool_name_end,
                        "tool_call_id": tool_call_id,
                        "tool_output": tool_output,
                    }
                    if is_middleware_node and getattr(msg, "status", None) == "error":
                        end_data["outcome"] = "rejected"
                    # Precedence (intended): a ToolMessage written by the tool policy is "denied" even
                    # though it comes from a middleware node, so it overrides the HITL "rejected" above.
                    policy_meta = (getattr(msg, "response_metadata", None) or {}).get("mattin_tool_policy")
                    if isinstance(policy_meta, dict) and policy_meta.get("outcome") == "denied":
                        end_data["outcome"] = "denied"
                    events.append({"type": SSE_TOOL_END, "data": end_data})
                except Exception:
                    logger.warning(
                        "Could not extract ToolMessage info for tool_end event",
                        exc_info=True,
                    )

    # --- __interrupt__: HumanInTheLoop middleware paused execution ---
    # Not handled here; the actual interrupt with proper action_requests is
    # detected and emitted in agent_streaming_service.py after checking graph state.

    return events if events else None


def _map_custom_chunk(chunk: Any) -> list[dict] | None:
    """Handle a single ``custom``-mode chunk from LangGraph astream.

    Custom events are arbitrary data emitted by the graph via
    ``dispatch_custom_event``.  Events with ``type == "code_output"`` are
    forwarded as :data:`SSE_CODE_OUTPUT`; ``tool_denied`` is reduced to its whitelisted keys
    (:func:`sanitize_tool_denied`); everything else becomes a
    ``thinking`` event.

    Args:
        chunk: Arbitrary data emitted as a custom stream event.

    Returns:
        A list containing one event dict.
    """
    if isinstance(chunk, dict) and chunk.get("type") == SSE_TOOL_DENIED:
        clean = sanitize_tool_denied(chunk.get("data"))
        if not clean.get("tool_call_id") or not clean.get("tool"):
            return None
        return [{"type": SSE_TOOL_DENIED, "data": clean}]

    if isinstance(chunk, dict) and chunk.get("type") in {
        SSE_TOOL_START,
        SSE_TOOL_END,
        SSE_THINKING,
    }:
        data = chunk.get("data", {})
        if not isinstance(data, dict):
            data = {"message": str(data)}
        return [{"type": chunk["type"], "data": data}]

    if isinstance(chunk, dict) and chunk.get("type") == "code_output":
        stream = chunk.get("stream", "stdout")
        if stream not in ("stdout", "stderr"):
            stream = "stdout"
        data = {
            "line": chunk.get("line", ""),
            "stream": stream,
        }
        for optional_key in (
            "tool_name",
            "parent_tool_name",
            "subagent_name",
            "subagent_id",
        ):
            if chunk.get(optional_key):
                data[optional_key] = chunk.get(optional_key)
        return [
            {
                "type": SSE_CODE_OUTPUT,
                "data": data,
            }
        ]

    if isinstance(chunk, str):
        payload = {"message": chunk}
    elif isinstance(chunk, dict):
        payload = chunk
    else:
        # Convert to string representation as a last resort
        payload = {"message": str(chunk)}

    return [{"type": SSE_THINKING, "data": payload}]


# ---------------------------------------------------------------------------
# Primary public API
# ---------------------------------------------------------------------------


def map_stream_event(mode: str, chunk: Any) -> list[dict] | None:
    """Map a single LangGraph astream event to a list of SSE event dicts.

    Call this inside the ``async for mode, chunk in agent_chain.astream(...)``
    loop.  The function is intentionally defensive — it logs unexpected
    structures and returns ``None`` rather than raising exceptions, so that a
    single malformed event never kills the stream.

    Args:
        mode: The stream mode string, one of ``"messages"``, ``"updates"``, or
            ``"custom"``.  Unknown modes are logged and skipped.
        chunk: The raw chunk emitted by LangGraph for the given mode.

    Returns:
        A list of event dicts (each has ``"type"`` and ``"data"`` keys), or
        ``None`` if the event should be silently discarded.

    Example::

        async for mode, chunk in agent_chain.astream(
            {"messages": messages},
            config=config,
            stream_mode=["messages", "updates", "custom"],
        ):
            events = map_stream_event(mode, chunk)
            if events:
                for event in events:
                    yield format_sse_event(event["type"], event["data"])
    """
    try:
        if mode == "messages":
            return _map_messages_chunk(chunk)

        if mode == "updates":
            return _map_updates_chunk(chunk)

        if mode == "custom":
            return _map_custom_chunk(chunk)

        logger.warning("Unrecognised LangGraph stream mode: %r — skipping", mode)
        return None

    except Exception:
        logger.warning(
            "Unhandled exception while mapping stream event (mode=%r) — skipping",
            mode,
            exc_info=True,
        )
        return None
