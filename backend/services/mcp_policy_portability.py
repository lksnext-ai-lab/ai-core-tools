"""Preflight MCP policy references without connecting to imported servers."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, TypeVar
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy.orm import Session

from core.export_constants import CURRENT_EXPORT_VERSION, MCP_POLICY_EXPORT_VERSION, MCP_PROFILE_EXPORT_VERSION
from models.agent import AgentMCP, MCP_TOOLS_MODE_NONE, MCP_TOOLS_MODE_PROFILES
from models.mcp_config import MCPConfig
from repositories.agent_repository import AgentRepository
from repositories.mcp_config_repository import MCPConfigRepository
from schemas.export_schemas import (
    ExportAgentMCPRefSchema, ExportAgentSchema, ExportMCPConfigSchema, ExportMCPProfileRefSchema,
    ExportMCPProfileSchema, ExportMetadataSchema,
)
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
    profiles: tuple[ExportMCPProfileRefSchema, ...] = ()
    connection_fingerprint: str | None = None


@dataclass(frozen=True)
class BundledMCPConnection:
    identity: str
    servers: dict
    profiles: dict[str, str]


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


def _validate_profile_link(ref: ExportAgentMCPRefSchema, version: str | None) -> None:
    if version != MCP_PROFILE_EXPORT_VERSION:
        raise MCPPortabilityError("MCP profile references require export version 1.2.0")
    if (ref.tools_mode != MCP_TOOLS_MODE_PROFILES or ref.profile_refs is None
            or ref.allowed_tools is not None or not ref.connection_fingerprint):
        raise MCPPortabilityError("Profiles mode requires explicit profile_refs, a connection identity, and no allowed_tools")
    if not ref.profile_refs:
        raise MCPPortabilityError("Profiles mode requires at least one profile")
    if len({profile.name for profile in ref.profile_refs}) != len(ref.profile_refs):
        raise MCPPortabilityError("A profile is referenced more than once")


def _read_policy(ref: ExportAgentMCPRefSchema, version: str | None) -> tuple[str | None, list[dict[str, str]] | None]:
    if ref.tools_mode == MCP_TOOLS_MODE_PROFILES or ref.profile_refs is not None:
        _validate_profile_link(ref, version)
        return ref.tools_mode, None
    if version == CURRENT_EXPORT_VERSION and not (ref.model_fields_set & {"tools_mode", "allowed_tools", "connection_fingerprint"}):
        return None, None
    if ref.tools_mode not in ("all", "none", "custom") or not ref.connection_fingerprint:
        raise MCPPortabilityError("Missing explicit tool policy or connection identity; re-export the agent")
    if ref.tools_mode != "custom":
        if ref.allowed_tools is not None:
            raise MCPPortabilityError("allowed_tools must be null or omitted outside custom mode")
        return ref.tools_mode, None
    if ref.allowed_tools is None:
        raise MCPPortabilityError("Custom mode requires an explicit allowed_tools list")
    try:
        tools = normalize_tool_refs(tool.model_dump() for tool in ref.allowed_tools)
    except ValueError as exc:
        raise MCPPortabilityError(str(exc)) from exc
    if not tools:
        raise MCPPortabilityError("Custom mode requires at least one tool")
    return ref.tools_mode, tools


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


def _profile_tools(tools: object) -> list[dict[str, str]]:
    try:
        if not isinstance(tools, list):
            raise ValueError("Profile requires an explicit tool list")
        return normalize_tool_refs(tools)
    except ValueError as exc:
        raise MCPPortabilityError(str(exc)) from exc


def profile_fingerprint(tools: list[dict[str, str]]) -> str:
    return sha256(json.dumps(_profile_tools(tools), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_profile_definitions(config: ExportMCPConfigSchema, version: str | None) -> dict[str, list[dict[str, str]]]:
    if version != MCP_PROFILE_EXPORT_VERSION:
        if config.tool_profiles is not None:
            raise MCPPortabilityError("MCP profile definitions require export version 1.2.0")
        return {}
    _, servers = connection_identity(config.config, config.ssl_verify)
    _reject_embedded_credentials(servers)
    definitions = {}
    for profile in config.tool_profiles or []:
        if not profile.name.strip() or profile.name in definitions:
            raise MCPPortabilityError(f"Invalid or duplicate MCP profile name on connection '{config.name}'")
        tools = _profile_tools([tool.model_dump() for tool in profile.tools])
        if not tools:
            raise MCPPortabilityError(f"MCP profile '{profile.name}' on connection '{config.name}' has no tools")
        _validate_server_keys(servers, tools)
        definitions[profile.name] = tools
    return definitions


def _reject_embedded_credentials(servers: dict) -> None:
    auth_headers = {"cookie", "set-cookie", "proxy-authorization", "x-api-key", "x-auth-token"}
    sensitive_query = {*MCPConfigExportService.SENSITIVE_KEYS, "key", "sig", "signature", "x-amz-signature"}
    for connection in (servers, *servers.values()):
        if not isinstance(connection, dict):
            continue
        headers = connection.get("headers")
        if isinstance(headers, dict) and auth_headers.intersection(key.lower() for key in headers):
            raise MCPPortabilityError("Remove embedded MCP authentication headers before copying this connection")
        url = connection.get("url")
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise MCPPortabilityError("Invalid MCP connection URL") from None
        if parsed.username is not None or sensitive_query.intersection(key.lower() for key, _ in parse_qsl(parsed.query)):
            raise MCPPortabilityError("Remove embedded MCP URL credentials before copying this connection")


def _require_matching_profile(ref: ExportMCPProfileRefSchema, fingerprint: str | None) -> None:
    if fingerprint != ref.fingerprint:
        raise _incompatible_profile(ref)


def resolve_profile_ids(
    db: Session, app_id: int, config: MCPConfig, refs: tuple[ExportMCPProfileRefSchema, ...],
) -> list[int]:
    if not refs:
        return []
    _, servers = connection_identity(config.config, config.ssl_verify is not False)
    profiles = {profile.name: profile for profile, _ in MCPConfigRepository.tool_profiles(db, app_id, config.config_id)}
    ids = []
    for ref in refs:
        profile = profiles.get(ref.name)
        if profile is None:
            raise _incompatible_profile(ref)
        tools = _profile_tools(profile.tools)
        _require_matching_profile(ref, profile_fingerprint(tools))
        _validate_server_keys(servers, tools)
        _validate_known_tools(config, tools)
        ids.append(profile.profile_id)
    return ids


def _incompatible_profile(ref: ExportMCPProfileRefSchema) -> MCPPortabilityError:
    return MCPPortabilityError(f"MCP profile '{ref.name}' is unavailable or incompatible on the selected connection")


def agent_mcp_export_version(agents: list[ExportAgentSchema], configs: list[ExportMCPConfigSchema]) -> str:
    if any(config.tool_profiles is not None for config in configs) or any(
        ref.tools_mode == MCP_TOOLS_MODE_PROFILES for agent in agents for ref in agent.agent_mcp_refs
    ):
        return MCP_PROFILE_EXPORT_VERSION
    return MCP_POLICY_EXPORT_VERSION


def export_profile_definitions(db: Session, config: MCPConfig, app_id: int) -> list[ExportMCPProfileSchema]:
    rows = MCPConfigRepository.tool_profiles(db, app_id, config.config_id)
    if not rows:
        return []
    _, servers = connection_identity(config.config, config.ssl_verify is not False)
    definitions = []
    for profile, _ in rows:
        tools = _profile_tools(profile.tools)
        _validate_server_keys(servers, tools)
        try:
            definitions.append(ExportMCPProfileSchema(name=profile.name, tools=tools))
        except ValueError as exc:
            raise MCPPortabilityError(f"Invalid profile definition on MCP connection '{config.name}'") from exc
    return definitions


def export_mcp_reference(db: Session, association: AgentMCP, app_id: int) -> ExportAgentMCPRefSchema:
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
        if association.tools_mode == MCP_TOOLS_MODE_PROFILES:
            ids = AgentRepository.get_mcp_profile_ids(db, association.agent_id).get(config.config_id, [])
            rows = MCPConfigRepository.tool_profiles(db, app_id, config.config_id, ids)
            if len(rows) != len(ids):
                raise MCPPortabilityError("An assigned MCP profile is missing from this connection")
            ref.profile_refs = []
            for profile, _ in rows:
                tools = _profile_tools(profile.tools)
                _validate_server_keys(servers, tools)
                _validate_known_tools(config, tools)
                ref.profile_refs.append(ExportMCPProfileRefSchema(name=profile.name, fingerprint=profile_fingerprint(tools)))
        _, tools = _read_policy(ref, MCP_PROFILE_EXPORT_VERSION)
        _validate_server_keys(servers, tools)
        _validate_known_tools(config, tools)
        return ref
    except MCPPortabilityError as exc:
        raise MCPPortabilityError(f"MCP connection '{config.name}': {exc}") from exc
    except ValueError as exc:
        raise MCPPortabilityError(f"MCP connection '{config.name}': repair the agent's tool policy before exporting") from exc


def _plan_binding(
    ref: ExportAgentMCPRefSchema,
    bundled: dict[str, BundledMCPConnection],
    version: str | None,
    find_existing: Callable[[str], MCPConfig | None] | None,
    db: Session | None,
) -> MCPBinding:
    mode, tools = _read_policy(ref, version)
    config_id = None
    existing = None
    bundle = bundled.get(ref.mcp_name)
    if bundle is not None:
        identity, servers = bundle.identity, bundle.servers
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
    profiles = tuple(ref.profile_refs or ())
    _validate_profile_references(profiles, bundle, existing, db)
    return MCPBinding(ref.mcp_name, config_id, mode, tools, profiles, ref.connection_fingerprint)


def _validate_profile_references(
    profiles: tuple[ExportMCPProfileRefSchema, ...], bundle: BundledMCPConnection | None,
    existing: MCPConfig | None, db: Session | None,
) -> None:
    if not profiles:
        return
    if bundle is not None:
        for profile in profiles:
            _require_matching_profile(profile, bundle.profiles.get(profile.name))
    elif db is not None and existing is not None:
        resolve_profile_ids(db, existing.app_id, existing, profiles)
    else:
        raise MCPPortabilityError("Cannot resolve MCP profiles without the destination connection")


def _plan_agent(
    agent: ExportAgentSchema,
    bundled: dict[str, BundledMCPConnection],
    version: str | None,
    find_existing: Callable[[str], MCPConfig | None] | None,
    db: Session | None,
) -> list[MCPBinding]:
    if version in (MCP_POLICY_EXPORT_VERSION, MCP_PROFILE_EXPORT_VERSION) and "agent_mcp_refs" not in agent.model_fields_set:
        raise MCPPortabilityError(f"Agent '{agent.name}' is missing agent_mcp_refs; re-export the agent")
    bindings = []
    seen = set()
    for ref in agent.agent_mcp_refs:
        name = ref.mcp_name
        try:
            if name in seen:
                raise MCPPortabilityError("Connection is referenced more than once")
            seen.add(name)
            if ref.tools_mode == MCP_TOOLS_MODE_NONE and version in (MCP_POLICY_EXPORT_VERSION, MCP_PROFILE_EXPORT_VERSION):
                # The retired None mode granted no tools: the equivalent today is not linking the connection.
                if ref.allowed_tools is not None or ref.profile_refs is not None:
                    raise MCPPortabilityError("A link without tools cannot carry a tool selection")
                continue
            bindings.append(_plan_binding(ref, bundled, version, find_existing, db))
        except MCPPortabilityError as exc:
            raise MCPPortabilityError(f"Agent '{agent.name}', MCP connection '{name}': {exc}") from exc
    return bindings


def plan_mcp_bindings(
    agents: list[ExportAgentSchema],
    configs: list[ExportMCPConfigSchema],
    version: str | None,
    find_existing: Callable[[str], MCPConfig | None] | None = None,
    *,
    db: Session | None = None,
) -> list[list[MCPBinding]]:
    bundled = {}
    for config in configs:
        if config.name in bundled:
            raise MCPPortabilityError(f"Duplicate bundled MCP connection '{config.name}'; re-export with unique names")
        identity, servers = connection_identity(config.config, config.ssl_verify)
        definitions = read_profile_definitions(config, version)
        bundled[config.name] = BundledMCPConnection(
            identity, servers, {name: profile_fingerprint(tools) for name, tools in definitions.items()},
        )

    return [_plan_agent(agent, bundled, version, find_existing, db) for agent in agents]


ImportResult = TypeVar("ImportResult")


def run_mcp_import(session: Session, operation: Callable[[Session], ImportResult]) -> ImportResult:
    """Contain dependency importers' commits within one outer savepoint."""
    with session.begin_nested(), Session(bind=session.connection(), join_transaction_mode="create_savepoint") as scoped:
        result = operation(scoped)
        scoped.commit()
    session.expire_all()
    session.commit()
    return result