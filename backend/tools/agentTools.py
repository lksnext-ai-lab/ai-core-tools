from langchain.messages import HumanMessage, SystemMessage, AnyMessage
from langchain.agents import create_agent as create_langchain_agent, AgentState
from langchain.agents.middleware import HumanInTheLoopMiddleware
from utils.schema_utils import sanitize_identifier, ensure_json_schema_types
from models.agent import Agent, DEFAULT_AGENT_TEMPERATURE, DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
from models.silo import Silo
from langchain.tools import BaseTool, tool
from tools.outputParserTools import get_parser_model_by_id
from tools.aiServiceTools import get_llm, get_output_parser
from utils.db_errors import sqlstate
from utils.service_lifecycle import ServiceRetiredError
from tools.ai.fileTools import fetch_file_in_base64
from tools.ai.workspaceTools import create_download_url_tool
from typing import Any, NamedTuple, Optional, Dict, List, Sequence, Tuple, Type
from pydantic import BaseModel, Field
import types as _types
from services.silo_service import SiloService
from services.skill_router_service import select_skills as _select_prompt_skills
from db.database import SessionLocal
from langchain_mcp_adapters.client import MultiServerMCPClient
from services.agent_cache_service import CheckpointerCacheService
from repositories.agent_execution_repository import AgentExecutionRepository
from langchain_core.documents import Document
from langchain_core.tools import StructuredTool
from services.agent_metrics_collector import METRICS_SUB_AGENT_ID_KEY, METRICS_TOOL_TYPE_KEY
import copy
from dataclasses import dataclass
import dataclasses
import json
import asyncio
import uuid
import os
import base64
import mimetypes
from datetime import datetime
from urllib.parse import parse_qsl, urlparse
from utils.logger import get_logger
from utils.config import get_app_config
from utils.path_safety import UnsafePathError, resolve_within
from utils.mcp_auth_utils import prepare_mcp_headers, get_user_token_from_context
from utils.mcp_ssl_utils import inject_ssl_config
from services.a2a_client.remote_call import A2ATurnContext
from services.a2a_client.runtime_specs import load_specs_for_agent
from services.a2a_client.tool_factory import build_a2a_tools
from utils.a2a_client_config import get_a2a_client_config
from tools.skill_tools import (
    LOAD_SKILL_TOOL_NAME,
    READ_SKILL_FILE_TOOL_NAME,
    create_skill_file_reader_tool,
    create_skill_loader_tool,
    generate_skills_system_prompt_section,
    resolve_agent_skills,
    resolve_prompt_skills,
    resolve_skills,
    snapshot_skills,
)
from tools.chat_filter_scope import build_chat_filter_prompt_block
from tools.sandbox import (
    create_sandbox_builtin_tools,
    create_sandbox_repl_tools,
    resolve_provider,
)
from tools.sandbox.factory import SandboxProviderUnavailableError, SandboxServiceRetiredError
from tools.sandbox.chat_guard import ChatSandboxLimits
from services.internal_chat.resolved_config import (
    InternalChatSessionError,
    McpConnectionSpec,
    ResolvedChatConfig,
)

logger = get_logger(__name__)

MCP_TOOLS_TIMEOUT = 10  # seconds to wait for MCP servers to respond


def _extract_mcp_root_causes(exc: BaseException) -> str:
    """Extract concise root-cause messages from (possibly nested) ExceptionGroups."""
    causes: list[str] = []
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            causes.append(_extract_mcp_root_causes(sub))
    else:
        causes.append(f"{type(exc).__name__}: {exc}")
    return "; ".join(causes)

_AUTH_QUERY_PARAMS = {
    "access_token",
    "api_key",
    "apikey",
    "api-key",
    "key",
    "tavilyapikey",
    "token",
}


def _url_contains_auth_credentials(url: str) -> bool:
    try:
        query_params = parse_qsl(urlparse(url).query, keep_blank_values=False)
    except ValueError:
        return False
    return any(name.lower() in _AUTH_QUERY_PARAMS for name, _value in query_params)


def _merge_mcp_auth_headers(
    server_name: str,
    server_config: Dict[str, Any],
    auth_headers: Dict[str, str],
) -> None:
    """Add Mattin auth headers without replacing MCP-specific credentials."""
    if 'url' not in server_config:
        return

    existing_headers = server_config.setdefault('headers', {})
    existing_header_names = {str(key).lower() for key in existing_headers}
    applied_headers = {}
    has_url_credentials = _url_contains_auth_credentials(str(server_config.get("url", "")))

    for header_name, header_value in auth_headers.items():
        normalized_header_name = header_name.lower()
        if normalized_header_name in existing_header_names:
            logger.info(
                "Preserving configured MCP header '%s' for server: %s",
                header_name,
                server_name,
            )
            continue
        if normalized_header_name == "authorization" and has_url_credentials:
            logger.info(
                "Skipping Mattin Authorization header for MCP server with URL credentials: %s",
                server_name,
            )
            continue
        applied_headers[header_name] = header_value

    if applied_headers:
        existing_headers.update(applied_headers)
        logger.info(f"Added auth headers to MCP server: {server_name}")


def _summarize_mcp_connections(connections: Dict[str, Any]) -> Dict[str, Any]:
    """Loggable view of MCP connections: server name -> transport only.

    Never includes headers, env, args or URLs (they may carry credentials, including in
    the query string).
    """
    return {
        name: (cfg.get("transport") if isinstance(cfg, dict) else None)
        for name, cfg in connections.items()
    }


def _tool_name_for_language(language: str) -> str:
    return "python_repl" if language == "python" else f"{language}_repl"


def _sandbox_id_for_log(sandbox_handle: Any) -> str:
    sandbox_id = getattr(sandbox_handle, "sandbox_id_if_created", None)
    if sandbox_id:
        return sandbox_id
    is_materialized = getattr(sandbox_handle, "is_materialized", None)
    if callable(is_materialized) and not is_materialized():
        return "<lazy>"
    return getattr(sandbox_handle, "sandbox_id", "<unknown>")


class AttachedSilo(NamedTuple):
    """A silo the tools are built for, with the agent's settings for it."""

    silo: Any
    fixed_filters: Any  # the agent's ``rag_fixed_filters``, read together with the silo
    can_get_files: bool = True
    can_save_files: bool = False


def load_agent_silos(agent_id: int) -> Dict[int, List[AttachedSilo]]:
    """Silos of the agent and of every agent it uses as a tool, by agent id, in order.

    Own short session with everything the tools read loaded: the silos are detached afterwards, so nothing is
    lazy-loaded later and the request Session (expired by the turn's commit) is not used. Sync: run it with
    ``asyncio.to_thread``.
    """
    silos: Dict[int, List[AttachedSilo]] = {}
    with SessionLocal() as db:
        rows = AgentExecutionRepository.get_silo_associations_of_agent_tree(db, agent_id)
        for association, fixed_filters in rows:
            silos.setdefault(association.agent_id, []).append(
                AttachedSilo(
                    association.silo, fixed_filters, association.can_get_files, association.can_save_files
                )
            )
    return silos


class RetrievalBudget:
    """Searches left to one agent in one turn, shared by the tools of all its silos (``None``: no limit)."""

    def __init__(self, limit: Optional[int]):
        self.limit = limit
        self.used = 0

    def take(self) -> bool:
        """Count one search, or refuse it. No await here, so parallel tool calls cannot both get the last one."""
        if self.limit is not None and self.used >= self.limit:
            return False
        self.used += 1
        return True


def _specs_from_agent(agent: Agent) -> List[McpConnectionSpec]:
    """Build connection specs from ``agent.mcp_associations`` (the non-override path)."""
    specs: List[McpConnectionSpec] = []
    for mcp_assoc in agent.mcp_associations:
        mcp_config = mcp_assoc.mcp
        try:
            connection_config = mcp_config.to_connection_dict()
        except ValueError as e:
            logger.error(f"Error configuring MCP {mcp_config.name}: {e}")
            continue
        if not connection_config:
            continue
        specs.append(
            McpConnectionSpec(
                config_id=mcp_config.config_id,
                name=mcp_config.name,
                connections=connection_config,
                ssl_verify=mcp_config.ssl_verify if mcp_config.ssl_verify is not None else True,
            )
        )
    return specs


def _connections_from_specs(
    specs: Sequence[McpConnectionSpec],
    user_context: Optional[Dict] = None,
) -> Dict[str, Any]:
    """Merge connection specs into one ``MultiServerMCPClient`` connections dict.

    Each spec's ``connections`` is deep-copied before auth headers / SSL settings are
    applied, so the (possibly frozen and shared) spec is never mutated.
    """
    auth_headers = None
    if user_context:
        auth_token = get_user_token_from_context(user_context)
        if auth_token:
            auth_headers = prepare_mcp_headers(auth_token)

    connections: Dict[str, Any] = {}
    for spec in specs:
        connection_config = copy.deepcopy(dict(spec.connections))
        if not connection_config:
            continue
        clashes = sorted(set(connection_config) & set(connections))
        if clashes:
            logger.warning(
                "MCP server name(s) %s defined by more than one config; the last one wins",
                clashes,
            )
        if auth_headers:
            # Preserve provider credentials already configured on the connection.
            for server_name, server_config in connection_config.items():
                if isinstance(server_config, dict):
                    _merge_mcp_auth_headers(server_name, server_config, auth_headers)
        if not spec.ssl_verify:
            inject_ssl_config(connection_config, ssl_verify=False)
        connections.update(connection_config)
    return connections


class MCPClientManager:
    """Factory of per-execution ``MultiServerMCPClient`` instances.

    Stateless on purpose (the singleton shell is kept for call-site compatibility): the
    flexible chat builds clients for concurrent turns of different users, so nothing
    about a client may be stored on the class or the instance.
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(MCPClientManager, cls).__new__(cls)
        return cls._instance

    async def get_client(
        self,
        agent: Agent = None,
        user_context: Optional[Dict] = None,
        connections_override: Optional[Sequence[McpConnectionSpec]] = None,
    ):
        """Create an MCP client with authentication support.

        Args:
            agent: The agent whose ``mcp_associations`` supply the connections
            user_context: Optional user context containing authentication tokens
            connections_override: When not ``None``, these specs are used instead of the
                agent's associations (an empty sequence means "no MCP").

        Returns:
            MultiServerMCPClient or None
        """
        # Always create a new client for each agent execution to avoid ClosedResourceError.
        if connections_override is not None:
            specs: Sequence[McpConnectionSpec] = connections_override
        elif agent is not None:
            specs = _specs_from_agent(agent)
        else:
            return None

        if connections_override is not None and not specs:
            # Normal for the flexible chat: no MCP selected.
            return None

        connections = _connections_from_specs(specs, user_context)
        if connections:
            logger.info(
                "Creating new MCP client with connections: %s",
                _summarize_mcp_connections(connections),
            )
            # As of langchain-mcp-adapters 0.1.0, MultiServerMCPClient cannot be used as a context manager
            return MultiServerMCPClient(connections=connections)
        logger.warning("No valid MCP configurations found for agent")
        return None

    async def close(self):
        """No-op, kept for compatibility: clients are per-execution and the library
        manages their resources internally, so there is no state to release here."""
        return None


async def _resolve_skills_for_prompt(
    agent: Agent,
    *,
    skills: Optional[Sequence[Any]] = None,
    user_message: Optional[str] = None,
    llm: Optional[Any] = None,
) -> Tuple[List[Any], Optional[str]]:
    """Single shared assembly path: resolve -> snapshot -> route -> render.

    AD-13's single-source-of-truth mandate for "which skills does this agent use this
    turn" extends to this whole pipeline, not just ``resolve_agent_skills`` — every
    prompt-building call site (the top-level agent in ``create_agent`` and both
    agent-as-tool builders, ``IACTTool.create`` / ``IACTOCRTool.create``) must go
    through the exact same sequence: ``resolve_agent_skills`` (collision-safe
    resolution) -> ``snapshot_skills`` (H1: thread/session-safe before any tool
    closure can see it) -> ``resolve_prompt_skills`` (step_024's opt-in router hook,
    a no-op unless ``agent.skill_router_enabled``) -> ``generate_skills_system_prompt_section``.

    Extracted from ``create_agent`` (review-round finding: sub-agent builders had
    drifted onto a direct, unresolved, unsnapshotted
    ``generate_skills_system_prompt_section(agent.skill_associations)`` call, costing an
    N+1 lazy-load per turn and silently skipping the router even when
    ``skill_router_enabled`` was set) so the three call sites cannot drift again.

    Returns ``(skill_snapshots, skills_section)``:
      - ``skill_snapshots`` is the FULL resolved+enabled set (never narrowed by the
        router) — the only list that may be used to register ``load_skill`` /
        ``read_skill_file`` tools, so the model can always explicitly load a skill the
        router did not proactively surface.
      - ``skills_section`` is the (possibly router-narrowed) rendered
        ``<available_skills>`` block to append to the system prompt, or ``None`` if the
        agent has no enabled skills.

    ``skills`` (flexible chat): when not ``None`` it replaces ``agent.skill_associations``
    as the skill source (still run through ``resolve_skills``); an empty sequence means
    "no skills".
    """
    if skills is not None:
        if not skills:
            return [], None
        resolved_skills = resolve_skills(skills)
    else:
        if not hasattr(agent, "skill_associations") or not agent.skill_associations:
            return [], None
        resolved_skills = resolve_agent_skills(agent.skill_associations)
    skill_snapshots = snapshot_skills(resolved_skills)
    if skills is not None:
        # Flexible chat: the skill router (an agent-level setting) is never applied.
        prompt_skills = resolved_skills
    else:
        prompt_skills = await resolve_prompt_skills(
            resolved_skills, agent=agent, user_message=user_message, llm=llm,
            selector=_select_prompt_skills,
        )
    prompt_skill_snapshots = (
        skill_snapshots if prompt_skills is resolved_skills else snapshot_skills(prompt_skills)
    )
    skills_section = generate_skills_system_prompt_section(prompt_skill_snapshots)
    return skill_snapshots, skills_section


@dataclass(frozen=True, slots=True)
class _EffectiveAgentSurface:
    """What ``create_agent`` actually uses this turn, resolved once.

    Without ``turn_config`` every field mirrors the agent (legacy behaviour). With it, the
    per-turn selection replaces them and everything the flexible chat does not expose
    (tool associations, server tools, output parser, code interpreter, agent middlewares,
    chat filters, skill router) is switched off. ``create_agent`` reads only from here.
    """

    is_chat: bool
    ai_service_override: Any  # passed to get_llm; None => agent's own service
    ai_service: Any  # effective service (provider lookup for server tools)
    system_prompt: str
    skills: Optional[Sequence[Any]]  # None => agent.skill_associations
    mcp_override: Optional[Sequence[McpConnectionSpec]]  # None => agent.mcp_associations
    use_output_parser: bool
    code_interpreter_enabled: bool
    server_tools: Sequence[str]
    tool_associations: Sequence[Any]
    exposed_chat_filters: frozenset
    ignore_agent_middlewares: bool
    # A2A connection snapshots offered this turn (FR-17: the chat yields none; a future per-turn
    # selection fills it like ``mcp_override``).
    a2a_specs: Sequence[Any] = ()
    # Silos to search (``AttachedSilo``): the chat's selection, else the agent's, filled by ``create_agent``.
    silos: Sequence[Any] = ()


def _report_chat_mcp_unavailable(turn_config: Optional[ResolvedChatConfig]) -> None:
    """Flexible chat only: tell the turn which selected MCP configs lost their tools (the load is all-or-nothing)."""
    if turn_config is not None and turn_config.mcp_config_ids:
        turn_config.diagnostics.report_mcp_unavailable(turn_config.mcp_config_ids)


def _effective_surface(
    agent: Agent, turn_config: Optional[ResolvedChatConfig]
) -> _EffectiveAgentSurface:
    if turn_config is None:
        return _EffectiveAgentSurface(
            is_chat=False,
            ai_service_override=None,
            ai_service=agent.ai_service,
            system_prompt=agent.system_prompt,
            skills=None,
            mcp_override=None,
            use_output_parser=True,
            code_interpreter_enabled=agent.enable_code_interpreter,
            server_tools=getattr(agent, "server_tools", None) or [],
            tool_associations=agent.tool_associations,
            exposed_chat_filters=frozenset(getattr(agent, "exposed_chat_filters", None) or []),
            ignore_agent_middlewares=False,
        )

    if not agent.is_internal_chat:
        raise InternalChatSessionError("turn_config can only be used with the internal chat agent")
    if turn_config.app_id != agent.app_id:
        raise InternalChatSessionError("turn_config belongs to a different App than the agent")

    if agent.has_memory is not True:
        # Chat history/summarization depend on the checkpointer: never degrade silently.
        raise InternalChatSessionError("The internal chat agent must have memory enabled")

    # The hidden agent must carry no agent-level configuration that would be shared by all
    # users; it is ignored here, and flagged loudly if someone put something there.
    # rag_k / rag_search_type / rag_max_retrieval_calls are intentionally read from the
    # hidden agent: they hold the platform defaults for the chat.
    for attr in ("middleware_associations", "exposed_chat_filters", "rag_fixed_filters",
                 "rag_score_threshold"):
        if getattr(agent, attr, None):
            logger.error(
                "Internal chat agent %s has unexpected %s; it is ignored for chat turns "
                "(rag_fixed_filters is the exception: it is still read by RAG precedence)",
                agent.agent_id, attr,
            )
    if getattr(agent, "skill_router_enabled", False):
        logger.error("Internal chat agent %s has skill_router_enabled; ignored", agent.agent_id)

    return _EffectiveAgentSurface(
        is_chat=True,
        ai_service_override=turn_config.ai_service,
        ai_service=turn_config.ai_service,
        system_prompt=turn_config.system_prompt,
        skills=turn_config.skills,
        silos=(
            (AttachedSilo(turn_config.silo, getattr(agent, "rag_fixed_filters", None), False),)
            if turn_config.silo is not None else ()
        ),
        mcp_override=turn_config.mcp_connections,
        use_output_parser=False,
        # Only the turn config (App switch + App default / system default, resolved per turn) enables it; the hidden agent's own flag
        # stays False and its relationships are never consulted (see create_agent).
        code_interpreter_enabled=turn_config.sandbox_enabled,
        server_tools=(),
        tool_associations=(),
        exposed_chat_filters=frozenset(),
        ignore_agent_middlewares=True,
        # FR-17 extension point: a per-turn A2A selection fills this like mcp_override.
        a2a_specs=(),
    )


async def create_agent(
    agent: Agent,
    search_params=None,
    session_id=None,
    user_context: Optional[Dict] = None,
    working_dir: Optional[str] = None,
    sandbox_handle: Optional[Any] = None,
    sandbox_provider: Optional[Any] = None,
    sandbox_session_key: Optional[str] = None,
    sandbox_session_service: Optional[Any] = None,
    attached_files: Optional[List[Dict]] = None,
    temp_silo_ids: Optional[List[int]] = None,
    user_message: Optional[str] = None,
    turn_config: Optional[ResolvedChatConfig] = None,
    conversation_id: Optional[int] = None,
):
    """Create a new agent instance with cached checkpointer if memory is enabled.

    Args:
        agent: The agent to create
        search_params: Optional search parameters for silo-based retrieval
        session_id: Optional session ID for memory-enabled agents (used to cache checkpointer)
        user_context: Optional user context containing authentication tokens for MCP
        working_dir: Optional per-conversation working directory
        sandbox_handle: Optional sandbox handle created during turn preparation
        sandbox_provider: Optional provider matching sandbox_handle
        sandbox_session_key: Optional key for sandbox active-use leasing
        sandbox_session_service: Optional service used for sandbox active-use leasing
        attached_files: Optional list of attached files to pass to the agent chain
        temp_silo_ids: Optional list of temporary silo IDs (e.g. playground media) to include as extra retrievers
        user_message: Optional current turn's user message. Only consumed when
            ``agent.skill_router_enabled`` is True (step_024's opt-in skill router,
            used to pre-select at most 2 skills to describe in the prompt) — otherwise
            never read, so passing/omitting it has no effect on today's default path.
        turn_config: Flexible-chat per-turn override (``ResolvedChatConfig``). When set, the
            LLM, system prompt, skills, retriever silo and MCP connections come from it
            instead of the (shared, hidden) agent; the agent's tool associations, server
            tools, output parser and code interpreter are ignored; ``session_id`` is
            mandatory (``InternalChatSessionError`` otherwise — never the ``"default"``
            session). The ORM ``agent`` is never mutated. ``None`` keeps the legacy path.
        conversation_id: Optional id of the conversation of this turn (a server-side turn fact). Used
            only to scope A2A continuity (remote context ids) and the files ``save_file_to_repository``
            may save; ``None`` disables continuity.

    Caching rule (AD-5 #7): the LLM, graph, tools and skill snapshots are built on every
    call and nothing is cached per ``agent_id`` today. Any future per-agent cache MUST
    include ``turn_config`` in its key or skip agents with ``agent.is_internal_chat``,
    otherwise one user's selection would be served to another.
    """
    if turn_config is not None and not session_id:
        raise InternalChatSessionError(
            "create_agent with turn_config requires a conversation session_id"
        )

    surface = _effective_surface(agent, turn_config)
    agent_silos: Dict[int, List[AttachedSilo]] = {}
    if not surface.is_chat:
        # Own short session in a worker thread: one query, plain specs, nothing of the request Session.
        surface = dataclasses.replace(surface, a2a_specs=await _load_a2a_specs(agent.agent_id))
        # Once per turn, for this agent and every agent it uses as a tool.
        agent_silos = await asyncio.to_thread(load_agent_silos, agent.agent_id)
        surface = dataclasses.replace(surface, silos=agent_silos.get(agent.agent_id, ()))

    llm = get_llm(agent, ai_service_override=surface.ai_service_override)
    if llm is None:
        raise ValueError("No LLM found for agent")

    # One A2A turn context per turn, shared by the root agent's and every sub-agent's A2A tools.
    # App Chat also passes the conversation's session so a late turn cannot restore a reset context.
    a2a_turn = await A2ATurnContext.abuild(
        agent, user_context, working_dir, conversation_id, get_a2a_client_config(),
        session_id=session_id if surface.is_chat else None,
    )

    # Flexible chat: free text answers, no structured output parser.
    output_parser = get_output_parser(agent) if surface.use_output_parser else None
    format_instructions = ""
    pydantic_model = None

    if surface.use_output_parser and agent.output_parser_id is not None:
        try:
            pydantic_model = get_parser_model_by_id(agent.output_parser_id)
            format_instructions = output_parser.get_format_instructions()
        except Exception as e:
            logger.error(f"Error getting Pydantic model: {str(e)}")
            pydantic_model = None

    # Handle checkpointer management for memory-enabled agents
    checkpointer = None
    if agent.has_memory:
        # Use the session_id if provided, otherwise use "default" (never for turn_config:
        # rejected above, so the shared "default" session cannot be reached).
        cache_session_id = session_id if session_id else "default"
        # Create the async PostgreSQL checkpointer in the current event loop
        # This ensures the checkpointer uses the same event loop as ainvoke()
        checkpointer = await CheckpointerCacheService.get_async_checkpointer()
        logger.info(f"Using async PostgreSQL checkpointer for agent {agent.agent_id} (session: {cache_session_id})")

    # Gate 1: orchestrator-level whitelist. Only fields the orchestrator itself
    # declares in exposed_chat_filters may be forwarded to sub-agents — anything
    # the caller puts in search_params["filter"] that isn't on that list is
    # dropped right here, before it ever reaches a sub-agent (Gate 2 applies a
    # second, silo-scoped whitelist per sub-agent in IACTTool.create). It also
    # drives the <active_chat_filters> block appended to the system prompt below.
    exposed_fields = set(surface.exposed_chat_filters)
    orchestrator_caller_filter = {
        k: v for k, v in (search_params or {}).get("filter", {}).items() if k in exposed_fields
    }

    # Flexible chat: enabled only by the turn config (App default sandbox service); the provider is the
    # turn's own (``sandbox_provider``) or none. ``resolve_provider(agent)`` would reintroduce the env
    # default for the shared hidden agent, so it is never used on a chat turn.
    code_interpreter_enabled = surface.code_interpreter_enabled
    ci_provider_for_prompt = None
    ci_languages: list[str] = []
    if code_interpreter_enabled and working_dir:
        try:
            ci_provider_for_prompt = sandbox_provider or (
                None if surface.is_chat else resolve_provider(agent)
            )
            if ci_provider_for_prompt is None:
                raise SandboxProviderUnavailableError("no sandbox provider prepared for this chat turn")
            ci_languages = ci_provider_for_prompt.get_supported_languages()
        except SandboxProviderUnavailableError as exc:
            if isinstance(exc, SandboxServiceRetiredError):
                logger.debug("Code interpreter unavailable for agent %s: sandbox service retired", agent.agent_id)
            else:
                logger.warning(
                    "Code interpreter unavailable for agent %s: %s", agent.agent_id, exc
                )
            ci_provider_for_prompt = None
            ci_languages = []

    # Build system prompt with optional skills section and format instructions
    # In LangChain v1, system_prompt is a static string passed to create_agent
    system_prompt_content = surface.system_prompt
    # Inject current date to avoid need for a tool call
    current_date = datetime.now().strftime("%Y-%m-%d")
    system_prompt_content += f"\n\nToday's date is {current_date}."
    # H2 (round-2 review fix): resolve_agent_skills is the single source of truth for
    # "which skills does this agent use this turn" — call it exactly once here and
    # reuse the (snapshotted) result for every consumer below (prompt section, the
    # load_skill map, the read_skill_file map), instead of each one independently
    # re-resolving. Independent re-resolves risk a skill visible in the prompt but
    # missing from a tool's map (or vice versa) if resolution ever becomes
    # non-deterministic (e.g. step_024's planned LLM-routed resolver). Snapshotted
    # immediately (H1) so no tool closure built below ever holds a live Skill ORM
    # instance across a thread/session boundary — mirrors ``_capture_silo_data``.
    # H2 (round-2 review fix) + Finding 3/5 (review-round fix): `_resolve_skills_for_prompt`
    # is the single shared resolve -> snapshot -> route -> render pipeline, reused by
    # `IACTTool.create` / `IACTOCRTool.create` below so a sub-agent can never drift onto
    # an unresolved/unsnapshotted/unrouted skills section again.
    skill_snapshots, skills_section = await _resolve_skills_for_prompt(
        agent,
        skills=surface.skills,
        user_message=user_message,
        llm=llm,
    )
    if skills_section:
        system_prompt_content = system_prompt_content + "\n" + skills_section

    if working_dir:
        system_prompt_content = (
            system_prompt_content
            + "\n\n<workspace>\n"
            + (
                # Chat: never the server's absolute path; the tools take relative workspace paths.
                "Working directory: the workspace (use relative paths)\n" if surface.is_chat
                else f"Working directory: {working_dir}\n"
            )
            + "Workspace layout:\n"
            + "- input/: user-provided files. Treat these as source material.\n"
            + "- work/: scratch files, scripts, dependencies, extracted content, and intermediate data.\n"
            + "- output/: final files intended for the user to download.\n"
            + "User-uploaded files are available under input/; reference them as input/<filename>.\n"
            + "Use `download_url_to_workspace` to save any URL (generated image, PDF, report…) "
            + "to output/ so the user can download it from the files panel.\n"
            + "</workspace>"
        )

    if code_interpreter_enabled and working_dir and ci_provider_for_prompt is not None:
        _ci_languages = ci_languages
        _tool_names = ", ".join(f"`{_tool_name_for_language(lang)}`" for lang in _ci_languages)
        system_prompt_content = (
            system_prompt_content
            + "\n\n<code_interpreter>\n"
            + f"You have access to the following code execution tools: {_tool_names}.\n"
            + "Each tool accepts source code in the corresponding language and returns stdout + stderr.\n"
            + (
                "When bash is available, you also have sandbox builtin tools: "
                "`SandboxInfo`, `PWD`, `Read`, `Write`, `Edit`, `LS`, `Glob`, `Grep`, `Stat`, `Bash`, "
                "`BashOutput`, and `KillShell`. These operate exclusively inside the Linux sandbox. "
                "`Read`/`Write`/`Edit` require an absolute path, and the absolute workspace root "
                "differs by provider — never guess a prefix like `/workspace`. Before your first "
                "call to any of `Read`/`Write`/`Edit`, call `PWD` (or `SandboxInfo`, which also "
                "reports it) once to learn the sandbox's actual working directory, then build every "
                "absolute path from that.\n"
                if "bash" in _ci_languages else ""
            )
            + "Read uploaded files from input/<filename>.\n"
            + "Use work/ for temporary files, package installs, scripts, and dependencies.\n"
            + "Save only final user-facing deliverables in output/ and print the output/<filename> path.\n"
            + "</code_interpreter>"
        )

    # Make the user's chat-filter selection explicit to the agent, so an orchestrator
    # can route on it instead of fanning out to every sub-agent. Advisory only —
    # every sub-agent tool is still built and callable.
    filter_block = (
        "" if surface.is_chat else build_chat_filter_prompt_block(agent, orchestrator_caller_filter)
    )
    if filter_block:
        system_prompt_content = system_prompt_content + "\n\n" + filter_block

    if format_instructions:
        system_prompt_content = (
            system_prompt_content
            + "\n<output_format_instructions>"
            + format_instructions
            + "</output_format_instructions>"
        )

    from tools.middleware.factory import build_agent_middlewares
    middleware = (
        build_agent_middlewares(
            agent, llm, ignore_agent_middlewares=True, chat_turn=True,
            # Frozen snapshot of the turn (never the ORM service, which expires after the pre-run commit).
            service_id=turn_config.ai_service_id, model_name=turn_config.ai_service_model,
            turn_diagnostics=turn_config.diagnostics,
        )
        if surface.ignore_agent_middlewares
        else build_agent_middlewares(agent, llm)
    )

    tools = []

    # Provider-side tools — injected from agent.server_tools using provider-specific formats
    _SERVER_TOOL_FORMATS = {
        "OpenAI":     {"web_search": {"type": "web_search"}, "image_generation": {"type": "image_generation"}, "code_interpreter": {"type": "code_interpreter"}, "file_search": {"type": "file_search"}},
        "Azure":      {"web_search": {"type": "web_search"}, "image_generation": {"type": "image_generation"}, "code_interpreter": {"type": "code_interpreter"}, "file_search": {"type": "file_search"}},
        "Anthropic":  {"web_search": {"type": "web_search_20250305"}, "code_interpreter": {"type": "codeExecution_20250825"}},
        "Google":     {"web_search": {"type": "google_search"}, "code_interpreter": {"type": "code_execution"}},
        "MistralAI":  {},
        "Custom":     {},
    }
    provider_name = surface.ai_service.provider if surface.ai_service else None
    provider_map = _SERVER_TOOL_FORMATS.get(provider_name, {})
    for tool_name in surface.server_tools:
        tool_def = provider_map.get(tool_name)
        if tool_def:
            tools.append(tool_def)
            logger.info("Server-side tool '%s' injected for provider %s", tool_name, provider_name)
        else:
            logger.warning("Server-side tool '%s' not supported by provider %s — skipped", tool_name, provider_name)

    for tool in surface.tool_associations:
        sub_agent = tool.tool
        if sub_agent.is_internal_chat:
            logger.error("Skipping internal chat agent %s used as a tool (must never happen)", sub_agent.agent_id)
            continue
        tools.append(await discover_tool(
            sub_agent,
            user_context=user_context,
            working_dir=working_dir,
            sandbox_handle=sandbox_handle,
            sandbox_provider=sandbox_provider,
            sandbox_session_key=sandbox_session_key,
            sandbox_session_service=sandbox_session_service,
            attached_files=attached_files,
            user_message=user_message,
            caller_filter=orchestrator_caller_filter,
            a2a_turn=a2a_turn,
            agent_silos=agent_silos,
        ))

    # Base tools — always available for every agent
    if working_dir:
        tools.append(create_download_url_tool(working_dir, getattr(sandbox_handle, "remote_output_names", None)))

    if surface.silos:
        # Off the event loop: building the tools samples distinct metadata values (synchronous DB work).
        tools.extend(await asyncio.to_thread(_build_search_tools, agent, surface.silos, search_params))

    # Whole files from the repositories behind the agent's own silos (agents only, never the App Chat).
    if working_dir and not surface.is_chat:
        from tools.repository_file_tools import build_repository_file_tool

        repository_file_tool = build_repository_file_tool(surface.silos, working_dir, sandbox_handle)
        if repository_file_tool is not None:
            tools.append(repository_file_tool)

    # Writing into those repositories, where "save files" is on. Root agents only: agents used as tools and OCR
    # agents are built elsewhere or excluded here, and the service does not check it.
    save_tool = None
    if (
        working_dir
        and not surface.is_chat
        and getattr(agent, "type", None) != "ocr_agent"
        and any(attached.can_save_files for attached in surface.silos)
    ):
        from tools.repository_save_tool import build_repository_save_tool

        save_tool = await build_repository_save_tool(
            agent_id=agent.agent_id,
            app_id=agent.app_id,
            user_context=user_context,
            conversation_id=conversation_id,
            working_dir=working_dir,
            sandbox_handle=sandbox_handle,
            has_code_interpreter=bool(code_interpreter_enabled),
            turn_upload_ids=[
                str(f["file_id"]) for f in (attached_files or []) if f.get("uploaded_this_turn") and f.get("file_id")
            ],
        )
        if save_tool is not None:
            _free_tool_name(tools, save_tool.name, agent.agent_id, middleware)
            _tag_tool(save_tool, "BUILTIN")
            tools.append(save_tool)

    # Add temp silo retrievers (e.g. playground media/file uploads)
    has_temp_retrievers = False
    has_media_content = False
    has_file_content = False
    if temp_silo_ids:
        def _build_temp_retrievers():
            """Sync silo/media inspection + retriever build (own DB session).

            Runs off the event loop via ``asyncio.to_thread`` so the synchronous
            embedding/vector-store setup inside ``get_retriever_tool`` and the
            Media lookups do not block the loop during chain construction.
            """
            from repositories.silo_repository import SiloRepository
            from models.media import Media
            from db.database import SessionLocal
            built = []
            media_found = False
            temp_db = SessionLocal()
            try:
                for idx, temp_silo_id in enumerate(temp_silo_ids):
                    temp_silo = SiloRepository.get_by_id(temp_silo_id, temp_db)
                    if not temp_silo:
                        continue
                    temp_tool = get_retriever_tool(temp_silo, search_params)
                    if not temp_tool:
                        continue
                    temp_tool.name = f"playground_content_retriever_{idx}"
                    temp_tool.description = (
                        "Use this tool to search for information from content uploaded "
                        "in this conversation (documents, PDFs, text files, video/audio "
                        "transcriptions). Always use this when the user asks about "
                        "attached or uploaded content."
                    )
                    built.append(temp_tool)

                    # Check if silo contains media content (for timestamp instructions)
                    if temp_silo.repository:
                        repo_list = temp_silo.repository if isinstance(temp_silo.repository, list) else [temp_silo.repository]
                        for repo in repo_list:
                            if temp_db.query(Media).filter(Media.repository_id == repo.repository_id).first():
                                media_found = True
                                break
            finally:
                temp_db.close()
            return built, media_found

        temp_tools, has_media_content = await asyncio.to_thread(_build_temp_retrievers)
        for temp_tool in temp_tools:
            tools.append(temp_tool)
            has_temp_retrievers = True
            logger.info(f"Added temp silo retriever for agent {agent.agent_id}")

        # Check if files were vectorized by looking at silo content
        if has_temp_retrievers:
            has_file_content = True  # files are always possible when temp retrievers exist

    # Inject timestamp citation instruction when media content is in the silo
    if has_media_content:
        system_prompt_content = (
            system_prompt_content
            + "\n\n<media_timestamp_instructions>\n"
            + "The user has uploaded video/audio media. When answering questions about media content, "
            + "you MUST include timestamps from the retrieved chunks metadata.\n"
            + "Each retrieved chunk has metadata with the fields 'name' (the media filename), "
            + "'start_time' and 'end_time' (in seconds).\n"
            + "When you reference a specific moment, cite it using this EXACT format, including the "
            + "media filename so the moment is unambiguously tied to its media:\n"
            + "[<name> @ MM:SS - MM:SS]\n"
            + "where <name> is the exact 'name' value from that chunk's metadata. Convert start_time "
            + "and end_time from seconds to MM:SS (or HH:MM:SS when over an hour).\n"
            + "Example: if a chunk has name=\"lesson.mp4\", start_time=125 and end_time=180, "
            + "cite it as [lesson.mp4 @ 02:05 - 03:00].\n"
            + "Only cite timestamps for the specific media you are actually referencing. When multiple "
            + "media were uploaded, NEVER mix timestamps from one media into a citation for another, and "
            + "only cite the media that genuinely answer the user's question.\n"
            + "Always cite the relevant timestamps so the user can navigate to those moments in the media.\n"
            + "</media_timestamp_instructions>"
        )

    # Inject file retriever instruction when files have been vectorized
    if has_file_content:
        system_prompt_content = (
            system_prompt_content
            + "\n\n<uploaded_files_instructions>\n"
            + "The user has uploaded documents (PDFs, text files) in this conversation. "
            + "Their content has been indexed for semantic search.\n"
            + "When the user asks about or references attached files, you MUST use the "
            + "uploaded-file semantic search retriever tool available in this conversation "
            + "to search for relevant information.\n"
            + "Always cite the source filename from the retrieved chunk metadata.\n"
            + "</uploaded_files_instructions>"
        )

    if code_interpreter_enabled and working_dir:
        os.makedirs(working_dir, exist_ok=True)
        if sandbox_provider is None and not surface.is_chat:  # chat: the turn's provider or nothing
            try:
                sandbox_provider = ci_provider_for_prompt or resolve_provider(agent)
            except SandboxProviderUnavailableError as exc:
                if isinstance(exc, SandboxServiceRetiredError):
                    logger.debug("Skipping code interpreter tools for agent %s: sandbox service retired",
                                 agent.agent_id)
                else:
                    logger.warning(
                        "Skipping code interpreter tools for agent %s: %s",
                        agent.agent_id,
                        exc,
                    )
                sandbox_provider = None
        if surface.is_chat and sandbox_handle is None:
            # Chat sessions are created lazily by the prepared handle only: no eager fallback sandbox.
            sandbox_provider = None
        if sandbox_provider is not None and sandbox_handle is None:
            logger.warning(
                "Code interpreter tool requested without prepared sandbox handle; "
                "creating fallback sandbox during tool assembly for agent %s",
                agent.agent_id,
            )
            try:
                sandbox_handle = sandbox_provider.create_sandbox(working_dir=working_dir)
            except Exception as exc:
                # A provider that resolves fine but is actually unreachable
                # (e.g. registered but the backing service isn't running)
                # must not crash tool assembly — degrade the same way an
                # unavailable provider does just above.
                logger.warning(
                    "Fallback sandbox creation failed for agent %s: %s",
                    agent.agent_id,
                    exc,
                )
                sandbox_provider = None
                sandbox_handle = None
        if sandbox_provider is not None and sandbox_handle is not None:
            if sandbox_session_service is None and sandbox_session_key is not None:
                try:
                    from services.sandbox_session_service import sandbox_session_service as _sss
                    sandbox_session_service = _sss
                except Exception:
                    sandbox_session_service = None
            # Chat only: ONE execution budget for REPL + Bash, capped Bash, no background shells, class-name logs.
            chat_limits = ChatSandboxLimits() if surface.is_chat else None
            repl_tools = create_sandbox_repl_tools(
                sandbox_handle,
                sandbox_provider,
                session_key=sandbox_session_key,
                session_service=sandbox_session_service,
                chat_limits=chat_limits,
            )
            tools.extend(repl_tools)
            builtin_tools = create_sandbox_builtin_tools(
                sandbox_handle,
                sandbox_provider,
                session_key=sandbox_session_key,
                session_service=sandbox_session_service,
                chat_limits=chat_limits,
            )
            tools.extend(builtin_tools)
            logger.info(
                "Sandbox tools added for agent %s (repl=%s, builtins=%s, working_dir=%s, sandbox_id=%s, provider=%s)",
                agent.agent_id,
                [t.name for t in repl_tools],
                [t.name for t in builtin_tools],
                working_dir,
                _sandbox_id_for_log(sandbox_handle),
                sandbox_handle.provider_name,
            )

    # A2A tools reserve their names BEFORE the external MCP tools are loaded: a remote MCP server
    # controls its tool names, so a colliding MCP tool is dropped, never an A2A tool. Platform tools
    # (including the skill tools added below) keep priority.
    a2a_names = _add_a2a_tools(
        surface.a2a_specs, a2a_turn, tools,
        reserved=_SKILL_TOOL_NAMES if skill_snapshots else (),
    )

    mcp_client = None
    if turn_config is not None:
        # create_agent may be retried within one turn: only the LAST attempt's MCP outcome counts.
        turn_config.diagnostics.reset()
    try:
        logger.info("Starting MCP tools loading...")
        mcp_client = await MCPClientManager().get_client(
            agent,
            user_context,
            connections_override=surface.mcp_override,
        )
        if mcp_client:
            mcp_tools = await asyncio.wait_for(
                mcp_client.get_tools(), timeout=MCP_TOOLS_TIMEOUT
            )
            logger.info(f"MCP tools loaded successfully: {len(mcp_tools)} tools")
            _prepare_mcp_tools(mcp_tools)
            mcp_tools = _drop_a2a_name_collisions(mcp_tools, a2a_names, agent.agent_id)
            if save_tool is not None:
                mcp_tools = _drop_a2a_name_collisions(mcp_tools, {save_tool.name}, agent.agent_id, "platform")
            if mcp_tools:
                for tool in mcp_tools:
                    _tag_tool(tool, "MCP")
                tools.extend(mcp_tools)
    except asyncio.TimeoutError:
        logger.warning(
            f"MCP tools loading timed out after {MCP_TOOLS_TIMEOUT}s — "
            "agent will continue without MCP tools"
        )
        _report_chat_mcp_unavailable(turn_config)
        mcp_client = None
    except Exception as e:
        root_cause = _extract_mcp_root_causes(e) if isinstance(e, BaseExceptionGroup) else str(e)
        logger.warning(
            f"MCP tools unavailable (agent will continue without them): {root_cause}"
        )
        logger.debug("Full MCP tools loading error:", exc_info=True)
        _report_chat_mcp_unavailable(turn_config)
        mcp_client = None

    # Add skill loader / file reader tools if agent has skills. Providers are built lazily
    # (only when there are skills to wire) via the service-layer factory so this module is
    # the single site that bridges tools/skill_tools.py (DB-free) to the DB/sandbox layers —
    # step_013's contract: no other call site iterates skill_associations directly. Reuse
    # the single resolve+snapshot from above (H1/H2) — never re-resolve here.
    if skill_snapshots:
        from services.skill_package_service import build_skill_tool_providers

        payload_provider, list_paths_provider, file_content_provider = build_skill_tool_providers()

        skill_tool = create_skill_loader_tool(
            skill_snapshots,
            sandbox_handle=sandbox_handle,
            sandbox_provider=sandbox_provider,
            payload_provider=payload_provider,
        )
        if skill_tool:
            tools.append(skill_tool)

        skill_file_reader_tool = create_skill_file_reader_tool(
            skill_snapshots,
            list_paths_provider=list_paths_provider,
            file_content_provider=file_content_provider,
            sandbox_handle=sandbox_handle,
        )
        if skill_file_reader_tool:
            tools.append(skill_file_reader_tool)

    _tag_untyped_tools(tools)

    if pydantic_model:
        # In LangChain v1, response_format accepts the pydantic model directly.
        # It defaults to ProviderStrategy (native structured output) if supported,
        # falling back to ToolStrategy (artificial tool calling) otherwise.
        agent_chain = create_langchain_agent(
            model=llm,
            system_prompt=system_prompt_content,
            response_format=pydantic_model,
            tools=tools,
            checkpointer=checkpointer,
            middleware=middleware or [],
        )
    else:
        agent_chain = create_langchain_agent(
            model=llm,
            system_prompt=system_prompt_content,
            tools=tools,
            checkpointer=checkpointer,
            middleware=middleware or [],
        )

    # Add logging for the created agent
    logger.info(f"Created agent with {len(tools)} tools")
    logger.info(f"Memory enabled: {agent.has_memory}")
    logger.info(f"Output parser: {surface.use_output_parser and agent.output_parser_id is not None}")

    return agent_chain, mcp_client


_DEFAULT_RECURSION_LIMIT = 50
_DEFAULT_CHAT_RECURSION_LIMIT = 100


def _load_recursion_limit(name: str = "AICT_AGENT_RECURSION_LIMIT", default: int = _DEFAULT_RECURSION_LIMIT) -> int:
    """Read a graph step limit from the environment once at module load.

    Logs a WARNING and falls back to ``default`` when the value is absent, non-integer, or below 1
    (LangGraph requires recursion_limit >= 1; a value < 1 fails every turn).
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (ValueError, TypeError):
        logger.warning(
            "prepare_agent_config: %s=%r is not a valid integer; using default %d", name, raw, default,
        )
        return default
    if value < 1:
        logger.warning(
            "prepare_agent_config: %s=%r is < 1 (invalid); using default %d", name, raw, default,
        )
        return default
    return value


AICT_AGENT_RECURSION_LIMIT: int = _load_recursion_limit()
# App Chat turns run long tool chains (retrieval, skills, sandbox code): their own, higher limit. Sizing: one
# model call that uses a tool costs 3 graph steps in the Chat's middleware chain (summarization check, model, tools),
# so 100 steps are about 33 model calls with tools (the agent default of 50 is about 16).
AICT_CHAT_RECURSION_LIMIT: int = _load_recursion_limit("AICT_CHAT_RECURSION_LIMIT", _DEFAULT_CHAT_RECURSION_LIMIT)


def _warn_loose_boolean_filters(agent, silos: Sequence[AttachedSilo]) -> None:
    """One warning per agent and turn for saved boolean filters that could no longer be saved as written."""
    from tools.vector_stores.metadata_filters import loose_boolean_fields  # noqa: PLC0415

    fields: set = set()
    for attached in silos:
        if not attached.fixed_filters:
            continue
        try:
            fields |= loose_boolean_fields(attached.fixed_filters, getattr(attached.silo, "metadata_definition", None))
        except Exception as exc:  # a notice only: a malformed definition must not stop the turn
            logger.warning(
                "Agent %s, silo %s: could not check its boolean fixed filters (%s)",
                getattr(agent, "agent_id", None), getattr(attached.silo, "silo_id", None), type(exc).__name__,
            )
    if fields:
        logger.warning(
            "Agent %s: boolean fixed filters are not written as true or false (fields: %s); correct and save them",
            getattr(agent, "agent_id", None), ", ".join(sorted(fields)),
        )


def _build_search_tools(agent, silos: Sequence[AttachedSilo], caller_search_params) -> List[StructuredTool]:
    """One search tool per silo, in order, sharing the agent's retrieval budget.

    Runs synchronous DB work: call it once per agent with ``asyncio.to_thread``.
    """
    budget = RetrievalBudget(getattr(agent, "rag_max_retrieval_calls", None))
    _warn_loose_boolean_filters(agent, silos)
    several = len(silos) > 1
    tools: List[StructuredTool] = []
    for attached in silos:
        try:
            tool = _resolve_and_build_retriever_tool(
                agent, caller_search_params, attached, budget=budget, name_source=several,
            )
        except ServiceRetiredError:
            raise
        except Exception as exc:
            if not several:
                raise
            logger.error(
                "Agent %s: could not build the search tool of silo %s (%s); it is left out",
                agent.agent_id, attached.silo.silo_id, type(exc).__name__,
            )
            continue
        if tool is not None:
            tools.append(tool)
    return tools


def _resolve_and_build_retriever_tool(agent, caller_search_params, attached, budget=None, name_source=False):
    """Resolve RAG precedence then build the dynamic retriever tool of an ``AttachedSilo`` for *agent*.

    When the agent's fixed filters cannot all be applied to the silo, its tool returns no documents.
    ``name_source`` names the silo's repository (or the silo) in the description.

    Runs synchronous DB work: MUST be invoked off the event loop.
    """
    from services.silo_service import resolve_search_params  # noqa: PLC0415 — avoids import cycle
    from tools.vector_stores.metadata_filters import (  # noqa: PLC0415
        FixedFilterError, build_fixed_filter, flat_filter_clause, sanitize_metadata_value, validate_clauses,
        ops_for_backend,
    )
    from tools.repository_file_tools import repository_of_silo  # noqa: PLC0415

    silo = attached.silo
    # Gate 2: silo-scoped whitelist. A caller_search_params["filter"] entry may have
    # survived the orchestrator's own exposed_chat_filters whitelist (Gate 1, in
    # create_agent) but this specific silo might not declare that field at
    # all. validate_clauses discards anything this silo's metadata_definition doesn't
    # know about, so a filter never gets applied to a nonexistent metadata key.
    raw_filter = (caller_search_params or {}).get("filter") or {}
    if raw_filter:
        backend_ops = ops_for_backend(getattr(silo, "vector_db_type", None))
        clauses = [c for c in (flat_filter_clause(k, v) for k, v in raw_filter.items()) if c is not None]
        valid = validate_clauses(clauses, getattr(silo, "metadata_definition", None), backend_ops)
        scoped_filter = {c.field: c.value for c in valid}
        # The number of results, search type... of the request stay when no filter applies to this silo.
        rest = {k: v for k, v in caller_search_params.items() if k != "filter"}
        caller_search_params = ({**rest, "filter": scoped_filter} if scoped_filter else rest) or None

    blocked, value_filter = False, None
    try:
        # The fixed part of the pinned filter alone: it also limits the metadata values shown to the model.
        value_filter = build_fixed_filter(
            attached.fixed_filters,
            getattr(silo, "metadata_definition", None),
            getattr(silo, "vector_db_type", None),
        )
        resolved_sp, resolved_pinned = resolve_search_params(
            agent, caller_search_params, silo=silo, fixed_filter=value_filter
        )
    except FixedFilterError as exc:
        logger.warning(
            "Agent %s, silo %s: the fixed filters cannot be applied (fields: %s); its search returns no documents",
            getattr(agent, "agent_id", None), getattr(silo, "silo_id", None), ", ".join(exc.fields),
        )
        blocked, resolved_sp, resolved_pinned = True, {}, {}

    source_name = None
    if name_source:
        source = repository_of_silo(silo) or silo
        source_name = sanitize_metadata_value(source.name or "", max_len=100) or f"silo {silo.silo_id}"

    return get_retriever_tool(
        silo,
        resolved_sp,
        pinned_filter=resolved_pinned,
        budget=budget,
        blocked=blocked,
        source_name=source_name,
        value_filter=value_filter,
    )


def compute_thread_id(agent, session_id=None, *, require_session: bool = False) -> str:
    """Checkpointer thread_id for this agent/session — the single formula every
    caller (chat, streaming, HITL resume) must agree on to find the same checkpoint.

    With ``require_session=True`` (internal chat) a missing ``session_id`` raises
    ``InternalChatSessionError`` instead of falling back to the agent-wide
    ``thread_{agent_id}`` thread, which would be shared by every user/conversation.
    """
    if require_session and not session_id:
        raise InternalChatSessionError(
            "A conversation session is required to compute the checkpointer thread"
        )
    if require_session or (getattr(agent, "has_memory", False) and session_id):
        # require_session (internal chat): always per-conversation, whatever has_memory says.
        return f"thread_{agent.agent_id}_{session_id}"
    return f"thread_{agent.agent_id}"


def _mcp_tool_error_message(error: Exception) -> str:
    return (
        f"Error: the tool call failed: {error}\n"
        "Check the arguments against the tool's input schema and try again."
    )


def _prepare_mcp_tools(mcp_tools: List[Any]) -> None:
    """Make tools from external MCP servers safe to hand to a model.

    - Completes missing ``type`` keys in their input schemas (providers reject them).
    - Returns tool errors (a ``ToolException`` for an ``isError`` result, e.g.
      rejected arguments) to the model as the tool's output instead of aborting
      the whole turn, so the model can correct the call.
    """
    for tool in mcp_tools:
        if hasattr(tool, "args_schema") and isinstance(tool.args_schema, dict):
            ensure_json_schema_types(tool.args_schema)
        if isinstance(tool, BaseTool):
            tool.handle_tool_error = _mcp_tool_error_message


_SKILL_TOOL_NAMES = (LOAD_SKILL_TOOL_NAME, READ_SKILL_FILE_TOOL_NAME)


async def _load_a2a_specs(agent_id: int) -> List[Any]:
    """Plain A2A specs of an agent, loaded off the event loop; ``[]`` on failure.

    Loaded even when the client is disabled (one cheap query) so ``build_a2a_tools`` emits its
    once-per-turn ``client_disabled`` WARNING per connection.
    """
    try:
        return await asyncio.to_thread(load_specs_for_agent, agent_id)
    except Exception as exc:  # noqa: BLE001 - A2A must never stop the agent from being built
        logger.warning(
            "a2a.client.tools specs not loaded agent_id=%s error=%s", agent_id, type(exc).__name__
        )
        return []


def _add_a2a_tools(
    specs: Sequence[Any],
    turn: A2ATurnContext,
    tools: List[Any],
    reserved: Sequence[str] = (),
) -> set:
    """Append the A2A tools (tagged ``A2A``) after every name already taken; returns the names added.

    Called BEFORE external MCP tools are loaded so their (remote-controlled) names cannot shadow ours.
    """
    taken = {t.name for t in tools if isinstance(t, BaseTool)} | set(reserved)
    a2a_tools = build_a2a_tools(specs, turn, taken)
    for tool in a2a_tools:
        _tag_tool(tool, "A2A")
    tools.extend(a2a_tools)
    return {t.name for t in a2a_tools}


def _drop_a2a_name_collisions(
    mcp_tools: List[Any], a2a_names: set, agent_id: int, owner: str = "A2A"
) -> List[Any]:
    """Drop external MCP tools named like an A2A or ``owner`` tool (deterministic: a remote server never wins).

    One WARNING with the agent id and the colliding names (platform-controlled); the remote MCP
    tool names are never logged.
    """
    if not a2a_names:
        return mcp_tools
    kept = [t for t in mcp_tools if getattr(t, "name", None) not in a2a_names]
    if len(kept) != len(mcp_tools):
        logger.warning(
            "a2a.client.tools dropped %s MCP tool(s) named like %s tool(s) %s agent_id=%s",
            len(mcp_tools) - len(kept),
            owner,
            sorted(n for n in a2a_names if any(getattr(t, "name", None) == n for t in mcp_tools)),
            agent_id,
        )
    return kept


def _free_tool_name(tools: List[Any], name: str, agent_id: int, middleware: Sequence[Any]) -> None:
    """Rename an earlier tool (an agent used as a tool is named after it) holding a platform tool's name.

    Two tools of one name would leave the model, the approval rules and the tool node pointing at either. The
    platform tool keeps the name and its approval rule; the renamed one is gated by the same rule, so that it
    never loses an approval it had under that name.
    """
    taken = {t.name for t in tools if isinstance(t, BaseTool)} | {name}
    for tool in tools:
        if not isinstance(tool, BaseTool) or tool.name != name:
            continue
        new_name = next(
            candidate for candidate in (f"{name}_{index}" for index in range(2, len(tools) + 3))
            if candidate not in taken
        )
        logger.warning("Agent %s: a tool named %s is offered as %s", agent_id, name, new_name)
        tool.name = new_name
        taken.add(new_name)
        for hitl in middleware:
            if isinstance(hitl, HumanInTheLoopMiddleware) and name in hitl.interrupt_on:
                hitl.interrupt_on[new_name] = hitl.interrupt_on[name]


def _tag_tool(tool: Any, tool_type: str, **extra: Any) -> None:
    """Record the tool's metrics type in its metadata (propagated to callback handlers)."""
    if not isinstance(tool, BaseTool):
        return  # provider-side tool dicts never run locally
    tool.metadata = {**(tool.metadata or {}), METRICS_TOOL_TYPE_KEY: tool_type, **extra}


def _tag_untyped_tools(tools: List[Any]) -> None:
    """Tag every tool not already typed at its source: sub-agents as AGENT, the rest BUILTIN."""
    for tool in tools:
        if not isinstance(tool, BaseTool) or METRICS_TOOL_TYPE_KEY in (tool.metadata or {}):
            continue
        if isinstance(tool, (IACTTool, IACTOCRTool)):
            _tag_tool(tool, "AGENT", **{METRICS_SUB_AGENT_ID_KEY: tool.agent.agent_id})
        else:
            _tag_tool(tool, "BUILTIN")


def prepare_agent_config(agent, chat_turn: bool = False):
    """Helper function to prepare agent configuration (``chat_turn``: the App Chat's own step limit)."""
    config = {
        "configurable": {
            "thread_id": compute_thread_id(agent)
        },
        "recursion_limit": AICT_CHAT_RECURSION_LIMIT if chat_turn else AICT_AGENT_RECURSION_LIMIT,
    }
    return config


def parse_agent_response(response_text, agent):
    """Helper function to parse agent response.
    
    In LangChain v1, structured output is returned in the 'structured_response' key
    of the agent result when response_format is used with create_agent.
    """
    if agent.output_parser_id is not None:
        # If response is already a dict (from structured output), return it directly
        if isinstance(response_text, dict):
            return response_text
        
        # If response is a Pydantic model instance, convert to dict. mode="json" turns
        # date/datetime/Decimal fields into JSON types, so the response can be streamed and stored.
        if hasattr(response_text, 'model_dump'):
            return response_text.model_dump(mode="json")
        
        # If response is a string, try to parse it as JSON
        content = response_text.strip()
        if content.startswith('```json'):
            content = content[7:]
        if content.endswith('```'):
            content = content[:-3]
        content = content.strip()
        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            logger.error(f"Error parsing JSON response: {e}")
            return response_text
    return response_text


_CHAT_IMAGE_IDENTITY = "chat-image"  # opaque identity bound into the signed URL of a Chat image


def build_human_message(
    agent: Agent,
    message: str,
    image_files: List[Dict],
    user_context: Optional[Dict] = None,
    chat_turn: bool = False,
) -> HumanMessage:
    """Build the HumanMessage that will be fed into the agent chain.

    When ``image_files`` is non-empty the content becomes a multimodal list of
    text + image_url blocks.  Images are served via a signed URL when
    ``AICT_BASE_URL`` is set (production), or inlined as base64 data URIs in
    development mode.

    Args:
        agent: The (freshly loaded) Agent ORM instance.
        message: The already-enhanced text message (with file content appended
            if applicable).
        image_files: List of image-file dicts (``file_path`` key required).
        user_context: Caller context dict used to generate signed URLs.
        chat_turn: App Chat. The URL ends up in the checkpoint and is replayed to every later turn and to the model
            provider, so it must stay valid (an expiring URL would break the history) but must not carry the
            user's email: it is signed with an opaque identity instead.

    Returns:
        A ``HumanMessage`` instance ready for ``agent_chain.ainvoke()`` /
        ``agent_chain.astream()``.
    """
    from utils.config import get_app_config

    formatted_message = agent.prompt_template.format(question=message) if agent.prompt_template else message

    if not image_files:
        return HumanMessage(content=formatted_message)

    app_config = get_app_config()
    tmp_base_folder = app_config["TMP_BASE_FOLDER"]
    aict_base_url = os.getenv("AICT_BASE_URL")

    content: List[Dict] = [{"type": "text", "text": formatted_message}]

    for img in image_files:
        file_path: str = img.get("file_path", "")
        if not file_path:
            logger.warning("Image file has no file_path — skipping: %s", img)
            continue

        # Normalise to forward slashes and strip leading slash
        file_path = file_path.replace("\\", "/").lstrip("/")
        try:
            full_path = resolve_within(tmp_base_folder, file_path)
        except UnsafePathError:
            logger.warning("Image file is not under the temporary folder: skipping (file_id=%s)", img.get("file_id"))
            continue

        if aict_base_url:
            # Production mode — generate a signed static URL
            aict_base_url = aict_base_url.rstrip("/")
            user_email: Optional[str] = (
                _CHAT_IMAGE_IDENTITY if chat_turn else (user_context.get("email") if user_context else None)
            )
            if user_email:
                from utils.security import generate_signature

                sig = generate_signature(file_path, user_email)
                url = (
                    f"{aict_base_url}/static/{file_path}"
                    f"?user={user_email}&sig={sig}"
                )
            else:
                url = f"{aict_base_url}/static/{file_path}"

            # Never log the URL: it carries a signature (and, outside the Chat, the user's email).
            logger.info("Adding image to message using a signed URL (file_id=%s)", img.get("file_id"))
            content.append({"type": "image_url", "image_url": {"url": url}})
        else:
            # Development mode — inline as base64 data URI
            if os.path.exists(full_path):
                try:
                    mime_type, _ = mimetypes.guess_type(full_path)
                    if not mime_type:
                        mime_type = "image/jpeg"
                    with open(full_path, "rb") as fh:
                        encoded = base64.b64encode(fh.read()).decode("utf-8")
                    data_url = f"data:{mime_type};base64,{encoded}"
                    logger.info(
                        "Adding image as base64 (length: %d)", len(encoded)
                    )
                    content.append(
                        {"type": "image_url", "image_url": {"url": data_url}}
                    )
                except Exception as exc:
                    logger.error(
                        "Error encoding image as base64: %s — falling back to URL",
                        exc,
                    )
                    url = f"http://localhost:8000/static/{file_path}"
                    content.append(
                        {"type": "image_url", "image_url": {"url": url}}
                    )
            else:
                url = f"http://localhost:8000/static/{file_path}"
                logger.warning(
                    "Image not found at %s — falling back to URL: %s",
                    full_path,
                    url,
                )
                content.append(
                    {"type": "image_url", "image_url": {"url": url}}
                )

    return HumanMessage(content=content)


# Usage bookkeeping must never hold back a tool result: bounded waits, and run off the result path.
_TOOL_USAGE_LOCK_TIMEOUT_MS = 2000
_TOOL_USAGE_STATEMENT_TIMEOUT_MS = 5000
# Strong references to in-flight usage writes, so they are not garbage-collected mid-run.
_pending_tool_usage_writes: set = set()


def _record_tool_agent_usage(agent_id: Optional[int]) -> None:
    """Count one use of an agent run as a tool (request_count / last_used_date, issue #309).

    The main agent is counted by AgentExecutionService; sub-agents run through IACTTool never
    reach it. Uses its own short session (the tool has none) with lock/statement timeouts, and
    never raises.
    """
    if agent_id is None:
        return
    from repositories.internal_chat_repository import set_local_timeouts

    try:
        with SessionLocal() as db:
            set_local_timeouts(db, _TOOL_USAGE_LOCK_TIMEOUT_MS, _TOOL_USAGE_STATEMENT_TIMEOUT_MS)
            AgentExecutionRepository.update_agent_request_count(db, agent_id)
    except Exception as e:
        logger.warning(f"Failed to record usage of tool agent {agent_id}: {type(e).__name__}")


def _schedule_tool_agent_usage(agent_id: Optional[int]) -> None:
    """Fire-and-forget _record_tool_agent_usage on the default executor (not awaited)."""
    if agent_id is None:
        return
    future = asyncio.get_running_loop().run_in_executor(None, _record_tool_agent_usage, agent_id)
    _pending_tool_usage_writes.add(future)
    future.add_done_callback(_pending_tool_usage_writes.discard)


class AgentToolInput(BaseModel):
    """Input schema for an agent-as-tool.

    Pinned explicitly so the provider function schema is exactly
    ``{query: string}``. Without it, ``BaseTool`` derives the schema from the
    ``_run(self, query, *args, **kwargs)`` signature, which emits an untyped
    ``args`` array (``items`` with no ``type``) that OpenAI rejects with
    ``schema must have a 'type' key``.
    """

    query: str = Field(description="The question or instruction to send to the sub-agent.")


class IACTTool(BaseTool):
    name: str = "agent_tool"
    description: str = "Search for a repository"
    args_schema: Type[BaseModel] = AgentToolInput
    agent: Agent
    user_context: Optional[Dict] = None
    react_agent: Any = None
    mcp_client: Any = None
    llm: Any = None
    # Set when building the tool agent hit a retired service. The guard already logged the
    # one WARNING (at build time, not invocation time); invoking the tool re-raises this
    # error without touching the DB or logging again.
    deferred_error: Any = None
    working_dir: Optional[str] = None
    sandbox_handle: Any = None
    sandbox_provider: Any = None
    sandbox_session_key: Optional[str] = None
    sandbox_session_service: Any = None
    attached_files: Optional[List[Dict]] = None

    def __init__(
        self,
        agent: Agent,
        user_context: Optional[Dict] = None,
        working_dir: Optional[str] = None,
        sandbox_handle: Optional[Any] = None,
        sandbox_provider: Optional[Any] = None,
        sandbox_session_key: Optional[str] = None,
        sandbox_session_service: Optional[Any] = None,
        attached_files: Optional[List[Dict]] = None,
    ) -> None:
        super().__init__(
            agent=agent,
            user_context=user_context,
            working_dir=working_dir,
            sandbox_handle=sandbox_handle,
            sandbox_provider=sandbox_provider,
            sandbox_session_key=sandbox_session_key,
            sandbox_session_service=sandbox_session_service,
            attached_files=attached_files,
        )

        self.agent = agent
        self.user_context = user_context
        self.working_dir = working_dir
        self.sandbox_handle = sandbox_handle
        self.sandbox_provider = sandbox_provider
        self.sandbox_session_key = sandbox_session_key
        self.sandbox_session_service = sandbox_session_service
        self.attached_files = attached_files or []
        self.name = sanitize_identifier(agent.name)
        self.description = agent.description or "Agent tool"
        # The LLM is built lazily (_ensure_llm): a retired AI service must only fail the
        # parent when this tool is invoked, not on every turn it is merely attached.
        if getattr(agent, "ai_service", None) is None:
            raise ValueError("No LLM found for agent")
        self.llm = None
        self.react_agent = None
        self.mcp_client = None

    def _ensure_llm(self) -> Any:
        """Build the sub-agent's LLM on first use. Raises ``ServiceRetiredError`` if retired."""
        if self.llm is None:
            self.llm = get_llm(self.agent)
            if self.llm is None:
                raise ValueError("No LLM found for agent")
        return self.llm

    @classmethod
    async def create(
        cls,
        agent: Agent,
        user_context: Optional[Dict] = None,
        working_dir: Optional[str] = None,
        sandbox_handle: Optional[Any] = None,
        sandbox_provider: Optional[Any] = None,
        sandbox_session_key: Optional[str] = None,
        sandbox_session_service: Optional[Any] = None,
        attached_files: Optional[List[Dict]] = None,
        user_message: Optional[str] = None,
        caller_filter: Optional[Dict[str, Any]] = None,
        a2a_turn: Optional[A2ATurnContext] = None,
        agent_silos: Optional[Dict[int, List[AttachedSilo]]] = None,
    ) -> "IACTTool":
        """Build the tool; a retired service used by the sub-agent defers the failure.

        Any ``ServiceRetiredError`` raised while building (LLM, middleware models) is kept
        on the instance and re-raised only when the tool is invoked, so merely attaching a
        tool agent never fails the parent turn.
        """
        instance = cls(
            agent,
            user_context=user_context,
            working_dir=working_dir,
            sandbox_handle=sandbox_handle,
            sandbox_provider=sandbox_provider,
            sandbox_session_key=sandbox_session_key,
            sandbox_session_service=sandbox_session_service,
            attached_files=attached_files,
        )
        try:
            return await cls._build(
                instance, agent, user_context, working_dir, sandbox_handle, sandbox_provider,
                sandbox_session_key, sandbox_session_service, attached_files, user_message,
                caller_filter, a2a_turn, agent_silos,
            )
        except ServiceRetiredError as exc:
            instance.deferred_error = exc
            return instance

    @classmethod
    async def _build(
        cls,
        instance: "IACTTool",
        agent: Agent,
        user_context: Optional[Dict] = None,
        working_dir: Optional[str] = None,
        sandbox_handle: Optional[Any] = None,
        sandbox_provider: Optional[Any] = None,
        sandbox_session_key: Optional[str] = None,
        sandbox_session_service: Optional[Any] = None,
        attached_files: Optional[List[Dict]] = None,
        user_message: Optional[str] = None,
        caller_filter: Optional[Dict[str, Any]] = None,
        a2a_turn: Optional[A2ATurnContext] = None,
        agent_silos: Optional[Dict[int, List[AttachedSilo]]] = None,
    ) -> "IACTTool":
        """Build an agent-as-tool, including the sub-agent's MCP tools.

        MCP tools are loaded with an awaited MultiServerMCPClient, which is not
        possible inside a synchronous ``__init__``; hence this async factory. It
        is the only supported way to obtain a ready-to-use ``IACTTool``.

        ``user_message`` is the parent turn's user message, forwarded down from
        ``create_agent``/``discover_tool`` purely so this sub-agent's own skill-router
        pass (``agent.skill_router_enabled``, see ``_resolve_skills_for_prompt``) has
        the same routing signal the top-level agent has — it is otherwise unused here.

        Args:
            caller_filter: Optional flat ``{field: value}`` filter already
                whitelisted against the root orchestrator's own
                ``exposed_chat_filters`` (Gate 1, in ``create_agent``). It is
                forwarded unchanged to nested tool-agents — a nested
                orchestrator's own sub-agents get a shot at the same
                already-whitelisted fields, no re-derivation needed. Each
                sub-agent's silo retriever applies its own silo-scoped
                whitelist on top (Gate 2, in
                ``_resolve_and_build_retriever_tool``) before merging it into
                the existing RAG precedence resolution.
            agent_silos: The turn's ``load_agent_silos`` result; loaded here when
                the tool is built on its own.
        """
        instance._ensure_llm()
        if agent_silos is None:
            agent_silos = await asyncio.to_thread(load_agent_silos, agent.agent_id)

        tools = []
        # Add nested tool agents recursively
        for tool in agent.tool_associations:
            sub_agent = tool.tool
            if sub_agent.is_internal_chat:
                logger.error("Skipping internal chat agent %s used as a tool (must never happen)", sub_agent.agent_id)
                continue
            tools.append(await discover_tool(
                sub_agent, user_context=user_context, attached_files=attached_files,
                user_message=user_message, caller_filter=caller_filter,
                a2a_turn=a2a_turn, agent_silos=agent_silos,
            ))

        # Add base useful tools
        tools.append(fetch_file_in_base64)

        # Add one retriever per attached silo. The sub-agent uses the same dynamic
        # metadata-aware tools as the root agent, driven by its OWN RAG config
        # (rag_k / rag_search_type / rag_score_threshold / rag_fixed_filters /
        # rag_max_retrieval_calls). Gate 1 (in create_agent) already whitelisted
        # caller_filter by field name against the orchestrator's own
        # exposed_chat_filters; here Gate 2 additionally scopes it down to fields
        # each of THIS sub-agent's silos declares (_resolve_and_build_retriever_tool),
        # before it is merged into the existing RAG precedence resolution.
        silos = agent_silos.get(agent.agent_id)
        if silos:
            # Off the event loop: resolution + construction do synchronous DB work.
            tools.extend(await asyncio.to_thread(
                _build_search_tools,
                agent,
                silos,
                {"filter": caller_filter} if caller_filter else None,
            ))

        if agent.enable_code_interpreter and working_dir and sandbox_handle is not None and sandbox_provider is None:
            try:
                sandbox_provider = resolve_provider(agent)
                instance.sandbox_provider = sandbox_provider
            except SandboxProviderUnavailableError as exc:
                if isinstance(exc, SandboxServiceRetiredError):
                    logger.debug("Skipping code interpreter tools for sub-agent %s: sandbox service retired",
                                 agent.agent_id)
                else:
                    logger.warning(
                        "Skipping code interpreter tools for sub-agent %s: %s",
                        agent.agent_id,
                        exc,
                    )

        if agent.enable_code_interpreter and working_dir and sandbox_handle is not None and sandbox_provider is not None:
            repl_tools = create_sandbox_repl_tools(
                sandbox_handle,
                sandbox_provider,
                session_key=sandbox_session_key,
                session_service=sandbox_session_service,
            )
            tools.extend(repl_tools)
            logger.info(
                "Shared sandbox REPL tools added for sub-agent %s "
                "(languages=%s, working_dir=%s, sandbox_id=%s, provider=%s)",
                agent.agent_id,
                [t.name for t in repl_tools],
                working_dir,
                _sandbox_id_for_log(sandbox_handle),
                sandbox_handle.provider_name,
            )

        # A2A tools of the sub-agent share the root turn context (workspace, conversation scope,
        # receive budget) and reserve their names before external MCP tools, like create_agent. Without
        # a root turn (a2a_turn None) none are offered. Built before the approval filter below, so gated
        # A2A tools are withheld like any tool.
        a2a_names: set = set()
        if a2a_turn is not None:
            a2a_names = _add_a2a_tools(await _load_a2a_specs(agent.agent_id), a2a_turn, tools)

        # Add MCP tools — mirrors create_agent. A failing MCP server degrades the
        # sub-agent but never breaks its construction.
        try:
            logger.info(f"Starting MCP tools loading for sub-agent {agent.agent_id}...")
            instance.mcp_client = await MCPClientManager().get_client(agent, user_context)
            if instance.mcp_client:
                mcp_tools = await asyncio.wait_for(
                    instance.mcp_client.get_tools(), timeout=MCP_TOOLS_TIMEOUT
                )
                logger.info(
                    f"MCP tools loaded successfully for sub-agent {agent.agent_id}: "
                    f"{len(mcp_tools)} tools"
                )
                _prepare_mcp_tools(mcp_tools)
                mcp_tools = _drop_a2a_name_collisions(mcp_tools, a2a_names, agent.agent_id)
                if mcp_tools:
                    tools.extend(mcp_tools)
        except asyncio.TimeoutError:
            logger.warning(
                f"MCP tools loading timed out for sub-agent {agent.agent_id} "
                f"after {MCP_TOOLS_TIMEOUT}s — sub-agent will continue without MCP tools"
            )
            instance.mcp_client = None
        except Exception as e:
            root_cause = _extract_mcp_root_causes(e) if isinstance(e, BaseExceptionGroup) else str(e)
            logger.warning(
                f"MCP tools unavailable for sub-agent {agent.agent_id} "
                f"(will continue without them): {root_cause}"
            )
            logger.debug("Full MCP tools loading error for sub-agent:", exc_info=True)
            instance.mcp_client = None

        # Build system prompt with optional skills section (LangChain v1 pattern)
        tool_system_prompt = agent.system_prompt or ""
        # Inject current date to avoid need for a tool call
        current_date = datetime.now().strftime("%Y-%m-%d")
        tool_system_prompt += f"\n\nToday's date is {current_date}."
        if agent.system_prompt:
            # Finding 3/5 fix: reuse the shared resolve -> snapshot -> route -> render
            # pipeline (see `_resolve_skills_for_prompt`) instead of calling
            # `generate_skills_system_prompt_section(agent.skill_associations)` directly
            # on the lazy-loaded ORM relationship — that reintroduced an N+1 query per
            # turn (1 for the association list + 1 per attached skill) and never reached
            # the opt-in skill router even when `skill_router_enabled` was set.
            _, skills_section = await _resolve_skills_for_prompt(
                agent, user_message=user_message, llm=instance.llm,
            )
            if skills_section:
                tool_system_prompt = tool_system_prompt + "\n" + skills_section

        if working_dir:
            tool_system_prompt = (
                tool_system_prompt
                + "\n\n<workspace>\n"
                + f"Working directory: {working_dir}\n"
                + "Workspace layout:\n"
                + "- input/: user-provided files. Treat these as source material.\n"
                + "- work/: scratch files, scripts, dependencies, extracted content, and intermediate data.\n"
                + "- output/: final files intended for the user to download.\n"
                + "User-uploaded files are available under input/; reference them as input/<filename>.\n"
                + "</workspace>"
            )

        if agent.enable_code_interpreter and working_dir and sandbox_handle is not None and sandbox_provider is not None:
            _ci_languages = sandbox_provider.get_supported_languages()
            _tool_names = ", ".join(f"`{_tool_name_for_language(lang)}`" for lang in _ci_languages)
            tool_system_prompt = (
                tool_system_prompt
                + "\n\n<code_interpreter>\n"
                + f"You have access to the following code execution tools: {_tool_names}.\n"
                + "They run in the same sandbox used by the parent agent and sibling tools.\n"
                + "Read uploaded files from input/<filename>.\n"
                + "Use work/ for temporary files, package installs, scripts, and dependencies.\n"
                + "Save only final user-facing deliverables in output/ and print the output/<filename> path.\n"
                + "</code_interpreter>"
            )

        # A sub-agent runs inside the caller's tool call and cannot pause for a person, so
        # the tools its approval rules gate are withheld (never run unapproved). Its other
        # middlewares (guardrails, PII, limits, summarization) apply as in a direct chat.
        from tools.middleware.factory import build_agent_middlewares, tools_needing_approval
        gated = tools_needing_approval(agent)
        if gated:
            withheld = [t.name for t in tools if getattr(t, "name", None) in gated]
            tools = [t for t in tools if getattr(t, "name", None) not in gated]
            if withheld:
                logger.info("Sub-agent %s runs without tools that need approval: %s", agent.agent_id, withheld)

        # Structured output (Data Structure), as in create_agent: the sub-agent answers with
        # its output parser's schema, and the tool returns that JSON to the caller.
        pydantic_model = None
        if agent.output_parser_id is not None:
            try:
                pydantic_model = get_parser_model_by_id(agent.output_parser_id)
                format_instructions = get_output_parser(agent).get_format_instructions()
                tool_system_prompt += (
                    "\n<output_format_instructions>"
                    + format_instructions
                    + "</output_format_instructions>"
                )
            except Exception as e:
                logger.error(f"Error getting Pydantic model for sub-agent {agent.agent_id}: {str(e)}")
                pydantic_model = None

        agent_kwargs: Dict[str, Any] = {}
        if pydantic_model:
            agent_kwargs["response_format"] = pydantic_model

        instance.react_agent = create_langchain_agent(
            model=instance.llm,
            tools=tools,
            system_prompt=tool_system_prompt if tool_system_prompt else None,
            middleware=build_agent_middlewares(agent, instance.llm, include_human_approval=False),
            **agent_kwargs,
        )
        return instance

    def _run(self, query: str, *args, **kwargs) -> str:
        """Synchronous execution of the agent tool"""
        if self.react_agent is None and self.deferred_error is None:
            raise RuntimeError(
                "IACTTool must be built via 'await IACTTool.create(...)' before use."
            )
        started_at = datetime.utcnow()
        result = None
        error = None
        try:
            if self.deferred_error is not None:
                raise self.deferred_error
            formatted_prompt = self._format_tool_query(query)
            messages = [HumanMessage(content=formatted_prompt)]
            result = self.react_agent.invoke({"messages": messages})
            return self._extract_result(result)
        except ServiceRetiredError as e:
            error = e
            raise
        except Exception as e:
            error = e
            logger.error(f"Error executing agent tool {self.name}: {str(e)}")
            return f"Error executing agent tool: {str(e)}"
        finally:
            self._record_metrics(query, started_at, result, error)
            if error is None:
                _record_tool_agent_usage(self.agent.agent_id)

    def _record_metrics(self, query: str, started_at: datetime, result: Any, error: Optional[Exception]) -> None:
        """Record this sub-agent run as an AGENT_AS_TOOL execution linked to its parent."""
        from services.agent_metrics_recorder import record_agent_execution

        finished_at = datetime.utcnow()
        record_agent_execution(
            event_id=str(uuid.uuid4()),
            fresh_agent=self.agent,
            user_context={
                **(self.user_context or {}),
                'parent_execution_id': (self.user_context or {}).get('current_event_id'),
                'caller_type_override': 'AGENT_AS_TOOL',
            },
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=int((finished_at - started_at).total_seconds() * 1000),
            status="ERROR" if error is not None else "SUCCESS",
            error_code=type(error).__name__ if error is not None else None,
            error_message=str(error)[:2000] if error is not None else None,
            result=result if isinstance(result, dict) else None,
            image_files=[],
            message=query,
        )

    def _format_tool_query(self, query: str) -> str:
        """Apply the sub-agent prompt template to a tool query."""
        if self.agent.prompt_template:
            try:
                return self.agent.prompt_template.format(question=query)
            except KeyError:
                try:
                    return self.agent.prompt_template.format(query=query)
                except KeyError:
                    logger.warning(
                        f"Could not format prompt_template for agent {self.agent.name}, using query directly"
                    )
        return query

    def _extract_result(self, result: Any) -> str:
        """Return the sub-agent's structured output as JSON if it has one, else its last message."""
        if isinstance(result, dict) and result.get("structured_response") is not None:
            parsed = parse_agent_response(result["structured_response"], self.agent)
            if isinstance(parsed, str):
                return parsed
            return json.dumps(parsed, ensure_ascii=False, default=str)
        return self._extract_last_message_content(result)

    @staticmethod
    def _extract_last_message_content(result: Any) -> str:
        """Return the last non-empty message content from a LangGraph result/state."""
        if isinstance(result, dict) and "messages" in result:
            messages_list = result["messages"]
            for msg in reversed(messages_list):
                if hasattr(msg, 'content') and msg.content:
                    return str(msg.content)
            if messages_list:
                last_msg = messages_list[-1]
                return str(last_msg.content) if hasattr(last_msg, 'content') else str(last_msg)
        return str(result)

    def _get_stream_writer_or_none(self):
        try:
            from langgraph.config import get_stream_writer

            return get_stream_writer()
        except Exception:
            return None

    def _emit_subagent_stream_event(self, writer: Any, event: dict) -> None:
        """Forward a nested sub-agent event to the parent graph custom stream."""
        if writer is None or not isinstance(event, dict):
            return

        event_type = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}

        if event_type in {"tool_start", "tool_end", "thinking"}:
            raw_tool_call_id = data.get("tool_call_id")
            data = {
                **data,
                "parent_tool_name": self.name,
                "subagent_name": self.agent.name,
                "subagent_id": self.agent.agent_id,
            }
            if raw_tool_call_id:
                data["raw_tool_call_id"] = raw_tool_call_id
                data["tool_call_id"] = f"{self.name}:{self.agent.agent_id}:{raw_tool_call_id}"
            try:
                writer({"type": event_type, "data": data})
            except Exception:
                pass
            return

        if event_type == "code_output":
            try:
                writer({
                    "type": "code_output",
                    "tool_name": data.get("tool_name"),
                    "stream": data.get("stream", "stdout"),
                    "line": data.get("line", ""),
                    "parent_tool_name": self.name,
                    "subagent_name": self.agent.name,
                    "subagent_id": self.agent.agent_id,
                })
            except Exception:
                pass

    async def _arun(self, query: str, *args, **kwargs) -> str:
        """Asynchronous execution of the agent tool"""
        if self.react_agent is None and self.deferred_error is None:
            raise RuntimeError(
                "IACTTool must be built via 'await IACTTool.create(...)' before use."
            )
        started_at = datetime.utcnow()
        result = None
        error = None
        interrupted = False
        try:
            if self.deferred_error is not None:
                raise self.deferred_error
            formatted_prompt = self._format_tool_query(query)
            messages = [HumanMessage(content=formatted_prompt)]
            stream_writer = self._get_stream_writer_or_none()

            if stream_writer is None:
                result = await self.react_agent.ainvoke({"messages": messages})
                return self._extract_result(result)

            if not hasattr(self.react_agent, "astream"):
                result = await self.react_agent.ainvoke({"messages": messages})
                return self._extract_result(result)

            from tools.streaming_utils import map_stream_event

            latest_state: Any = None
            structured_response: Any = None
            turn_messages: list = []
            async for mode, chunk in self.react_agent.astream(
                {"messages": messages},
                stream_mode=["updates", "custom"],
            ):
                if mode == "updates" and isinstance(chunk, dict):
                    for state_delta in chunk.values():
                        if not isinstance(state_delta, dict):
                            continue
                        if state_delta.get("structured_response") is not None:
                            structured_response = state_delta["structured_response"]
                        if "messages" in state_delta:
                            latest_state = state_delta
                            turn_messages.extend(state_delta["messages"] or [])

                events = map_stream_event(mode, chunk)
                if not events:
                    continue
                for event in events:
                    self._emit_subagent_stream_event(stream_writer, event)

            result = {"messages": turn_messages}
            if structured_response is not None:
                return self._extract_result({"structured_response": structured_response})
            if latest_state is not None:
                return self._extract_last_message_content(latest_state)

            return ""

        except ServiceRetiredError as e:
            error = e
            raise
        except Exception as e:
            error = e
            logger.error(f"Error executing agent tool {self.name} (async): {str(e)}")
            return f"Error executing agent tool: {str(e)}"
        except BaseException:
            interrupted = True  # e.g. CancelledError: not a completed use
            raise
        finally:
            self._record_metrics(query, started_at, result, error)
            if error is None and not interrupted:
                _schedule_tool_agent_usage(self.agent.agent_id)


async def _execute_tool_agent_ocr(
    agent_id: int,
    pdf_path: str,
    user_context: Dict,
) -> Dict[str, Any]:
    """Delegate to AgentExecutionService.execute_agent_ocr synchronously."""
    from sqlalchemy.orm import Session
    from db.database import SessionLocal
    from services.agent_execution_service import AgentExecutionService
    from fastapi import UploadFile as FastAPIUploadFile

    db: Session = SessionLocal()
    try:
        # Wrap pdf_path in an in-memory UploadFile so we can reuse
        # AgentExecutionService.execute_agent_ocr without duplicating OCR logic.
        class _PathUploadFile(FastAPIUploadFile):
            """Thin UploadFile wrapper backed by a file path."""
            _file: Any = None

            def __init__(self, file_path: str) -> None:
                super().__init__(
                    filename=os.path.basename(file_path),
                    file=open(file_path, "rb"),
                )
                self._file = self.file  # keep reference alive

        upload = _PathUploadFile(pdf_path)
        # execute_agent_ocr counts this run (request_count / last_used_date) itself, unlike IACTTool.
        exec_svc = AgentExecutionService()
        return await exec_svc.execute_agent_ocr(
            agent_id=agent_id,
            pdf_file=upload,
            user_context=user_context,
            for_api=True,
            db=db,
        )
    finally:
        db.close()

        if upload is not None:
            upload.file.close()


class IACTOCRTool(BaseTool):
    """
    Tool wrapper for OCR agents.

    PDF documents are discovered automatically from
    self.attached_files.

    When one or more PDFs are attached, OCR processing is executed.
    Otherwise the tool falls back to normal chat behaviour.
    """

    name: str = "ocr_agent_tool"
    description: str = "OCR agent tool for extracting text from PDF documents"
    args_schema: Type[BaseModel] = AgentToolInput
    agent: Agent
    user_context: Optional[Dict] = None
    react_agent: Any = None
    mcp_client: Any = None
    llm: Any = None
    deferred_error: Any = None  # see IACTTool.deferred_error
    has_memory: bool = False
    memory_max_messages: int = 20
    memory_max_tokens: int = 4000
    memory_summarize_threshold: int = DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
    output_parser_id: Optional[int] = None
    temperature: float = DEFAULT_AGENT_TEMPERATURE
    attached_files: Optional[List[Dict]] = None

    def __init__(
        self,
        agent: Agent,
        user_context: Optional[Dict] = None,
        attached_files: Optional[List[Dict]] = None,
    ) -> None:
        super().__init__(agent=agent, user_context=user_context)
        self.agent = agent
        self.user_context = user_context
        self.attached_files = attached_files or []
        self.name = sanitize_identifier(agent.name)
        self.description = agent.description or "OCR agent tool"
        # LLM built lazily (_ensure_llm), see IACTTool.
        self.llm = None
        if getattr(agent, "ai_service", None) is None:
            logger.warning(
                "OCR agent %s has no configured LLM; OCR will not work until service_id is set",
                agent.name,
            )
        self.react_agent = None
        self.mcp_client = None
        self.has_memory = getattr(agent, "has_memory", False) or False
        self.memory_max_messages = getattr(agent, "memory_max_messages", 20) or 20
        self.memory_max_tokens = getattr(agent, "memory_max_tokens", 4000)
        self.memory_summarize_threshold = (
            getattr(agent, "memory_summarize_threshold", DEFAULT_MEMORY_SUMMARIZE_THRESHOLD)
            or DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
        )
        self.output_parser_id = getattr(agent, "output_parser_id", None)
        self.temperature = getattr(agent, "temperature", DEFAULT_AGENT_TEMPERATURE) or DEFAULT_AGENT_TEMPERATURE

    def _ensure_llm(self) -> Any:
        """Build the LLM on first use. Raises ``ServiceRetiredError`` if the service is retired."""
        if self.llm is None:
            self.llm = get_llm(self.agent, is_vision=False)
            if self.llm is None:
                raise ValueError("No LLM found for agent")
        return self.llm

    @classmethod
    async def create(
        cls,
        agent: Agent,
        user_context: Optional[Dict] = None,
        attached_files: Optional[List[Dict]] = None,
        user_message: Optional[str] = None,
        caller_filter: Optional[Dict[str, Any]] = None,
        a2a_turn: Optional[A2ATurnContext] = None,
        agent_silos: Optional[Dict[int, List[AttachedSilo]]] = None,
    ) -> "IACTOCRTool":
        """Build an OCR agent-as-tool with MCP support.

        Similar to ``IACTTool.create`` but adds OCR-specific validation
        and tools.  A failing MCP server degrades the sub-agent but never
        breaks construction.

        ``user_message`` is forwarded from the parent turn purely to feed this
        sub-agent's own opt-in skill-router pass — see ``IACTTool.create``.
        ``caller_filter`` and ``agent_silos`` are only forwarded to nested tool-agents
        (OCR agents have no silo).
        ``a2a_turn`` is forwarded to nested tool-agents only: an OCR agent itself is offered no A2A tools
        (it extracts text from PDFs and has no approval gate to withhold them).
        """
        instance = cls(agent, user_context=user_context, attached_files=attached_files)
        try:
            return await cls._build(
                instance, agent, user_context, attached_files, user_message, caller_filter, a2a_turn, agent_silos
            )
        except ServiceRetiredError as exc:
            # Deferred to invocation (see IACTTool.create); already logged once by the guard.
            instance.deferred_error = exc
            return instance

    @classmethod
    async def _build(
        cls,
        instance: "IACTOCRTool",
        agent: Agent,
        user_context: Optional[Dict],
        attached_files: Optional[List[Dict]],
        user_message: Optional[str],
        caller_filter: Optional[Dict[str, Any]] = None,
        a2a_turn: Optional[A2ATurnContext] = None,
        agent_silos: Optional[Dict[int, List[AttachedSilo]]] = None,
    ) -> "IACTOCRTool":
        try:
            instance._ensure_llm()
        except ServiceRetiredError:
            raise
        except Exception:
            # Lenient as before: __init__ already warned that OCR needs service_id.
            instance.llm = None

        tools: list = [fetch_file_in_base64]

        # Nested tool agents — only recurse into non-OCR agents, because
        for t in agent.tool_associations:
            sub_agent = t.tool
            if sub_agent.is_internal_chat:
                logger.error("Skipping internal chat agent %s used as a tool (must never happen)", sub_agent.agent_id)
                continue
            nested = await discover_tool(
                sub_agent, user_context=user_context, attached_files=attached_files,
                user_message=user_message, caller_filter=caller_filter,
                a2a_turn=a2a_turn, agent_silos=agent_silos,
            )
            tools.append(nested)

        # MCP tools
        try:
            logger.info(f"Starting MCP tools loading for OCR sub-agent {agent.agent_id}...")
            instance.mcp_client = await MCPClientManager().get_client(agent, user_context)
            if instance.mcp_client:
                mcp_tools = await instance.mcp_client.get_tools()
                logger.info(
                    f"MCP tools loaded successfully for OCR sub-agent {agent.agent_id}: "
                    f"{len(mcp_tools)} tools"
                )
                _prepare_mcp_tools(mcp_tools)
                if mcp_tools:
                    tools.extend(mcp_tools)
        except Exception as e:
            logger.error(
                f"Error loading MCP tools for OCR sub-agent {agent.agent_id}: {e}",
                exc_info=True,
            )
            instance.mcp_client = None

        # System prompt — same pattern as IACTTool
        tool_system_prompt = agent.system_prompt or ""
        current_date = datetime.now().strftime("%Y-%m-%d")
        tool_system_prompt += f"\n\nToday's date is {current_date}."
        if agent.system_prompt:
            # Finding 3/5 fix — see the matching comment in IACTTool.create.
            _, skills_section = await _resolve_skills_for_prompt(
                agent, user_message=user_message, llm=instance.llm,
            )
            if skills_section:
                tool_system_prompt = tool_system_prompt + "\n" + skills_section

        instance.react_agent = create_langchain_agent(
            model=instance.llm,
            tools=tools,
            system_prompt=tool_system_prompt if tool_system_prompt else None,
        )
        return instance

    def _run(self, query: str, **kwargs: Any) -> str:
        """Synchronous execution of the OCR agent tool."""
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                self._arun(query=query)
            )
        finally:
            loop.close()

    async def _arun(
        self,
        query: str,
        **kwargs: Any,
    ) -> str:
        """Asynchronous execution of the OCR agent tool."""

        if self.deferred_error is not None:
            raise self.deferred_error

        if self.react_agent is None:
            raise RuntimeError(
                "IACTOCRTool must be built via 'await IACTOCRTool.create(...)' before use."
            )

        pdf_files = [
            f for f in self.attached_files
            if f.get("type") == "pdf"
        ]

        #
        # OCR PATH
        #
        if pdf_files:

            results = []

            for pdf_file in pdf_files:

                pdf_path = pdf_file.get("file_path")
                filename = pdf_file.get("filename", "unknown.pdf")

                if not pdf_path:
                    results.append({
                        "file": filename,
                        "error": "PDF file path not found"
                    })
                    continue

                try:
                    pdf_path = resolve_within(get_app_config()["TMP_BASE_FOLDER"], pdf_path)
                except UnsafePathError:
                    results.append({"file": filename, "error": "PDF file path not found"})
                    continue

                if not os.path.exists(pdf_path):
                    results.append({
                        "file": filename,
                        "error": f"PDF file not found: {pdf_path}"
                    })
                    continue

                try:

                    ocr_result = await _execute_tool_agent_ocr(
                        agent_id=self.agent.agent_id,
                        pdf_path=pdf_path,
                        user_context=self.user_context,
                    )

                    # execute_agent_ocr(for_api=True) already unwraps the
                    # OCR result to its "content" (the output-parser dict).
                    results.append({
                        "file": filename,
                        "content": ocr_result,
                    })

                except ServiceRetiredError:
                    raise
                except Exception as exc:

                    logger.exception(
                        "OCR failed for %s",
                        filename
                    )

                    results.append({
                        "file": filename,
                        "error": str(exc)
                    })

            return json.dumps(
                results,
                indent=2,
                ensure_ascii=False,
                default=str,
            )

        #
        # CHAT FALLBACK PATH
        #
        if self.agent.prompt_template:
            try:
                formatted_prompt = self.agent.prompt_template.format(
                    question=query
                )
            except KeyError:
                try:
                    formatted_prompt = self.agent.prompt_template.format(
                        query=query
                    )
                except KeyError:
                    logger.warning(
                        "Could not format prompt_template for OCR agent %s, using query directly",
                        self.agent.name,
                    )
                    formatted_prompt = query
        else:
            formatted_prompt = query

        messages = [
            HumanMessage(content=formatted_prompt)
        ]

        try:

            result = await self.react_agent.ainvoke(
                {"messages": messages}
            )

            if isinstance(result, dict) and "messages" in result:

                messages_list = result["messages"]

                for msg in reversed(messages_list):
                    if hasattr(msg, "content") and msg.content:
                        return str(msg.content)

                if messages_list:
                    last_msg = messages_list[-1]

                    return (
                        str(last_msg.content)
                        if hasattr(last_msg, "content")
                        else str(last_msg)
                    )

            return str(result)

        except ServiceRetiredError:
            raise
        except Exception as e:

            logger.error(
                "Error executing OCR chat fallback: %s",
                e,
            )

            return f"Error executing agent tool: {str(e)}"


async def discover_tool(
    agent: Agent,
    user_context: Optional[Dict] = None,
    working_dir: Optional[str] = None,
    sandbox_handle: Optional[Any] = None,
    sandbox_provider: Optional[Any] = None,
    sandbox_session_key: Optional[str] = None,
    sandbox_session_service: Optional[Any] = None,
    attached_files: Optional[List[Dict]] = None,
    user_message: Optional[str] = None,
    caller_filter: Optional[Dict[str, Any]] = None,
    a2a_turn: Optional[A2ATurnContext] = None,
    agent_silos: Optional[Dict[int, List[AttachedSilo]]] = None,
) -> BaseTool:
    """Return the appropriate tool wrapper for *agent*.

    Routes to :class:`IACTOCRTool` when the agent is an OCR agent
    (``type == 'ocr_agent'``), otherwise to :class:`IACTTool`. Sandbox
    parameters are only meaningful for :class:`IACTTool` — OCR agents
    don't support code interpreter.
    ``caller_filter`` is the Gate-1-whitelisted chat filter, forwarded to the
    sub-agent's silo retriever (see ``IACTTool.create``).

    ``user_message`` is the current turn's user message, forwarded straight through
    from the top-level ``create_agent`` call (and recursively from nested
    ``IACTTool``/``IACTOCRTool`` builders) purely to feed each sub-agent's own opt-in
    skill-router pass (Finding 5) — see ``_resolve_skills_for_prompt``.
    """
    if agent.type == "ocr_agent":
        return await IACTOCRTool.create(
            agent, user_context=user_context, attached_files=attached_files,
            user_message=user_message, caller_filter=caller_filter, a2a_turn=a2a_turn,
            agent_silos=agent_silos,
        )
    return await IACTTool.create(
        agent,
        user_context=user_context,
        working_dir=working_dir,
        sandbox_handle=sandbox_handle,
        sandbox_provider=sandbox_provider,
        sandbox_session_key=sandbox_session_key,
        sandbox_session_service=sandbox_session_service,
        attached_files=attached_files,
        user_message=user_message,
        caller_filter=caller_filter,
        a2a_turn=a2a_turn,
        agent_silos=agent_silos,
    )


_SEARCH_ERROR_MSG = "The knowledge base search failed; try rephrasing or removing filters."


def _format_docs_with_metadata(docs: List[Document]) -> str:
    """Serialize retrieved documents as a text block with metadata for the LLM."""
    parts: List[str] = []
    for doc in docs:
        metadata_str = json.dumps(doc.metadata, ensure_ascii=False) if doc.metadata else "{}"
        parts.append(f"Content: {doc.page_content}\nMetadata: {metadata_str}")
    return "\n\n---\n\n".join(parts)


def _capture_silo_data(silo: Silo) -> dict:
    """Extract all silo ORM data needed by the retrieval coroutine into plain values.

    After this call the coroutine never accesses the ORM object or its lazy
    relationships, avoiding DetachedInstanceError.
    """
    metadata_definition = getattr(silo, "metadata_definition", None)
    captured_fields_list: List[dict] = []
    if metadata_definition is not None:
        for fspec in (metadata_definition.fields or []):
            if isinstance(fspec, dict) and fspec.get("name"):
                captured_fields_list.append(dict(fspec))

    return {
        "silo_id": silo.silo_id,
        "vector_db_type": getattr(silo, "vector_db_type", None) or "PGVECTOR",
        "captured_fields_list": captured_fields_list,
        "captured_metadata_def": (
            _types.SimpleNamespace(fields=captured_fields_list)
            if captured_fields_list
            else None
        ),
        "metadata_field_types": {
            f["name"]: f.get("type", "str") for f in captured_fields_list
        },
    }


def _build_pinned_filter(
    raw_caller_filter: dict,
    captured_metadata_def: Any,
    vector_db_type: str,
) -> dict:
    """Convert the caller's flat {field: value} filter to a backend filter dict.

    Skips the field whitelist (validate_clauses) so undeclared fields pass through —
    pinned filters come from trusted caller code, not the LLM. Type coercion is applied
    using declared field types; undeclared fields are treated as str.
    """
    from tools.vector_stores.metadata_filters import (
        MetadataFilterClause,
        convert_clause_types,
        flat_filter_clause,
        to_backend_filter,
    )

    clauses: List[MetadataFilterClause] = []
    for field, value in raw_caller_filter.items():
        clause = flat_filter_clause(field, value)
        if clause is None:
            logger.warning(
                "get_retriever_tool: could not build pinned clause for field '%s' — skipped",
                field,
            )
            continue
        clauses.append(clause)

    if not clauses:
        return {}

    typed = convert_clause_types(clauses, captured_metadata_def)
    return to_backend_filter(typed)


def _build_llm_filter(
    metadata_kwargs: dict,
    metadata_field_types: dict,
    captured_metadata_def: Any,
    vector_db_type: str,
    tool_name: str,
) -> dict:
    """Build a backend filter dict from LLM-inferred kwargs.

    Applies the strict field whitelist (only declared fields pass) — LLM input
    is untrusted.
    """
    from tools.vector_stores.metadata_filters import MetadataFilterClause, build_filter_dict

    llm_clauses: List[MetadataFilterClause] = []
    for field, value in metadata_kwargs.items():
        if value is None:
            continue
        if field not in metadata_field_types:
            logger.warning(
                "get_retriever_tool[%s]: field '%s' not in metadata_definition — skipped (AC-5)",
                tool_name,
                field,
            )
            continue
        try:
            llm_clauses.append(MetadataFilterClause(field=field, op="$eq", value=value))
        except Exception:
            logger.warning(
                "get_retriever_tool[%s]: could not build LLM clause for field '%s' — skipped",
                tool_name,
                field,
            )

    if not llm_clauses:
        return {}
    return build_filter_dict(llm_clauses, captured_metadata_def, vector_db_type)


async def _run_retrieval(
    silo_id: int,
    call_search_params: Optional[dict],
    query: str,
) -> List[Document]:
    """Invoke SiloService.get_silo_retriever off the event loop, then run ainvoke."""
    retriever = await asyncio.to_thread(
        SiloService.get_silo_retriever, silo_id, call_search_params
    )
    return await retriever.ainvoke(query)


async def _build_fallback_notice(
    silo_id: int,
    llm_filter_fields: List[str],
    distinct_values: dict,
    tool_name: str,
    value_filter: Optional[dict] = None,
) -> str:
    """Build the [notice] string for AC-8 fallback, fetching missing values via thread.

    ``value_filter`` is the agent's fixed filter: only values of the documents it matches are listed.
    """
    from tools.vector_stores.metadata_filters import sanitize_metadata_value, MAX_EXAMPLE_VALUES
    from services.metadata_values_cache_service import MetadataValuesCacheService

    def _fetch(f: str) -> List[str]:
        with SessionLocal() as s:
            return MetadataValuesCacheService.get_distinct_values(
                silo_id=silo_id, field=f, db=s, filter_metadata=value_filter or None,
            )

    notice_parts: List[str] = []
    for field in llm_filter_fields:
        cached_vals = distinct_values.get(field, [])
        if not cached_vals:
            try:
                cached_vals = await asyncio.to_thread(_fetch, field)
            except Exception:
                logger.warning(
                    "get_retriever_tool[%s]: could not fetch distinct values for field '%s'",
                    tool_name,
                    field,
                )
                cached_vals = []

        sanitized = [
            sanitize_metadata_value(str(v))
            for v in cached_vals
            if v is not None
        ]
        sanitized = [v for v in sanitized if v][:MAX_EXAMPLE_VALUES]
        if sanitized:
            notice_parts.append(f"{field}: {', '.join(sanitized)}")

    notice = (
        f"[notice] No results with the inferred filter {llm_filter_fields}; "
        f"retried without it."
    )
    if notice_parts:
        notice += " Existing values — " + "; ".join(notice_parts) + "."
    return notice


def get_retriever_tool(
    silo: Silo,
    search_params: Optional[dict] = None,
    *,
    pinned_filter: Optional[dict] = None,
    budget: Optional[RetrievalBudget] = None,
    blocked: bool = False,
    source_name: Optional[str] = None,
    value_filter: Optional[dict] = None,
) -> Optional[StructuredTool]:
    """Build the dynamic retrieval tool for *silo*.

    All silo ORM state is captured in plain variables at construction time.
    The coroutine never accesses the ORM object directly, avoiding DetachedInstanceError.

    Args:
        silo: Attached Silo ORM instance.
        search_params: Optional caller-level search parameters (tuning only — no
            'filter' key expected when ``pinned_filter`` is provided).
        pinned_filter: Optional pre-built backend filter dict
            ``{field: {op: value}}``.  When provided it is used directly as the
            pinned filter and ``_build_pinned_filter`` is skipped.  When None the
            existing behaviour is preserved: the ``filter`` key from
            ``search_params`` is translated via ``_build_pinned_filter``.
        budget: Search limit of the agent's turn, shared with its other search tools;
            without it the tool has no limit.
        blocked: The silo must not be read: the tool returns no documents and the
            store is never called, not even to sample metadata values.
        source_name: Name of the silo or repository, added to the description
            (for agents with several silos).
        value_filter: The agent's fixed filter as a backend filter. The metadata
            values shown to the model are read under it.

    Returns:
        A StructuredTool whose coroutine performs metadata-aware retrieval,
        or None when silo.silo_id is falsy.
    """
    if not silo.silo_id:
        return None

    from tools.retriever_tool_builder import (
        build_retriever_args_schema,
        build_retriever_description,
        build_retriever_tool_name,
        collect_distinct_values,
    )
    from tools.vector_stores.metadata_filters import merge_filters_and

    captured = _capture_silo_data(silo)
    silo_id: int = captured["silo_id"]
    vector_db_type: str = captured["vector_db_type"]
    captured_fields_list: List[dict] = captured["captured_fields_list"]
    captured_metadata_def = captured["captured_metadata_def"]
    metadata_field_types: dict[str, str] = captured["metadata_field_types"]

    distinct_values: dict[str, List[str]] = {}
    if not blocked:
        with SessionLocal() as db_session:
            distinct_values = collect_distinct_values(silo, db=db_session, filter_metadata=value_filter)

    effective_search_params: Optional[dict] = search_params

    if pinned_filter is not None:
        # Pre-built filter supplied by resolve_search_params — use directly.
        _pinned_filter: dict[str, Any] = pinned_filter
        if _pinned_filter:
            effective_search_params = {**(search_params or {}), "filter": _pinned_filter}
    else:
        # Legacy path: translate search_params["filter"] flat dict.
        _pinned_filter = {}
        if search_params and search_params.get("filter"):
            _pinned_filter = _build_pinned_filter(
                search_params["filter"], captured_metadata_def, vector_db_type
            )
            if _pinned_filter:
                effective_search_params = {**search_params, "filter": _pinned_filter}

    # Alias for closure capture
    resolved_pinned = _pinned_filter

    tool_name: str = build_retriever_tool_name(silo)
    tool_description: str = build_retriever_description(silo, distinct_values)
    if source_name:
        tool_description = f"Knowledge base: {source_name}\n\n{tool_description}"
    args_schema = build_retriever_args_schema(silo, distinct_values)

    calls = budget or RetrievalBudget(None)

    async def _search(query: str, **metadata_kwargs: Any) -> Tuple[str, List[Document]]:
        if not calls.take():
            logger.info(
                "get_retriever_tool[%s]: retrieval ceiling reached (%d/%d)",
                tool_name, calls.used, calls.limit,
            )
            return (
                "Search limit reached — answer with the information you already have "
                "or state what is missing.",
                [],
            )
        call_number = calls.used
        if blocked:
            return ("0 results. No documents are available from this knowledge base.", [])

        llm_filter = _build_llm_filter(
            metadata_kwargs, metadata_field_types, captured_metadata_def,
            vector_db_type, tool_name,
        )
        merged_filter = merge_filters_and(resolved_pinned, llm_filter)

        if merged_filter:
            base = dict(effective_search_params) if effective_search_params else {}
            call_search_params: Optional[dict] = {**base, "filter": merged_filter}
        else:
            call_search_params = effective_search_params

        applied_fields = list(merged_filter.keys()) if merged_filter else []
        logger.info(
            "get_retriever_tool[%s]: call #%d — applied filter fields=%s",
            tool_name, call_number, applied_fields or "(none)",
        )

        try:
            docs: List[Document] = await _run_retrieval(silo_id, call_search_params, query)
        except ServiceRetiredError:
            raise
        except Exception as exc:
            # No message nor traceback: a database error carries the SQL parameters, so the filter values.
            logger.error(
                "get_retriever_tool[%s]: vector store error (%s, sqlstate=%s)",
                tool_name, type(exc).__name__, sqlstate(exc),
            )
            return (_SEARCH_ERROR_MSG, [])

        if not docs and llm_filter:
            logger.info(
                "get_retriever_tool[%s]: 0 results with LLM filter — retrying with pinned only (AC-8)",
                tool_name,
            )
            notice = await _build_fallback_notice(
                silo_id, list(llm_filter.keys()), distinct_values, tool_name, value_filter
            )

            try:
                docs = await _run_retrieval(silo_id, effective_search_params, query)
            except ServiceRetiredError:
                raise
            except Exception as exc:
                # No message nor traceback: a database error carries the SQL parameters, so the filter values.
                logger.error(
                    "get_retriever_tool[%s]: fallback vector store error (%s, sqlstate=%s)",
                    tool_name, type(exc).__name__, sqlstate(exc),
                )
                return (_SEARCH_ERROR_MSG, [])

            filter_label = f"with filter {resolved_pinned}" if resolved_pinned else "(no metadata filter)"
            content = (
                f"{notice}\n\n"
                f"{len(docs)} results {filter_label}\n\n"
                f"{_format_docs_with_metadata(docs)}"
            )
            logger.info(
                "get_retriever_tool[%s]: fallback retrieved %d docs for silo_id=%d",
                tool_name, len(docs), silo_id,
            )
            return (content, docs)

        filter_label = f"with filter {merged_filter}" if merged_filter else "(no metadata filter)"
        content = (
            f"{len(docs)} results {filter_label}\n\n"
            f"{_format_docs_with_metadata(docs)}"
        )
        logger.info(
            "get_retriever_tool[%s]: retrieved %d docs for silo_id=%d, filter_fields=%s",
            tool_name, len(docs), silo_id, applied_fields or "(none)",
        )
        return (content, docs)

    return StructuredTool.from_function(
        coroutine=_search,
        name=tool_name,
        description=tool_description,
        args_schema=args_schema,
        response_format="content_and_artifact",
        metadata={METRICS_TOOL_TYPE_KEY: "RETRIEVER"},
    )

