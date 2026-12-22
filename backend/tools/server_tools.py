"""Provider-side ("server") tool definitions and the canonical key shared by agent construction and policy filtering."""
import json
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional

from schemas.middleware_schemas import SERVER_TOOL_PREFIX

_FORMATS: dict[str, dict[str, dict[str, Any]]] = {
    "OpenAI":     {"web_search": {"type": "web_search"}, "image_generation": {"type": "image_generation"}, "code_interpreter": {"type": "code_interpreter"}, "file_search": {"type": "file_search"}},
    "Azure":      {"web_search": {"type": "web_search"}, "image_generation": {"type": "image_generation"}, "code_interpreter": {"type": "code_interpreter"}, "file_search": {"type": "file_search"}},
    "Anthropic":  {"web_search": {"type": "web_search_20250305"}, "code_interpreter": {"type": "codeExecution_20250825"}},
    "Google":     {"web_search": {"type": "google_search"}, "code_interpreter": {"type": "code_execution"}},
    "MistralAI":  {},
    "Custom":     {},
}


# Read-only at both levels (shared module state); callers take a ``dict(...)`` copy per use.
SERVER_TOOL_FORMATS: Mapping[str, Mapping[str, Mapping[str, Any]]] = MappingProxyType({
    provider: MappingProxyType({name: MappingProxyType(dict(d)) for name, d in tools.items()})
    for provider, tools in _FORMATS.items()
})


def server_tool_policy_name(name: str) -> str:
    """The name a provider tool has in a tool policy: ``server:<name>``."""
    return f"{SERVER_TOOL_PREFIX}{name}"


def server_tool_key(tool_def: Mapping[str, Any]) -> str:
    """Canonical key of a provider tool dict. Raises ``TypeError``/``ValueError`` if it is not JSON-serializable.

    The single definition used both when ``create_agent`` registers the allowed server tools and when the
    tool-authorization middleware recognises them in the model request: the two must never drift.
    """
    return json.dumps(dict(tool_def), sort_keys=True)


def server_tool_names_for(provider: Optional[str], server_tools: Iterable[str]) -> set[str]:
    """The names in ``server_tools`` the provider supports (the single support filter of ``create_agent`` and the
    tool catalog)."""
    supported = SERVER_TOOL_FORMATS.get(provider or "", {})
    return {name for name in server_tools or [] if supported.get(name)}
