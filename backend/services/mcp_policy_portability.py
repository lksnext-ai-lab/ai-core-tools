"""Preflight MCP policy references without connecting to imported servers."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, TypeVar

from sqlalchemy.orm import Session

from core.export_constants import CURRENT_EXPORT_VERSION, MCP_POLICY_EXPORT_VERSION
from models.agent import MCP_TOOLS_MODE_PROFILES
from models.mcp_config import MCPConfig
from repositories.mcp_config_repository import MCPConfigRepository
from schemas.export_schemas import ExportAgentMCPRefSchema, ExportAgentSchema, ExportMCPConfigSchema, ExportMetadataSchema
from schemas.agent_schemas import McpToolRefSchema
from services.mcp_config_export_service import MCPConfigExportService
from services.mcp_config_service import get_published_tool_names
from tools.mcp_tool_policy import normalize_tool_refs


class MCPPortabilityError(ValueError):
    """An MCP policy or connection cannot be copied safely."""


@dataclass(frozen=True)
class MCPBinding:
    name: str
    config_id: int | None
    mode: str | None
    tools: list[dict[str, str]] | None


@dataclass(frozen=True)
class PreparedMCPImport:
    plans: list[list[MCPBinding]]
    config_ids: dict[str, int] | None = None


def mcp_policy_version(metadata: ExportMetadataSchema) -> str | None:
    return metadata.export_version if "export_version" in metadata.model_fields_set else None


def find_unique_mcp_connection(db: Session, name: str, app_id: int, *, lock: bool = False) -> MCPConfig | None:
    configs = MCPConfigRepository.find_by_name(db, name, app_id, lock=lock)
    if len(configs) > 1:
        raise MCPPortabilityError(f"More than one MCP connection is named '{name}'; give each connection a unique name")
    return configs[0] if configs else None


def connection_identity(config: Any, ssl_verify: bool) -> tuple[str, dict]:
    try:
        servers = json.loads(config) if isinstance(config, str) else config
        if servers is None:
            servers = {}
        if not isinstance(servers, dict):
            raise ValueError
        sanitized = MCPConfigExportService.sanitize_connections(servers)
        encoded = json.dumps([sanitized, ssl_verify], sort_keys=True, separators=(",", ":"))
    except (ValueError, TypeError) as exc:
        raise MCPPortabilityError("Invalid MCP connection JSON; fix the connection and export it again") from exc
    return sha256(encoded.encode()).hexdigest(), sanitized


def _read_policy(ref: ExportAgentMCPRefSchema, legacy: bool) -> tuple[str | None, list[dict[str, str]] | None]:
    if legacy and not (ref.model_fields_set & {"tools_mode", "allowed_tools", "connection_fingerprint"}):
        return None, None
    if ref.tools_mode not in ("all", "none", "custom") or not ref.connection_fingerprint:
        raise MCPPortabilityError("Missing explicit tool policy or connection identity; re-export the agent")
    if ref.tools_mode != "custom":
        if ref.allowed_tools is not None:
            raise MCPPortabilityError("allowed_tools must be null or omitted outside custom mode")
        return ref.tools_mode, None
    if ref.allowed_tools is None:
        raise MCPPortabilityError("Custom mode requires an explicit allowed_tools list (which can be empty)")
    try:
        return ref.tools_mode, normalize_tool_refs(tool.model_dump() for tool in ref.allowed_tools)
    except ValueError as exc:
        raise MCPPortabilityError(str(exc)) from exc


def _validate_server_keys(servers: dict, tools: list[dict[str, str]] | None) -> None:
    for tool in tools or []:
        if not isinstance(servers.get(tool["server"]), dict):
            raise MCPPortabilityError(
                f"Server key {tool['server']!r} for tool {tool['tool']!r} is missing; review the selection and re-export"
            )


def _validate_known_tools(config: MCPConfig, tools: list[dict[str, str]] | None) -> None:
    if not tools:
        return
    known = get_published_tool_names(config)
    for ref in tools:
        server, tool = ref["server"], ref["tool"]
        if server in known and tool not in known[server]:
            raise MCPPortabilityError(f"Original tool {tool!r} is missing from server {server!r}; review the selection and re-export")


def export_mcp_reference(association: Any, app_id: int) -> ExportAgentMCPRefSchema:
    if association.tools_mode == MCP_TOOLS_MODE_PROFILES:
        raise MCPPortabilityError("MCP profile policies cannot be exported yet")
    config = association.mcp
    if config is None or config.app_id != app_id:
        raise MCPPortabilityError(f"MCP connection {association.config_id} is missing from this App; repair the agent link")
    try:
        identity, servers = connection_identity(config.config, config.ssl_verify is not False)
        ref = ExportAgentMCPRefSchema(
            mcp_name=config.name,
            connection_fingerprint=identity,
            tools_mode=association.tools_mode,
            allowed_tools=([McpToolRefSchema.model_validate(tool) for tool in association.allowed_tools]
                           if isinstance(association.allowed_tools, list) else None),
        )
        _, tools = _read_policy(ref, legacy=False)
        _validate_server_keys(servers, tools)
        _validate_known_tools(config, tools)
        return ref
    except MCPPortabilityError as exc:
        raise MCPPortabilityError(f"MCP connection '{config.name}': {exc}") from exc
    except ValueError as exc:
        raise MCPPortabilityError(f"MCP connection '{config.name}': repair the agent's tool policy before exporting") from exc


def _plan_binding(
    ref: ExportAgentMCPRefSchema,
    bundled: dict[str, tuple[str, dict]],
    legacy: bool,
    find_existing: Callable[[str], MCPConfig | None] | None,
) -> MCPBinding:
    mode, tools = _read_policy(ref, legacy)
    config_id = None
    existing = None
    if ref.mcp_name in bundled:
        identity, servers = bundled[ref.mcp_name]
    else:
        existing = find_existing(ref.mcp_name) if find_existing else None
        if existing is None:
            raise MCPPortabilityError("Connection not found; include it in the import or restore it in the destination App")
        config_id = existing.config_id
        identity, servers = connection_identity(existing.config, existing.ssl_verify is not False)
    if mode is not None and ref.connection_fingerprint != identity:
        raise MCPPortabilityError("Connection is incompatible; restore the original connection or re-export after reviewing permissions")
    _validate_server_keys(servers, tools)
    if existing is not None:
        _validate_known_tools(existing, tools)
    return MCPBinding(ref.mcp_name, config_id, mode, tools)


def _plan_agent(
    agent: ExportAgentSchema,
    bundled: dict[str, tuple[str, dict]],
    version: str | None,
    find_existing: Callable[[str], MCPConfig | None] | None,
) -> list[MCPBinding]:
    if version == MCP_POLICY_EXPORT_VERSION and "agent_mcp_refs" not in agent.model_fields_set:
        raise MCPPortabilityError(f"Agent '{agent.name}' is missing agent_mcp_refs; re-export the agent")
    bindings = []
    seen = set()
    for ref in agent.agent_mcp_refs:
        name = ref.mcp_name
        try:
            if name in seen:
                raise MCPPortabilityError("Connection is referenced more than once")
            seen.add(name)
            bindings.append(_plan_binding(ref, bundled, version == CURRENT_EXPORT_VERSION, find_existing))
        except MCPPortabilityError as exc:
            raise MCPPortabilityError(f"Agent '{agent.name}', MCP connection '{name}': {exc}") from exc
    return bindings


def plan_mcp_bindings(
    agents: list[ExportAgentSchema],
    configs: list[ExportMCPConfigSchema],
    version: str | None,
    find_existing: Callable[[str], MCPConfig | None] | None = None,
) -> list[list[MCPBinding]]:
    bundled = {}
    for config in configs:
        if config.name in bundled:
            raise MCPPortabilityError(f"Duplicate bundled MCP connection '{config.name}'; re-export with unique names")
        bundled[config.name] = connection_identity(config.config, config.ssl_verify)

    return [_plan_agent(agent, bundled, version, find_existing) for agent in agents]


ImportResult = TypeVar("ImportResult")


def run_mcp_import(session: Session, operation: Callable[[Session], ImportResult]) -> ImportResult:
    """Contain dependency importers' commits within one outer savepoint."""
    with session.begin_nested(), Session(bind=session.connection(), join_transaction_mode="create_savepoint") as scoped:
        result = operation(scoped)
        scoped.commit()
    session.expire_all()
    session.commit()
    return result