"""Tool catalog of an App and effective tool list of an agent, for the tool-authorization UI.

Everything here is derived from the same naming functions ``create_agent`` uses and never touches the network
nor builds a tool that needs a sandbox, an LLM or a working directory. MCP tools are NOT enumerated (that needs
the remote servers): only the agent's MCP configs are returned and policy rules that might name an MCP tool are
reported as unverified. ``tests/unit/tools/test_tool_catalog_drift.py`` compares the names with the
ones a real ``create_agent`` builds.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from langchain_core.tools import BaseTool, StructuredTool
from sqlalchemy.orm import Session

from models.ocr_agent import OCRAgent
from repositories.agent_execution_repository import AgentExecutionRepository
from repositories.silo_repository import SiloRepository
from schemas.tool_catalog_schemas import (
    EffectiveMcpConfig,
    EffectiveTool,
    EffectiveToolsPolicy,
    EffectiveToolsResponse,
    ToolCatalogItem,
    ToolCatalogResponse,
)
from tools.middleware.factory import tool_authorization_row, tool_authorization_status, tools_needing_approval
from tools.middleware.tool_policy import is_offered
from tools.reserved_tool_names import (
    PLAYGROUND_RETRIEVER_PREFIX,
    is_reserved_tool_name_shape,
    platform_tool_names,
    reserved_names_for,
    sub_agent_tool_names,
)
from tools.server_tools import SERVER_TOOL_FORMATS, server_tool_names_for, server_tool_policy_name
from utils.error_handlers import NotFoundError
from utils.logger import get_logger
from utils.schema_utils import sanitize_identifier

logger = get_logger(__name__)

AGENT_NOT_FOUND = "Agent not found"


def _noop(**_: Any) -> None:  # pragma: no cover - never called, only needed to build a StructuredTool
    return None


def _json_type(prop: Dict[str, Any]) -> Optional[str]:
    if isinstance(prop.get("type"), str):
        return prop["type"]
    for option in prop.get("anyOf") or prop.get("oneOf") or []:
        if isinstance(option, dict) and isinstance(option.get("type"), str) and option["type"] != "null":
            return option["type"]
    return None


def _args_schema(model_or_tool: Any) -> Optional[Dict[str, Any]]:
    """``{"properties": {arg: {"type": ...}}, "required": [...]}`` from the model the MODEL sees.

    Names come from ``tool_call_schema`` (python field names, no aliases), the same schema the authorization
    middleware evaluates, so a rule written against these names matches at runtime.
    """
    try:
        tool = model_or_tool if isinstance(model_or_tool, BaseTool) else StructuredTool(
            name="catalog", description="catalog", args_schema=model_or_tool, func=_noop)
        call_schema = tool.tool_call_schema
        schema = call_schema if isinstance(call_schema, dict) else call_schema.model_json_schema()
        props = schema.get("properties") or {}
        return {
            "properties": {name: ({"type": t} if (t := _json_type(p)) else {}) for name, p in props.items()},
            "required": list(schema.get("required") or []),
        }
    except Exception as exc:  # noqa: BLE001 - a catalog entry without schema is better than no catalog
        logger.warning("tool_catalog: args schema unavailable error=%s", type(exc).__name__)
        return None


_STATIC_SCHEMA_CACHE: Dict[str, Dict[str, Any]] = {}  # only successful entries: a failure is retried


def _static_args_schemas() -> Dict[str, Optional[Dict[str, Any]]]:
    """Argument schemas of the platform tools whose input model can be imported without building the tool."""
    from tools.ai.fileTools import FETCH_FILE_TOOL_NAME, fetch_file_in_base64
    from tools.ai.workspaceTools import DOWNLOAD_URL_TOOL_NAME, create_download_url_tool
    from tools.repository_file_tools import TOOL_NAME as REPOSITORY_FILE_TOOL, GetRepositoryFileInput
    from tools.sandbox.builtin_tools import SANDBOX_BUILTIN_ARGS

    sources: Dict[str, Any] = {**SANDBOX_BUILTIN_ARGS, REPOSITORY_FILE_TOOL: GetRepositoryFileInput}
    lazy = {
        FETCH_FILE_TOOL_NAME: lambda: fetch_file_in_base64,
        # Only the closure over the directory is created here: nothing touches the filesystem.
        DOWNLOAD_URL_TOOL_NAME: lambda: create_download_url_tool(""),
    }
    result: Dict[str, Optional[Dict[str, Any]]] = {}
    for name in (*sources, *lazy):
        if name not in _STATIC_SCHEMA_CACHE:
            schema = _args_schema(sources[name] if name in sources else lazy[name]())
            if schema is None:
                result[name] = None
                continue
            _STATIC_SCHEMA_CACHE[name] = schema
        result[name] = _STATIC_SCHEMA_CACHE[name]
    return result


class ToolCatalogService:
    """Read-only description of the tools policies can name."""

    @staticmethod
    def platform_catalog(db: Session, app_id: int) -> ToolCatalogResponse:
        """Platform tool names of the App plus the provider (``server:<name>``) tools. One light silo query.

        Retrievers are those of the App's user-visible silos (the hidden temp silos of App Chat / playground
        conversations are excluded). The platform names are ``platform_tool_names()``: REPL tools are listed for every
        known sandbox language, which a given provider may not support. Only ``playground_content_retriever_0`` is
        listed for the playground retrievers; every ``playground_content_retriever_<n>`` is covered by the reserved
        prefix.
        """
        from tools.retriever_tool_builder import build_retriever_tool_name

        static = _static_args_schemas()
        names: List[str] = [build_retriever_tool_name(row) for row in SiloRepository.get_visible_id_names(app_id, db)]
        names += sorted(platform_tool_names())
        names.append(f"{PLAYGROUND_RETRIEVER_PREFIX}0")
        items = [ToolCatalogItem(name=n, group="platform", args_schema=static.get(n)) for n in dict.fromkeys(names)]
        server = sorted({n for provider in SERVER_TOOL_FORMATS.values() for n in provider})
        items += [ToolCatalogItem(name=server_tool_policy_name(n), group="server") for n in server]
        return ToolCatalogResponse(tools=items)

    @staticmethod
    def effective_tools(db: Session, app_id: int, agent_id: int) -> EffectiveToolsResponse:
        """The tools ``agent_id`` is built with, their policy status and the policy rules that match none.

        Raises:
            NotFoundError: the agent does not exist in the App (also another App's agent and the hidden App Chat
                agent). Never raises for a broken policy or an unavailable policy engine: ``policy_status`` says so.
        """
        agent = AgentExecutionRepository.get_agent_for_tool_catalog(db, app_id, agent_id)
        if agent is None:
            raise NotFoundError(AGENT_NOT_FOUND, resource="agent")
        return compute_effective_tools(agent)


def _a2a_base_names(agent: Any) -> List[str]:
    """Base tool names of ALL the agent's linked A2A connections (usable or not, kill switch on or off): what
    ``_policy_safe_mcp_tools`` reserves against MCP tools."""
    from services.a2a_client.tool_naming import tool_name_for

    return [link.connection.tool_name or tool_name_for(link.connection.name)
            for link in getattr(agent, "a2a_associations", None) or [] if link.connection is not None]


def _a2a_tool_names(agent: Any, taken: set) -> List[str]:
    """Names of the agent's usable A2A connections, as ``build_a2a_tools`` assigns them (kill switch, usability,
    id-ordered de-duplication against ``taken``). Credentials are never exposed: only names are read."""
    from services.a2a_client.runtime_specs import usability_of_row
    from services.a2a_client.tool_naming import dedupe_tool_name, tool_name_for
    from utils.a2a_client_config import get_a2a_client_config

    links = [link for link in getattr(agent, "a2a_associations", None) or [] if link.connection is not None]
    if not links:
        return []
    try:
        if not get_a2a_client_config().enabled:
            return []
    except Exception as exc:  # noqa: BLE001
        logger.warning("tool_catalog: a2a config unavailable error=%s", type(exc).__name__)
        return []
    names: List[str] = []
    for conn in sorted((link.connection for link in links), key=lambda c: c.id):
        if conn.app_id != agent.app_id or not usability_of_row(conn)[0]:
            continue
        name = dedupe_tool_name(conn.tool_name or tool_name_for(conn.name), conn.id, taken)
        taken.add(name)
        names.append(name)
    return names


def _is_ocr_agent(agent: Any) -> bool:
    return isinstance(agent, OCRAgent) or getattr(agent, "type", None) == "ocr_agent"


def _root_tools(agent: Any) -> Dict[str, str]:
    """``name -> group`` of the tools ``create_agent`` (``IACTOCRTool._build`` for OCR agents) builds, MCP aside."""
    from tools.ai.fileTools import FETCH_FILE_TOOL_NAME
    from tools.ai.workspaceTools import DOWNLOAD_URL_TOOL_NAME
    from tools.repository_file_tools import TOOL_NAME as REPOSITORY_FILE_TOOL, repository_id_for_silo
    from tools.retriever_tool_builder import build_retriever_tool_name
    from tools.sandbox.builtin_tools import SANDBOX_BUILTIN_TOOL_NAMES
    from tools.sandbox.tool_factory import KNOWN_REPL_LANGUAGES, repl_tool_name
    from tools.skill_tools import LOAD_SKILL_TOOL_NAME, READ_SKILL_FILE_TOOL_NAME, resolve_agent_skills

    planned: Dict[str, str] = {}

    def add(name: str, group: str) -> None:
        planned.setdefault(name, group)

    assocs = getattr(agent, "tool_associations", None) or []
    if _is_ocr_agent(agent):
        add(FETCH_FILE_TOOL_NAME, "platform")
        for name in sub_agent_tool_names(assocs):
            add(name, "agent")
        return planned
    provider = getattr(getattr(agent, "ai_service", None), "provider", None)
    supported = server_tool_names_for(provider, getattr(agent, "server_tools", None) or [])
    for name in getattr(agent, "server_tools", None) or []:
        if name in supported:
            add(server_tool_policy_name(name), "server")
    for name in sub_agent_tool_names(assocs):
        add(name, "agent")
    add(DOWNLOAD_URL_TOOL_NAME, "platform")
    silo = getattr(agent, "silo", None)
    if getattr(agent, "silo_id", None) is not None and silo is not None:
        add(build_retriever_tool_name(silo), "platform")
        if repository_id_for_silo(silo) is not None:
            add(REPOSITORY_FILE_TOOL, "platform")
    if getattr(agent, "enable_code_interpreter", False):
        for lang in KNOWN_REPL_LANGUAGES:
            add(repl_tool_name(lang), "platform")
        for name in SANDBOX_BUILTIN_TOOL_NAMES:
            add(name, "platform")
    skills = resolve_agent_skills(list(getattr(agent, "skill_associations", None) or []))
    if skills:
        add(LOAD_SKILL_TOOL_NAME, "platform")
        add(READ_SKILL_FILE_TOOL_NAME, "platform")
    # A2A names are assigned after every platform tool and the (reserved) skill tools.
    for name in _a2a_tool_names(agent, set(planned)):
        add(name, "a2a")
    return planned


def _sub_agent_tools(agent: Any) -> Dict[str, str]:
    """``name -> group`` of the tools ``IACTTool._build`` builds when the agent runs as a tool of another agent: its
    own sub-agents, ``fetch_file_in_base64``, its retriever, the REPL tools (no sandbox built-ins), no server, skill,
    download nor repository-file tools, and A2A tools named against the tools built so far only."""
    from tools.ai.fileTools import FETCH_FILE_TOOL_NAME
    from tools.retriever_tool_builder import build_retriever_tool_name
    from tools.sandbox.tool_factory import KNOWN_REPL_LANGUAGES, repl_tool_name

    if _is_ocr_agent(agent):
        return _root_tools(agent)
    planned: Dict[str, str] = {}
    for name in sub_agent_tool_names(getattr(agent, "tool_associations", None) or []):
        planned.setdefault(name, "agent")
    planned.setdefault(FETCH_FILE_TOOL_NAME, "platform")
    silo = getattr(agent, "silo", None)
    if getattr(agent, "silo_id", None) is not None and silo is not None:
        planned.setdefault(build_retriever_tool_name(silo), "platform")
    if getattr(agent, "enable_code_interpreter", False):
        for lang in KNOWN_REPL_LANGUAGES:
            planned.setdefault(repl_tool_name(lang), "platform")
    for name in _a2a_tool_names(agent, set(planned)):
        planned.setdefault(name, "a2a")
    return planned


def compute_effective_tools(agent: Any) -> EffectiveToolsResponse:
    """Pure function of a loaded agent (the repository loads every relation it reads)."""
    merged: Dict[str, EffectiveTool] = {}
    for context, planned in (("root", _root_tools(agent)),
                             *((("sub_agent", _sub_agent_tools(agent)),) if getattr(agent, "is_tool", False) else ())):
        for name, group in planned.items():
            if name in merged:
                merged[name].contexts.append(context)
            else:
                merged[name] = EffectiveTool(name=name, group=group, contexts=[context])

    mcp_configs = [
        EffectiveMcpConfig(config_id=a.mcp.config_id, name=a.mcp.name)
        for a in getattr(agent, "mcp_associations", None) or [] if a.mcp is not None
    ]
    cfg, policy_status = tool_authorization_status(agent)
    row = tool_authorization_row(agent)
    policy = None
    if row is not None:
        policy = EffectiveToolsPolicy(
            middleware_id=row.middleware_id, name=row.name,
            mode=cfg.mode if cfg else None, default=cfg.default if cfg else None)

    hitl_names = tools_needing_approval(agent)
    compiled = cfg.compiled if cfg is not None else None
    for tool in merged.values():
        tool.hitl = tool.name in hitl_names
        if cfg is not None and compiled is not None:
            rule = cfg.tools.get(tool.name)
            if not is_offered(compiled, tool.name):
                tool.status = "denied"
            elif rule is not None and rule.args and tool.group != "server":  # server rules never carry arguments
                tool.status = "restricted"
            else:
                tool.status = "allowed"

    orphan: List[str] = []
    unverified: List[str] = []
    reserved_rules: List[str] = []
    if cfg is not None:
        reserved_names = reserved_names_for(
            agent, getattr(agent, "tool_associations", None) or [], _a2a_base_names(agent))
        for key in cfg.tools:
            if key in merged:
                continue
            reserved = key in reserved_names or is_reserved_tool_name_shape(key)
            if reserved:
                reserved_rules.append(key)
            if mcp_configs and not reserved and not key.lower().startswith("server:"):
                unverified.append(key)
            else:
                orphan.append(key)

    return EffectiveToolsResponse(
        agent_id=agent.agent_id, policy=policy, policy_status=policy_status, tools=list(merged.values()),
        mcp_configs=mcp_configs, orphan_rules=sorted(orphan), unverified_rules=sorted(unverified),
        reserved_rule_names=sorted(reserved_rules),
    )
