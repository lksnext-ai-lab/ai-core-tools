"""Provider-side (built-in) tools an agent can use, per AI service.

Single source of truth for both the agent build and the agent form. A pair is listed only if the
request our LLM client sends for it is valid for that provider.
"""
from typing import Optional

_OPENAI_TOOLS = {
    "web_search": {"type": "web_search"},
    "image_generation": {"type": "image_generation"},
}
_ANTHROPIC_TOOLS = {
    "web_search": {"type": "web_search_20250305", "name": "web_search"},
}


def server_tool_definitions(provider: Optional[str], endpoint: Optional[str]) -> dict[str, dict]:
    """Tool name -> definition to bind for this provider; empty when it supports none.

    OpenAI with a custom endpoint is excluded: that client speaks Chat Completions, which has no
    built-in tools. Google is excluded because its search cannot be combined with the function
    tools every agent carries (not with the installed client libraries).
    """
    if provider == "OpenAI" and not endpoint:
        tools = _OPENAI_TOOLS
    elif provider == "Anthropic":
        tools = _ANTHROPIC_TOOLS
    else:
        return {}
    return {name: dict(definition) for name, definition in tools.items()}
