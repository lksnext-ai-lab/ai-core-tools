"""Names that only the platform may use for a tool, and the MCP name-collision guard of tool policies.

A remote MCP server controls the names of the tools it publishes. A tool policy authorizes by NAME, so an MCP
tool called like a platform tool (or like a sub-agent / A2A tool of the agent, present this turn or not) would
inherit the permission written for that name. For agents WITH a tool policy such MCP tools are dropped before the
warrant is minted.
"""
from __future__ import annotations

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

# Builders that create these tools: ai/workspaceTools.py, repository_file_tools.py, skill_tools.py,
# ai/fileTools.py, sandbox/builtin_tools.py. ``tests/unit/tools/tool_authorization/test_construction_paths.py``
# checks the sandbox, skill and repository names against the real builders (drift guard).
_STATIC_PLATFORM_TOOL_NAMES = frozenset({
    "download_url_to_workspace",
    "get_repository_file",
    "load_skill",
    "read_skill_file",
    "fetch_file_in_base64",
    # sandbox builtins (create_sandbox_builtin_tools)
    "SandboxInfo", "PWD", "Read", "Write", "Edit", "Glob", "LS", "Grep", "Stat", "Bash", "BashOutput", "KillShell",
})


def platform_tool_names() -> frozenset[str]:
    """Every tool name the platform builders can create (static names + the sandbox REPL names)."""
    from tools.sandbox.tool_factory import _LANGUAGE_META  # noqa: PLC0415 - heavy module

    return _STATIC_PLATFORM_TOOL_NAMES | {meta["tool_name"] for meta in _LANGUAGE_META.values()}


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
