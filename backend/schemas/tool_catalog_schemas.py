"""Schemas of the tool catalog and the effective tools of an agent (tool-authorization UI)."""
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class ToolCatalogItem(BaseModel):
    """A platform or provider tool a tool policy can name."""
    name: str
    group: Literal["platform", "server"]
    # ``{"properties": {name: {"type": ...}}, "required": [...]}`` for tools with a static input model, else None.
    args_schema: Optional[Dict[str, Any]] = None


class ToolCatalogResponse(BaseModel):
    tools: List[ToolCatalogItem] = Field(default_factory=list)


class EffectiveToolsPolicy(BaseModel):
    middleware_id: Optional[int] = None
    name: Optional[str] = None
    # None when the stored policy is invalid or cannot be validated right now.
    mode: Optional[Literal["enforce", "observe"]] = None
    default: Optional[Literal["deny", "allow"]] = None


class EffectiveTool(BaseModel):
    """A tool the agent is built with.

    ``status`` is the RESULT OF THE POLICY, not of enforcement: read it together with ``policy.mode``. In ``observe``
    mode nothing is blocked, so ``denied`` means "would be denied" and ``restricted`` "has argument rules". It is
    None when the agent has no valid policy. Server (provider) tools never have argument rules, so they are
    ``allowed`` or ``denied`` only.

    REPL entries (``<language>_repl``) and the sandbox built-ins are the POSSIBLE set when the code interpreter is on
    (the provider, hence the supported languages, is not resolved here). ``contexts``: ``root`` when the agent runs
    directly, ``sub_agent`` when it can run as a tool of another agent (``is_tool``), whose build differs.
    """
    name: str
    group: Literal["agent", "a2a", "platform", "server"]
    status: Optional[Literal["allowed", "restricted", "denied"]] = None
    hitl: bool = False
    contexts: List[Literal["root", "sub_agent"]] = Field(default_factory=lambda: ["root"])


class EffectiveMcpConfig(BaseModel):
    """Only id and name: URLs, headers and credentials are never part of this response."""
    config_id: int
    name: str


class EffectiveToolsResponse(BaseModel):
    agent_id: int
    policy: Optional[EffectiveToolsPolicy] = None
    # none: no tool-authorization middleware | valid | invalid: stored config fails validation |
    # unavailable: stored config exists but the policy engine cannot load, so it could not be validated.
    policy_status: Literal["none", "valid", "invalid", "unavailable"] = "none"
    tools: List[EffectiveTool] = Field(default_factory=list)
    # MCP tools are not enumerated (no network access): only their configs.
    mcp_configs: List[EffectiveMcpConfig] = Field(default_factory=list)
    # Rules that name no tool of this agent and cannot be an MCP tool.
    orphan_rules: List[str] = Field(default_factory=list)
    # Rules that name no known tool but may match a tool of an MCP server (not enumerated).
    unverified_rules: List[str] = Field(default_factory=list)
    # Rules that match NO tool of this agent and whose name is reserved (platform / sub-agent / A2A / retriever names
    # or shapes): an MCP tool with such a name is dropped for agents with a tool policy, so the rule is never used.
    reserved_rule_names: List[str] = Field(default_factory=list)
