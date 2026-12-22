"""Names that only the platform may use for a tool, and the MCP name-collision guard of tool policies.

A remote MCP server controls the names of the tools it publishes. A tool policy authorizes by NAME, so an MCP
tool called like a platform tool (or like a sub-agent / A2A tool of the agent, present this turn or not) would
inherit the permission written for that name. For agents WITH a tool policy such MCP tools are dropped before the
warrant is minted.
"""
from __future__ import annotations

import functools
import re
from typing import Any, Iterable, Optional

from utils.logger import get_logger

logger = get_logger(__name__)

PLAYGROUND_RETRIEVER_PREFIX = "playground_content_retriever_"
# Reserved by shape as well: extra REPL languages, deduplicated A2A names (``a2a_x_<id>``) and A2A tools whose
# spec failed to load are not in the planned-name set.
REPL_SUFFIX = "_repl"
A2A_PREFIX = "a2a_"
_MAX_NAME_LEN = 128
_MAX_LOGGED_NAMES = 10

@functools.lru_cache(maxsize=1)
def platform_tool_names() -> frozenset[str]:
    """Every tool name the platform builders can create: the workspace, repository-file, skill and sandbox built-in
    tools, plus the REPL tool of each known sandbox language. Taken from the builders' own constants (the single
    source; ``tests/unit/tools/test_tool_catalog_drift.py`` checks them against the real builders)."""
    from tools.ai.fileTools import FETCH_FILE_TOOL_NAME  # noqa: PLC0415 - heavy modules
    from tools.ai.workspaceTools import DOWNLOAD_URL_TOOL_NAME  # noqa: PLC0415
    from tools.repository_file_tools import TOOL_NAME as REPOSITORY_FILE_TOOL_NAME  # noqa: PLC0415
    from tools.sandbox.builtin_tools import SANDBOX_BUILTIN_TOOL_NAMES  # noqa: PLC0415
    from tools.sandbox.tool_factory import KNOWN_REPL_LANGUAGES, repl_tool_name  # noqa: PLC0415
    from tools.skill_tools import LOAD_SKILL_TOOL_NAME, READ_SKILL_FILE_TOOL_NAME  # noqa: PLC0415

    return frozenset({
        DOWNLOAD_URL_TOOL_NAME, FETCH_FILE_TOOL_NAME, REPOSITORY_FILE_TOOL_NAME,
        LOAD_SKILL_TOOL_NAME, READ_SKILL_FILE_TOOL_NAME,
        *SANDBOX_BUILTIN_TOOL_NAMES,
        *(repl_tool_name(lang) for lang in KNOWN_REPL_LANGUAGES),
    })


def is_reserved_platform_name(name: str) -> bool:
    """True for a platform tool name, the playground retriever prefix or the ``server:`` prefix."""
    return (name in platform_tool_names() or name.startswith(PLAYGROUND_RETRIEVER_PREFIX)
            or name.lower().startswith("server:"))


_RETRIEVER_SHAPE = re.compile(r"search_.+_\d+")


def is_reserved_tool_name_shape(name: str) -> bool:
    """For AGENT names (sanitized): a platform name / prefix, or the shape of a tool the platform generates
    (``a2a_*``, ``*_repl``, ``search_<slug>_<id>`` retrievers). Such a name would take another tool's policy."""
    return (is_reserved_platform_name(name) or name.startswith(A2A_PREFIX) or name.endswith(REPL_SUFFIX)
            or _RETRIEVER_SHAPE.fullmatch(name) is not None)


def agent_name_is_reserved(name: Optional[str]) -> bool:
    """True when an agent named ``name`` (as sanitized into its tool name) would take a platform tool's name/shape."""
    from utils.schema_utils import sanitize_identifier  # noqa: PLC0415

    return is_reserved_tool_name_shape(sanitize_identifier(name or ""))


def safe_tool_name(name: Any) -> str:
    """A remote-controlled name made safe for logs: capped, non-printable characters replaced."""
    text = name if isinstance(name, str) else repr(type(name).__name__)
    return "".join(ch if ch.isprintable() else "?" for ch in text[:_MAX_NAME_LEN])


def _name(tool: Any) -> Optional[str]:
    name = getattr(tool, "name", None)
    return name if isinstance(name, str) else None


def drop_policy_unsafe_mcp_tools(
    mcp_tools: list, reserved: Iterable[str], present: Iterable[str], agent_id: Any,
) -> list:
    """MCP tools that can safely be offered to an agent with a tool policy.

    Drops MCP tools whose name is reserved (platform tools, the agent's planned sub-agent / A2A / retriever
    names, the playground retriever prefix), equal to a tool already built this turn, or published more than once
    (every copy of a name duplicated across MCP servers is dropped). Logs ONE warning with the count and up to
    ten capped, printable names. Returns the list unchanged when nothing is dropped.
    """
    blocked = set(reserved) | set(present)
    counts: dict[str, int] = {}
    for tool in mcp_tools:
        n = _name(tool)
        if n is not None:
            counts[n] = counts.get(n, 0) + 1
    kept, dropped = [], []
    for tool in mcp_tools:
        n = _name(tool)
        if (n is None or n in blocked or n.startswith(PLAYGROUND_RETRIEVER_PREFIX) or counts[n] > 1
                or n.endswith(REPL_SUFFIX) or n.startswith(A2A_PREFIX)):
            dropped.append(tool)
        else:
            kept.append(tool)
    if dropped:
        names = sorted({safe_tool_name(_name(t)) for t in dropped})[:_MAX_LOGGED_NAMES]
        logger.warning("tool_policy.mcp_tools_dropped agent_id=%s count=%d names=%r (name collision)",
                       agent_id, len(dropped), names)
        return kept
    return mcp_tools


def sub_agent_tool_names(tool_associations: Iterable[Any]) -> list[str]:
    """Tool names of the sub-agents of an agent, in order: ``sanitize_identifier(sub_agent.name)`` (the name
    ``IACTTool`` / ``IACTOCRTool`` give themselves). The hidden internal chat agent is never built as a tool."""
    from utils.schema_utils import sanitize_identifier  # noqa: PLC0415

    names = []
    for assoc in tool_associations or []:
        sub_agent = getattr(assoc, "tool", None)
        if sub_agent is not None and not getattr(sub_agent, "is_internal_chat", False):
            names.append(sanitize_identifier(sub_agent.name))
    return names


def reserved_names_for(agent: Any, tool_associations: Iterable[Any], a2a_base_names: Iterable[str]) -> set[str]:
    """Names an MCP tool must never take in an agent with a tool policy: every platform tool name, the retriever of
    the agent's silo, its sub-agent names and the (base) names of its A2A tools, present this turn or not."""
    from tools.retriever_tool_builder import build_retriever_tool_name  # noqa: PLC0415

    names = set(platform_tool_names())
    names.update(sub_agent_tool_names(tool_associations))
    names.update(a2a_base_names)
    silo = getattr(agent, "silo", None)
    if silo is not None:
        names.add(build_retriever_tool_name(silo))
    return names
