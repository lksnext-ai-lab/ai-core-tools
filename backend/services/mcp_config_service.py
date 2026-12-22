from typing import Optional, List, Any
from copy import deepcopy
from hashlib import sha256
from urllib.parse import parse_qsl, unquote, urlsplit
from anyio import CapacityLimiter
from anyio.lowlevel import RunVar
from models.mcp_config import MCPConfig, MCPToolProfile
from repositories.mcp_config_repository import MCPConfigRepository
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from datetime import UTC, datetime
import json
import asyncio
from pydantic import ValidationError
from schemas.mcp_config_schemas import (
    MCPConfigListItemSchema, MCPConfigDetailSchema, CreateUpdateMCPConfigSchema,
    MCPConfigCatalogSchema, MCPCatalogServerSchema, MCPCatalogToolSchema,
    CreateUpdateMCPToolProfileSchema, MCPToolProfileDetailSchema,
)
from langchain_mcp_adapters.client import MultiServerMCPClient
from utils.logger import get_logger
from utils.mcp_ssl_utils import inject_ssl_config

# httpx is an optional dependency used by the MCP client.  It may not be
# installed in lightweight test environments, so import lazily.
try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover - ci environments sometimes omit this lib
    httpx = None

logger = get_logger(__name__)

_DISCOVERY_TIMEOUT = 30.0
_CATALOG_CONCURRENCY = 4
_catalog_limiter: RunVar[CapacityLimiter] = RunVar("mcp_catalog_limiter")
_LIVE_TRANSPORTS = ("http", "sse", "streamable_http", "streamable-http")


class MCPCatalogConfigChangedError(Exception):
    """The saved configuration changed before its discovery could be published."""


class MCPProfileNotFoundError(Exception):
    pass


class MCPProfileConflictError(Exception):
    pass


class MCPDestinationReviewRequiredError(ValueError):
    """An in-place destination change would reuse a restricted selection."""


def _server_entries(config: Any) -> dict[str, Any]:
    try:
        entries = json.loads(config) if isinstance(config, str) else config
    except ValueError:
        return {}
    return entries if isinstance(entries, dict) else {}


def ensure_mcp_destination_change_safe(db: Session, config: MCPConfig, replacement: Any) -> None:
    """Reject a change under any selected key; the caller holds the connection row lock."""
    previous, proposed = _server_entries(config.config), _server_entries(replacement)
    changed = {key for key in previous.keys() | proposed.keys() if previous.get(key) != proposed.get(key)}
    if changed and any(
        isinstance(ref, dict) and isinstance(ref.get("server"), str) and ref["server"] in changed
        for refs in MCPConfigRepository.restricted_tool_refs(db, config) for ref in refs
    ):
        raise MCPDestinationReviewRequiredError(
            "Review and clear restricted tool selections for changed MCP server entries before replacing them"
        )


def _new_mcp_client(connections: dict[str, Any], ssl_verify: bool) -> MultiServerMCPClient:
    return MultiServerMCPClient(connections=inject_ssl_config(deepcopy(connections), ssl_verify))


def _is_live_connection(connection: dict[str, Any]) -> bool:
    url = connection.get("url")
    return (
        connection.get("transport") in _LIVE_TRANSPORTS
        and isinstance(url, str)
        and url.lower().startswith(("https://", "http://"))
        and not {"command", "playwright"}.intersection(connection)
    )


def _connection_identity(config: MCPConfig) -> str:
    payload = json.dumps(
        [config.app_id, config.config_id, config.config, config.ssl_verify], sort_keys=True,
    )
    return sha256(payload.encode()).hexdigest()


def _url_sensitive_values(url: Any) -> set[str]:
    if not isinstance(url, str):
        return set()
    values = {url}
    try:
        parsed = urlsplit(url)
        values.update(value for value in (parsed.username, parsed.password) if value)
        values.update(value for _, value in parse_qsl(parsed.query))
    except ValueError:
        pass
    return values


def _connection_strings(field_value: Any) -> set[str]:
    if isinstance(field_value, dict):
        field_value = list(field_value.values())
    entries = field_value if isinstance(field_value, list) else [field_value]
    return {entry for entry in entries if isinstance(entry, str) and entry}


def _saved_sensitive_values(connection: dict[str, Any]) -> set[str]:
    values = _url_sensitive_values(connection.get("url"))
    for field in ("headers", "env", "auth", "args", "command", "cwd"):
        for value in _connection_strings(connection.get(field)):
            values.add(value)
            if value.lower().startswith(("bearer ", "basic ")):
                values.add(value.split(maxsplit=1)[-1])
            if "=" in value:
                values.add(value.partition("=")[2])
    return {variant for value in values if value for variant in (value, unquote(value))}


def _read_published_servers(snapshot: Any, identity: str) -> dict[str, MCPCatalogServerSchema]:
    if not isinstance(snapshot, dict) or snapshot.get("identity") != identity:
        return {}
    raw_servers = snapshot.get("servers")
    if not isinstance(raw_servers, list):
        return {}
    try:
        servers = [MCPCatalogServerSchema.model_validate(raw) for raw in raw_servers]
    except ValidationError:
        return {}
    return {server.server: server for server in servers if server.source == "published"}


def get_published_tool_names(config: MCPConfig) -> dict[str, set[str]]:
    """Return exact names only for current saved servers with conclusive results."""
    return {
        key: {tool.name for tool in server.tools}
        for key, server in _read_published_servers(config.tools_catalog, _connection_identity(config)).items()
        if server.status in {"complete", "empty"}
    }


def _catalog_result(
    config_id: int, servers: list[MCPCatalogServerSchema], published_at: datetime | None = None,
) -> MCPConfigCatalogSchema:
    statuses = {server.status for server in servers}
    if statuses & {"complete", "empty"} and statuses & {"failed", "unpublished"}:
        status = "partial"
    elif "failed" in statuses:
        status = "failed"
    elif "unpublished" in statuses:
        status = "unpublished"
    elif "complete" in statuses:
        status = "complete"
    else:
        status = "empty"
    return MCPConfigCatalogSchema(
        config_id=config_id, status=status, servers=servers, published_at=published_at,
    )


async def _discover_catalog_server(
    result: MCPCatalogServerSchema, connection: dict[str, Any], ssl_verify: bool,
) -> None:
    limiter = _catalog_limiter.get(None)
    if limiter is None:
        limiter = CapacityLimiter(_CATALOG_CONCURRENCY)
        _catalog_limiter.set(limiter)
    try:
        async with asyncio.timeout(_DISCOVERY_TIMEOUT), limiter:
            if connection.get("transport") == "streamable-http":
                connection = {**connection, "transport": "streamable_http"}
            client = _new_mcp_client({result.server: connection}, ssl_verify)
            tools = await client.get_tools(server_name=result.server)
        sensitive_values = _saved_sensitive_values(connection)
        for tool in tools:
            name, description = tool.name, tool.description or ""
            if any(value in name for value in sensitive_values):
                continue
            if any(value in description for value in sensitive_values):
                description = ""
            result.tools.append(MCPCatalogToolSchema(name=name, description=description[:1000]))
        result.status = "complete" if result.tools else "empty"
    except Exception:
        result.tools.clear()
        result.status = "failed"


async def _catalog_servers(
    connections: dict[str, Any], published: dict[str, MCPCatalogServerSchema],
    ssl_verify: bool, publish: bool,
) -> list[MCPCatalogServerSchema]:
    servers = []
    discoveries = []
    for server, connection in connections.items():
        if not isinstance(connection, dict):
            servers.append(MCPCatalogServerSchema(server=server, source="live", status="failed"))
            continue
        live = _is_live_connection(connection)
        if live or publish:
            source = "live" if live else "published"
            result = MCPCatalogServerSchema(server=server, source=source, status="failed")
            servers.append(result)
            discoveries.append(_discover_catalog_server(result, connection, ssl_verify))
        else:
            servers.append(published.get(server) or MCPCatalogServerSchema(
                server=server, source="published", status="unpublished",
            ))
    await asyncio.gather(*discoveries)
    return servers


class MCPConfigService:
    @staticmethod
    def list_tool_profiles(
        db: Session, app_id: int, config_id: int, profile_id: int | None = None,
    ) -> list[MCPToolProfileDetailSchema]:
        if MCPConfigRepository.get_by_id_and_app_id(db, config_id, app_id) is None:
            raise MCPProfileNotFoundError
        rows = MCPConfigRepository.tool_profiles(db, app_id, config_id, None if profile_id is None else [profile_id])
        if profile_id is not None and not rows:
            raise MCPProfileNotFoundError
        return [MCPConfigService._profile_detail(profile, count) for profile, count in rows]

    @staticmethod
    def _profile_detail(profile: MCPToolProfile, count: int) -> MCPToolProfileDetailSchema:
        return MCPToolProfileDetailSchema(
            config_id=profile.config_id, profile_id=profile.profile_id,
            name=profile.name, tools=profile.tools, usage_count=count,
        )

    @staticmethod
    async def save_tool_profile(
        db: Session, app_id: int, config_id: int, data: CreateUpdateMCPToolProfileSchema,
        profile_id: int | None = None,
    ) -> MCPToolProfileDetailSchema:
        config = MCPConfigRepository.get_by_id_and_app_id(db, config_id, app_id)
        if config is None:
            raise MCPProfileNotFoundError
        if profile_id is not None:
            MCPConfigService.list_tool_profiles(db, app_id, config_id, profile_id)
        identity = _connection_identity(config)
        catalog = await MCPConfigService.get_tools_catalog(db, app_id, config_id) if data.tools else None
        config = MCPConfigRepository.lock_configs(db, app_id, {config_id}).get(config_id)
        if config is None:
            raise MCPProfileNotFoundError
        if _connection_identity(config) != identity:
            raise MCPProfileConflictError("MCP configuration changed; reload the catalog and review the selection")

        tools = {(server.server, tool.name) for server in (catalog.servers if catalog else [])
                 if server.source == "live" and server.status == "complete" for tool in server.tools}
        tools.update((server, name) for server, names in get_published_tool_names(config).items() for name in names)
        if any((ref.server, ref.tool) not in tools for ref in data.tools):
            raise ValueError("Profile tools must match the current MCP catalog")

        count = 0
        if profile_id is None:
            profile = MCPToolProfile(config_id=config_id)
        else:
            rows = MCPConfigRepository.tool_profiles(db, app_id, config_id, [profile_id])
            if not rows:
                raise MCPProfileNotFoundError
            profile, count = rows[0]
        profile.name = data.name
        profile.tools = [ref.model_dump() for ref in data.tools]
        db.add(profile)
        try:
            db.flush()
            result = MCPConfigService._profile_detail(profile, count)
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise MCPProfileConflictError("A profile with this name already exists on the connection") from exc
        return result

    @staticmethod
    def delete_tool_profile(db: Session, app_id: int, config_id: int, profile_id: int) -> None:
        if not MCPConfigRepository.lock_configs(db, app_id, {config_id}):
            raise MCPProfileNotFoundError
        rows = MCPConfigRepository.tool_profiles(db, app_id, config_id, [profile_id])
        if not rows:
            raise MCPProfileNotFoundError
        profile, count = rows[0]
        if count:
            raise MCPProfileConflictError("MCP tool profile is assigned to an agent")
        db.delete(profile)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise MCPProfileConflictError("MCP tool profile is assigned to an agent") from exc

    @staticmethod
    def list_mcp_configs(db: Session, app_id: int) -> List[MCPConfigListItemSchema]:
        """Get all MCP configs for a specific app as list items"""
        configs = MCPConfigRepository.get_all_by_app_id(db, app_id)
        
        result = []
        for config in configs:
            result.append(MCPConfigListItemSchema(
                config_id=config.config_id,
                name=config.name,
                description=config.description or "",
                created_at=config.create_date
            ))
        
        return result

    @staticmethod
    def get_mcp_config_detail(db: Session, app_id: int, config_id: int) -> Optional[MCPConfigDetailSchema]:
        """Get detailed information about a specific MCP config"""
        if config_id == 0:
            # New MCP config
            return MCPConfigDetailSchema(
                config_id=0,
                name="",
                description="",
                config="{}",
                ssl_verify=True,
                created_at=None
            )
        
        # Existing MCP config
        config = MCPConfigRepository.get_by_id_and_app_id(db, config_id, app_id)
        
        if not config:
            return None
        
        # Serialize config to JSON string if it's a dict
        config_str = json.dumps(config.config) if isinstance(config.config, dict) else config.config
        
        return MCPConfigDetailSchema(
            config_id=config.config_id,
            name=config.name,
            description=config.description or "",
            config=config_str,
            ssl_verify=config.ssl_verify if config.ssl_verify is not None else True,
            created_at=config.create_date
        )

    @staticmethod
    def create_or_update_mcp_config(
        db: Session, 
        app_id: int, 
        config_id: int, 
        config_data: CreateUpdateMCPConfigSchema
    ) -> MCPConfig:
        """Create a new MCP config or update an existing one"""
        if config_id == 0:
            # Create new MCP config
            config = MCPConfig()
            config.app_id = app_id
            config.create_date = datetime.now()
        else:
            # Update existing MCP config
            config = MCPConfigRepository.lock_configs(db, app_id, {config_id}).get(config_id)
            
            if not config:
                return None
        
        # Parse config JSON field
        try:
            replacement = json.loads(config_data.config) if isinstance(config_data.config, str) else config_data.config
        except json.JSONDecodeError:
            replacement = {}

        if config_id != 0:
            ensure_mcp_destination_change_safe(db, config, replacement)
        config.name = config_data.name
        config.description = config_data.description
        config.ssl_verify = config_data.ssl_verify
        config.config = replacement
        
        # Use repository to save
        if config_id == 0:
            return MCPConfigRepository.create(db, config)
        else:
            return MCPConfigRepository.update(db, config)

    @staticmethod
    def delete_mcp_config(db: Session, app_id: int, config_id: int) -> bool:
        """Delete an MCP config"""
        return MCPConfigRepository.delete_by_id_and_app_id(db, config_id, app_id)

    @staticmethod
    async def get_tools_catalog(
        db: Session, app_id: int, config_id: int, *, publish: bool = False,
    ) -> MCPConfigCatalogSchema | None:
        """Discover with saved credentials only; never delegate a caller's token to MCP."""
        config = MCPConfigRepository.get_by_id_and_app_id(db, config_id, app_id)
        if config is None:
            return None
        try:
            connections = config.to_connection_dict()
        except ValueError:
            return MCPConfigCatalogSchema(config_id=config_id, status="failed", servers=[])
        if not isinstance(connections, dict):
            return MCPConfigCatalogSchema(config_id=config_id, status="failed", servers=[])

        identity = _connection_identity(config)
        published = _read_published_servers(config.tools_catalog, identity)
        published_at = config.tools_catalog_updated_at if published else None
        servers = await _catalog_servers(connections, published, config.ssl_verify is not False, publish)
        snapshot = [server.model_dump() for server in servers if server.source == "published"] if publish else []
        if snapshot:
            current = MCPConfigRepository.lock_for_catalog_publish(db, app_id, config_id)
            if current is None or _connection_identity(current) != identity:
                raise MCPCatalogConfigChangedError
            published_at = datetime.now(UTC).replace(tzinfo=None)
            current.tools_catalog = {"identity": identity, "servers": snapshot}
            current.tools_catalog_updated_at = published_at
            db.commit()
        return _catalog_result(config_id, servers, published_at)

    @staticmethod
    async def test_connection(db: Session, app_id: int, config_id: int) -> dict:
        """Test connection to MCP server and list tools"""
        config = MCPConfigRepository.get_by_id_and_app_id(db, config_id, app_id)
        if not config:
            return {"status": "error", "message": "MCP config not found"}
            
        connection_config = config.to_connection_dict()
        ssl_verify = config.ssl_verify if config.ssl_verify is not None else True
        return await MCPConfigService.test_connection_with_config(connection_config, ssl_verify=ssl_verify)

    @staticmethod
    async def test_connection_with_config(connection_config: dict, ssl_verify: bool = True) -> dict:
        """Test connection to MCP server with provided config.

        We perform a few extra sanity checks up front so that users see a clear
        error message instead of a wrapped exception from the underlying
        `MultiServerMCPClient`.  The library tends to raise generic exceptions
        (often during the "register action" step) which end up buried inside
        ``str(e)``; callers would only see "Error testing MCP connection" in the
        UI.  That's exactly what the user reported in the bug – the real
        problem (e.g. missing url, malformed server entry, authentication
        failure) was being wrapped and lost.  The changes below add:

        * explicit validation of the connection dict structure
        * early feedback when required fields (url/playwright command) are
          missing
        * specialized handling of common httpx/network errors
        * unwrapping of ``__cause__``/``__context__`` chains so the underlying
          message is included
        * pattern matching for "register"/"action" phrases so we can add a
          hint about tool registration problems
        """
        # Basic sanity checks before even instantiating the client
        if not connection_config:
            return {
                "status": "error",
                "message": "Configuration must contain at least one MCP server entry"
            }

        if not isinstance(connection_config, dict):
            return {"status": "error", "message": "MCP configuration must be a JSON object"}

        # each server entry should itself be a dict with either a url or a
        # playwright command; try to catch the most common misconfigurations
        for name, cfg in connection_config.items():
            if not isinstance(cfg, dict):
                return {
                    "status": "error",
                    "message": f"MCP server '{name}' configuration must be an object/dictionary"
                }
            if 'url' not in cfg and 'playwright' not in cfg and 'command' not in cfg:
                return {
                    "status": "error",
                    "message": (
                        f"MCP server '{name}' missing required 'url' or 'playwright' command"
                    )
                }

        client = None
        try:
            # instantiating the client may itself raise if the config is
            # syntactically invalid; capture those messages explicitly
            try:
                client = _new_mcp_client(connection_config, ssl_verify)
            except Exception as e:
                base_msg = str(e)
                return {"status": "error", "message": f"Invalid MCP configuration: {base_msg}"}

            # Get tools with timeout
            try:
                tools = await asyncio.wait_for(client.get_tools(), timeout=_DISCOVERY_TIMEOUT)
            except asyncio.TimeoutError:
                return {
                    "status": "error",
                    "message": "Connection timeout: MCP server did not respond within 30 seconds"
                }

            # Format tools for display
            tool_list = []
            for tool in tools:
                args_schema = {}
                if tool.args_schema:
                    if hasattr(tool.args_schema, 'schema'):
                        args_schema = tool.args_schema.schema()
                    elif isinstance(tool.args_schema, dict):
                        args_schema = tool.args_schema
                    else:
                        args_schema = str(tool.args_schema)

                tool_list.append({
                    "name": tool.name,
                    "description": tool.description,
                    "args": args_schema
                })

            return {
                "status": "success",
                "message": f"Successfully connected. Found {len(tools)} tools.",
                "tools": tool_list
            }
        except Exception as e:
            import traceback

            def _flatten_exceptions(exc) -> list:
                """Recursively collect leaf exceptions from ExceptionGroup trees."""
                if isinstance(exc, BaseExceptionGroup):
                    leaves = []
                    for sub in exc.exceptions:
                        leaves.extend(_flatten_exceptions(sub))
                    return leaves
                return [exc]

            def _friendly_message(exc) -> str:
                """Return a human-readable message for a single exception."""
                # McpError "Session terminated" is raised by the MCP library when
                # the server returns HTTP 404 for the MCP endpoint.  The library
                # swallows the HTTP status and raises this synthetic error instead,
                # so we must pattern-match on the message text.
                try:
                    from mcp.shared.exceptions import McpError as _McpError
                    if isinstance(exc, _McpError):
                        msg = str(exc).lower()
                        if "session terminated" in msg:
                            return (
                                "MCP session terminated immediately after connecting. "
                                "The server returned HTTP 404 — the MCP endpoint URL "
                                "is likely wrong. Check the URL in your config "
                                "(e.g. it should end with /mcp, /sse or similar "
                                "depending on the transport type)."
                            )
                        return f"MCP protocol error: {exc}"
                except ImportError:
                    pass

                if httpx is not None:
                    if isinstance(exc, httpx.HTTPStatusError):
                        code = exc.response.status_code
                        hints = {
                            401: "Authentication required — check the API key or token in your MCP config headers.",
                            403: "Access forbidden — the API key/token does not have permission.",
                            404: "MCP endpoint not found — verify the URL in your config.",
                            503: "MCP server unavailable — it may be down or overloaded.",
                        }
                        hint = hints.get(code, "")
                        return (
                            f"MCP server returned HTTP {code} for {exc.request.url}"
                            + (f": {hint}" if hint else "")
                        )
                    if isinstance(exc, httpx.ConnectError):
                        return f"Unable to reach MCP server ({exc}). Check that the URL is correct and the server is running."
                    if isinstance(exc, httpx.TimeoutException):
                        return "Connection timed out reaching the MCP server."
                return str(exc)

            leaves = _flatten_exceptions(e)
            if leaves and leaves != [e]:
                # ExceptionGroup was unwrapped — build a clear summary
                messages = [_friendly_message(leaf) for leaf in leaves]
                if len(messages) == 1:
                    err_msg = messages[0]
                else:
                    err_msg = "; ".join(f"[{i+1}] {m}" for i, m in enumerate(messages))
            else:
                err_msg = _friendly_message(e)

            # Additional pattern hints
            if 'register' in err_msg.lower() and 'action' in err_msg.lower():
                err_msg += " — Check that the MCP server is returning valid action schemas."

            error_details = traceback.format_exc()
            logger.error(f"Error testing MCP connection: {err_msg}")
            logger.error(f"Full traceback: {error_details}")
            return {
                "status": "error",
                "message": err_msg,
                "details": error_details if logger.level <= 10 else None
            }
        finally:
            # As of langchain-mcp-adapters 0.1.0, MultiServerMCPClient doesn't need manual cleanup
            # The client is managed internally by the library
            pass