"""Pure MCP tool permission policy for an agent-MCP link (no DB access, no I/O)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from utils.logger import get_logger

logger = get_logger(__name__)

# (server key inside the connection JSON, original MCP tool name)
ToolKey = tuple[str, str]

MAX_TOOLS_PER_LINK = 500
MAX_NAME_LENGTH = 200

_MODE_ALL = "all"
_MODE_NONE = "none"
_MODE_CUSTOM = "custom"
_MODE_PROFILES = "profiles"
_KNOWN_MODES = (_MODE_ALL, _MODE_NONE, _MODE_CUSTOM)


@dataclass(frozen=True, slots=True)
class McpToolPolicy:
    config_id: int
    mode: str
    allowed: frozenset[ToolKey]

    def permits(self, server: str, tool: str) -> bool:
        if self.mode == _MODE_ALL:
            return True
        if self.mode == _MODE_CUSTOM:
            return (server, tool) in self.allowed
        return False  # 'none' and any unknown mode: fail closed


def _parse_allowed(raw: Any) -> frozenset[ToolKey] | None:
    """Return the allowed set, or None if the stored value is malformed."""
    if not isinstance(raw, list):
        return None
    keys: set[ToolKey] = set()
    for ref in raw:
        if not isinstance(ref, dict):
            return None
        server, tool = ref.get("server"), ref.get("tool")
        if not isinstance(server, str) or not isinstance(tool, str) or not server or not tool:
            return None
        keys.add((server, tool))
    return frozenset(keys)


def _parse_profile_union(profile_tools: Iterable[object] | None) -> frozenset[ToolKey] | None:
    if profile_tools is None:
        return None
    keys: set[ToolKey] = set()
    for refs in profile_tools:
        if not isinstance(refs, list):
            return None
        try:
            keys.update((ref["server"], ref["tool"]) for ref in normalize_tool_refs(refs))
        except ValueError:
            return None
    return frozenset(keys)


def policy_from_association(
    assoc: Any, *, profile_tools: Iterable[object] | None = None,
) -> McpToolPolicy:
    """Build the policy from an AgentMCP-like object (already-loaded attributes only)."""
    config_id = assoc.config_id
    mode = assoc.tools_mode
    if mode == _MODE_PROFILES:
        allowed = _parse_profile_union(profile_tools)
        if allowed:
            return McpToolPolicy(config_id=config_id, mode=_MODE_CUSTOM, allowed=allowed)
        if allowed is None:
            logger.warning("MCP link config_id=%s has unresolved or invalid profiles; denying all tools", config_id)
        return McpToolPolicy(config_id=config_id, mode=_MODE_NONE, allowed=frozenset())
    if mode not in _KNOWN_MODES:
        logger.warning("MCP link config_id=%s has unknown tools_mode; denying all tools", config_id)
        return McpToolPolicy(config_id=config_id, mode=_MODE_NONE, allowed=frozenset())
    if mode != _MODE_CUSTOM:
        return McpToolPolicy(config_id=config_id, mode=mode, allowed=frozenset())

    allowed = _parse_allowed(assoc.allowed_tools)
    if allowed is None:
        logger.warning("MCP link config_id=%s has malformed allowed_tools; denying all tools", config_id)
        return McpToolPolicy(config_id=config_id, mode=_MODE_NONE, allowed=frozenset())
    return McpToolPolicy(config_id=config_id, mode=_MODE_CUSTOM, allowed=allowed)


def normalize_tool_refs(refs: Iterable[Any]) -> list[dict[str, str]]:
    """Validate, deduplicate and sort tool refs into [{"server", "tool"}, ...].

    Raises:
        ValueError: on an invalid ref or more than MAX_TOOLS_PER_LINK unique refs.
    """
    keys: set[ToolKey] = set()
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict):
            raise ValueError(f"Tool reference #{index + 1} must be an object with 'server' and 'tool'")
        for field in ("server", "tool"):
            value = ref.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Tool reference #{index + 1}: '{field}' must be a non-empty string")
            if len(value) > MAX_NAME_LENGTH:
                raise ValueError(
                    f"Tool reference #{index + 1}: '{field}' exceeds {MAX_NAME_LENGTH} characters"
                )
        keys.add((ref["server"], ref["tool"]))
        if len(keys) > MAX_TOOLS_PER_LINK:
            raise ValueError(f"A link cannot allow more than {MAX_TOOLS_PER_LINK} tools")
    return [{"server": server, "tool": tool} for server, tool in sorted(keys)]
