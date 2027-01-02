from fastapi import APIRouter, Depends, HTTPException, status, Request, UploadFile, File, Form, Query, BackgroundTasks
from fastapi.responses import StreamingResponse
import os
import re
from typing import Annotated, Any, AsyncGenerator, Dict, List, Optional
from lks_idprovider import AuthContext
from sqlalchemy.orm import Session
import json

from services.a2a_client.errors import A2AClientAppError, safe_message
from services.agent_service import AgentService
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from services.mcp_server_service import MCPServerService
from services.marketplace_service import MarketplaceService
from services.marketplace_quota_service import MarketplaceQuotaService
from services.system_settings_service import SystemSettingsService
from services.user_service import UserService
from db.database import get_db
from schemas.agent_schemas import AgentListItemSchema, AgentDetailSchema, CreateUpdateAgentSchema, UpdatePromptSchema
from schemas.chat_schemas import ChatResponseSchema, ResetResponseSchema, ConversationHistorySchema
from schemas.import_schemas import (
    ConflictMode,
    ImportResponseSchema,
    AgentImportPreviewSchema,
)
from schemas.export_schemas import AgentExportFileSchema
from schemas.marketplace_schemas import (
    MarketplaceVisibilityUpdateSchema,
    MarketplaceProfileCreateUpdateSchema,
    MarketplaceProfileSchema,
)
from services.agent_execution_service import AgentExecutionService
from services.agent_streaming_service import AgentStreamingService
from tools.stream_guard import guard_agent_stream
from services.chat_attachment_service import ChatAttachmentService
from services.file_management_service import FileManagementService
from services.playground_media_service import PlaygroundMediaService
from routers.internal.auth_utils import get_current_user_oauth
from routers.controls.file_size_limit import enforce_file_size_limit
from routers.controls.app_error_route import app_error_route
from routers.controls.role_authorization import require_min_role, AppRole, has_min_role
from models.agent import MarketplaceVisibility

from utils.logger import get_logger
from utils.error_handlers import ConflictError, NotFoundError, ValidationError
from utils.service_lifecycle import ServiceRetiredError

logger = get_logger(__name__)

agents_router = APIRouter(
    route_class=app_error_route(A2AClientAppError, ConflictError, NotFoundError, message_for=safe_message)
)

AGENT_NOT_FOUND_ERROR = "Agent not found"
INTERNAL_SERVER_ERROR = "Internal server error"
_SILO_SELECTION = re.compile(r"([0-9]{1,3}):([0-9]{1,10})")
_MAX_DB_ID = 2_147_483_647

#DEPENDENCIES

def get_agent_service() -> AgentService:
    """Dependency to get AgentService instance"""
    return AgentService()


def _get_agent_or_404(db: Session, agent_id: int, app_id: int = None):
    """Get agent by ID or raise 404. If app_id is provided, also verifies the agent belongs to that app."""
    agent = AgentService().get_agent(db, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=AGENT_NOT_FOUND_ERROR)
    if app_id is not None and agent.app_id != app_id:
        raise HTTPException(status_code=404, detail=AGENT_NOT_FOUND_ERROR)
    return agent


def _get_user_from_auth_context(db: Session, auth_context: AuthContext):
    """Get user from auth context identity."""
    return UserService.get_user_by_id(db, int(auth_context.identity.id))


def _check_marketplace_quota(agent, auth_context: AuthContext, db: Session) -> None:
    """Check if user has exceeded the marketplace call quota for public agents.

    Raises HTTPException 429 if quota is exceeded.
    """
    if agent.marketplace_visibility != MarketplaceVisibility.PUBLIC:
        return
    user = _get_user_from_auth_context(db, auth_context)
    if not user or MarketplaceQuotaService.is_user_exempt(user):
        return
    settings_service = SystemSettingsService(db)
    quota_value = settings_service.get_setting("marketplace_call_quota")
    if quota_value and int(quota_value) > 0:
        quota = int(quota_value)
        if MarketplaceQuotaService.check_quota_exceeded(user.user_id, db, quota):
            current_usage = MarketplaceQuotaService.get_current_month_usage(user.user_id, db)
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Marketplace call quota exceeded for this month. "
                    f"Current usage: {current_usage}/{quota}. "
                    "Quota resets at the start of next month (UTC)."
                ),
            )


def _try_increment_marketplace_usage(agent, auth_context: AuthContext, db: Session) -> None:
    """Increment marketplace usage counter for public agents when applicable."""
    if agent.marketplace_visibility != MarketplaceVisibility.PUBLIC:
        return
    user = _get_user_from_auth_context(db, auth_context)
    if not user or MarketplaceQuotaService.is_user_exempt(user):
        return
    try:
        MarketplaceQuotaService.increment_usage(user.user_id, db)
        logger.debug(f"Incremented marketplace usage for user {user.user_id}")
    except Exception as e:
        logger.error(f"Failed to increment marketplace usage for user {user.user_id}: {e}")


def _parse_silo_selection(values: Optional[List[str]]) -> Dict[int, int]:
    """``["0:12", "1:7"]`` -> ``{0: 12, 1: 7}``; 400 on a malformed or repeated index."""
    selection: Dict[int, int] = {}
    for value in values or []:
        match = _SILO_SELECTION.fullmatch(value)
        index, silo_id = (int(match[1]), int(match[2])) if match else (0, 0)
        if not 0 < silo_id <= _MAX_DB_ID or index in selection:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "silo_selection must be <index>:<silo_id>, with each index given once",
            )
        selection[index] = silo_id
    return selection


class ImportOptions:
    """Grouped import query parameters for the import endpoint."""

    def __init__(
        self,
        conflict_mode: Annotated[ConflictMode, Query()] = ConflictMode.FAIL,
        new_name: Annotated[Optional[str], Query()] = None,
        selected_ai_service_id: Annotated[Optional[int], Query()] = None,
        selected_silo_id: Annotated[Optional[int], Query(
            description="Silo for the first position; ignored when the file bundles that silo",
        )] = None,
        silo_selection: Annotated[Optional[List[str]], Query(
            description=(
                "Repeated <index>:<silo_id>, index being the position of the silo in the file; "
                "the chosen silo is used instead of the one of the file, bundled or not"
            ),
        )] = None,
        selected_output_parser_id: Annotated[Optional[int], Query()] = None,
        import_bundled_silo: Annotated[bool, Query()] = True,
        import_bundled_output_parser: Annotated[bool, Query()] = True,
        import_bundled_mcp_configs: Annotated[bool, Query()] = True,
        import_bundled_agent_tools: Annotated[bool, Query()] = True,
        import_bundled_a2a_connections: Annotated[bool, Query()] = True,
    ):
        self.conflict_mode = conflict_mode
        self.new_name = new_name
        self.selected_ai_service_id = selected_ai_service_id
        self.selected_silo_id = selected_silo_id
        self.silo_selection = silo_selection
        self.selected_output_parser_id = selected_output_parser_id
        self.import_bundled_silo = import_bundled_silo
        self.import_bundled_output_parser = import_bundled_output_parser
        self.import_bundled_mcp_configs = import_bundled_mcp_configs
        self.import_bundled_agent_tools = import_bundled_agent_tools
        self.import_bundled_a2a_connections = import_bundled_a2a_connections


#AGENT MANAGEMENT

@agents_router.post(
    "/preview-import",
    summary="Preview Agent Import",
    tags=["Agents", "Export/Import"],
    response_model=AgentImportPreviewSchema,
)
async def preview_import_agent(
    app_id: int,
    file: Annotated[UploadFile, File()],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Preview agent import without importing.

    Parses the export file and returns a structured preview with
    conflict detection, dependency info, and warnings. Read-only.
    """
    try:
        content = await file.read()
        file_data = json.loads(content)
        export_data = AgentExportFileSchema(**file_data)

        import_service = AgentImportService(db)
        return import_service.preview_import(export_data, app_id)
    except ValueError as e:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Invalid export file: {e}",
        )
    except Exception as e:
        logger.error(
            f"Preview import error: {str(e)}", exc_info=True
        )
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Preview failed",
        )


@agents_router.post("/import",
                   summary="Import Agent",
                   tags=["Agents", "Export/Import"],
                   response_model=ImportResponseSchema,
                   status_code=status.HTTP_201_CREATED)
async def import_agent(
    app_id: int,
    file: Annotated[UploadFile, File()],
    import_options: Annotated[ImportOptions, Depends()],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Import Agent from JSON file.
    
    Note: Conversation history is NOT imported (config only).
    If AI service is not bundled, you must provide selected_ai_service_id.
    """
    try:
        # Parse file
        content = await file.read()
        file_data = json.loads(content)
        export_data = AgentExportFileSchema(**file_data)
        
        # Validate import
        import_service = AgentImportService(db)
        validation = import_service.validate_import(export_data, app_id)
        
        # Check if AI service selection is required but not provided
        if validation.requires_ai_service_selection:
            if import_options.selected_ai_service_id is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "AI service selection required. "
                        "This agent requires an AI service but none is bundled. "
                        "Please provide selected_ai_service_id parameter."
                    )
                )
        
        # Import
        summary = import_service.import_agent(
            export_data,
            app_id,
            import_options.conflict_mode,
            import_options.new_name,
            import_options.selected_ai_service_id,
            import_options.selected_silo_id,
            import_options.selected_output_parser_id,
            import_bundled_silo=import_options.import_bundled_silo,
            import_bundled_output_parser=import_options.import_bundled_output_parser,
            import_bundled_mcp_configs=import_options.import_bundled_mcp_configs,
            import_bundled_agent_tools=import_options.import_bundled_agent_tools,
            import_bundled_a2a_connections=import_options.import_bundled_a2a_connections,
            silo_selection=_parse_silo_selection(import_options.silo_selection),
        )
        
        return ImportResponseSchema(
            success=True,
            message=f"Agent '{summary.component_name}' imported successfully",
            summary=summary
        )
    except HTTPException:
        raise
    except ValueError as e:
        if "already exists" in str(e):
            raise HTTPException(
                status.HTTP_409_CONFLICT, str(e)
            )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    except Exception as e:
        logger.error(f"Import error: {str(e)}", exc_info=True)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Import failed",
        )


@agents_router.get("/", 
                  summary="List agents",
                  tags=["Agents"],
                  response_model=List[AgentListItemSchema])
async def list_agents(
    app_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    List all agents for a specific app.
    """
    # App access validation would be implemented here
    
    # Get agents using service
    agents_list = agent_service.get_agents_list(db, app_id)
    
    return agents_list


@agents_router.get("/{agent_id}",
                  summary="Get agent details",
                  tags=["Agents"],
                  response_model=AgentDetailSchema)
async def get_agent(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Get detailed information about a specific agent plus form data for editing.
    """
    # Verify the agent exists and belongs to this app before returning its details
    # (agent_id == 0 is the "new agent" sentinel and has no app-scoped row to check).
    if agent_id != 0:
        _get_agent_or_404(db, agent_id, app_id)

    # Get agent details using service
    agent_detail = agent_service.get_agent_detail(db, app_id, agent_id)
    
    if not agent_detail:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=AGENT_NOT_FOUND_ERROR
        )
    
    return agent_detail


@agents_router.post("/{agent_id}/export",
                   summary="Export Agent",
                   tags=["Agents", "Export/Import"],
                   response_model=AgentExportFileSchema)
async def export_agent(
    app_id: int,
    agent_id: int,
    include_ai_service: Annotated[bool, Query(description="Bundle AI service in export")] = True,
    include_silo: Annotated[bool, Query(description="Bundle silo in export")] = True,
    include_output_parser: Annotated[bool, Query(description="Bundle output parser in export")] = True,
    include_mcp_configs: Annotated[bool, Query(description="Bundle MCP configs in export")] = True,
    include_agent_tools: Annotated[bool, Query(description="Bundle agent tools in export")] = True,
    include_a2a_connections: Annotated[
        bool, Query(description="Bundle linked A2A connections (credentials removed) in export")
    ] = True,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)] = None,
    role: Annotated[AppRole, Depends(require_min_role("viewer"))] = None,
    db: Annotated[Session, Depends(get_db)] = None,
):
    """Export Agent configuration (conversation history NOT included).
    
    Customize which dependencies to bundle:
    - include_ai_service: Bundle the AI service configuration
    - include_silo: Bundle the silo configuration
    - include_output_parser: Bundle the output parser configuration
    - include_mcp_configs: Bundle all MCP configurations
    - include_agent_tools: Bundle all agent tool (other agents) configurations
    - include_a2a_connections: Bundle the linked A2A connections (credentials removed)
    """
    _get_agent_or_404(db, agent_id, app_id)
    try:
        export_service = AgentExportService(db)
        export_data = export_service.export_agent(
            agent_id=agent_id,
            app_id=app_id,
            user_id=int(auth_context.identity.id),
            include_ai_service=include_ai_service,
            include_silo=include_silo,
            include_output_parser=include_output_parser,
            include_mcp_configs=include_mcp_configs,
            include_agent_tools=include_agent_tools,
            include_a2a_connections=include_a2a_connections,
            # Connections with credentials are bundled for administrators only; refs are always kept.
            include_authenticated_a2a=has_min_role(role, AppRole.ADMINISTRATOR),
        )
        return export_data
    except ValueError as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    except Exception as e:
        logger.error(f"Export error: {str(e)}", exc_info=True)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Export failed")


@agents_router.post("/{agent_id}",
                   summary="Create or update agent",
                   tags=["Agents"],
                   response_model=AgentDetailSchema)
async def create_or_update_agent(
    app_id: int,
    agent_id: int,
    agent_data: CreateUpdateAgentSchema,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Create a new agent or update an existing one.
    """
    # Verify the target agent (if updating an existing one) belongs to this app before
    # mutating it — otherwise a caller could overwrite/move another app's agent.
    stored_agent = _get_agent_or_404(db, agent_id, app_id) if agent_id != 0 else None

    # Prepare agent data
    agent_dict = {
        'agent_id': agent_id,
        'app_id': app_id,
        'changed_by_user_id': int(auth_context.identity.id),
        'name': agent_data.name,
        'description': agent_data.description,
        'system_prompt': agent_data.system_prompt,
        'prompt_template': agent_data.prompt_template,
        'type': agent_data.type,
        'is_tool': agent_data.is_tool,
        'has_memory': agent_data.has_memory,
        'enable_code_interpreter': agent_data.enable_code_interpreter,
        'skill_router_enabled': agent_data.skill_router_enabled,
        'server_tools': agent_data.server_tools or [],
        'memory_max_messages': agent_data.memory_max_messages,
        'memory_max_tokens': agent_data.memory_max_tokens,
        'memory_summarize_threshold': agent_data.memory_summarize_threshold,
        'service_id': agent_data.service_id,
        'sandbox_service_id': agent_data.sandbox_service_id,
        'output_parser_id': agent_data.output_parser_id,
        'temperature': agent_data.temperature,
        # tool_ids is included here (in addition to being used below for
        # update_agent_tools) so that AgentService.create_or_update_agent can
        # validate exposed_chat_filters against the in-progress subagent
        # selection, before update_agent_tools() reconciles the actual M:N rows.
        'tool_ids': agent_data.tool_ids or [],
        # OCR-specific fields
        'vision_service_id': agent_data.vision_service_id,
        'vision_system_prompt': agent_data.vision_system_prompt,
        'text_system_prompt': agent_data.text_system_prompt,
        # RAG retrieval config (step_008)
        'rag_k': agent_data.rag_k,
        'rag_search_type': agent_data.rag_search_type,
        'rag_score_threshold': agent_data.rag_score_threshold,
        'rag_max_retrieval_calls': agent_data.rag_max_retrieval_calls,
        # Orchestrator-level chat-time dropdown filter whitelist
        'exposed_chat_filters': agent_data.exposed_chat_filters,
        # Media processing configuration (playground media upload)
        'transcription_service_id': agent_data.transcription_service_id,
        'video_ai_service_id': agent_data.video_ai_service_id,
        'media_embedding_service_id': agent_data.media_embedding_service_id,
        'media_forced_language': agent_data.media_forced_language,
        'media_chunk_min_duration': agent_data.media_chunk_min_duration,
        'media_chunk_max_duration': agent_data.media_chunk_max_duration,
        'media_chunk_overlap': agent_data.media_chunk_overlap,
    }

    # Omitted = unchanged: an outdated client must not detach silos or drop a fixed filter.
    agent_dict.update(
        agent_data.model_dump(include={'silo_ids', 'silo_settings', 'rag_fixed_filters'}, exclude_unset=True)
    )
    # A tab opened before silo_ids existed sees no silo and sends an empty filter list, which would remove a filter
    # that may restrict access.
    if (
        stored_agent is not None
        and 'rag_fixed_filters' in agent_dict and 'silo_ids' not in agent_dict
        and (agent_dict['rag_fixed_filters'] or []) != (stored_agent.rag_fixed_filters or [])
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Fixed filters can only be changed together with silo_ids. Reload the page and try again.",
        )

    # A2A (Agent2Agent protocol) configuration (step_009, FR-3). Only include a key
    # the caller actually sent: today's frontend doesn't send any A2A field yet, and
    # since every field has a default, including them unconditionally would silently
    # disable A2A / reset visibility to 'public' on every unrelated agent edit.
    # ``model_fields_set`` distinguishes "omitted" from "explicitly sent" even when
    # the sent value equals the field's default.
    for a2a_field in (
        'a2a_enabled', 'a2a_card_visibility', 'a2a_name_override',
        'a2a_description_override', 'a2a_skill_tags', 'a2a_examples',
    ):
        if a2a_field in agent_data.model_fields_set:
            agent_dict[a2a_field] = getattr(agent_data, a2a_field)

    # Avoid logging full prompt bodies / filter values at INFO; log identity + shape only.
    logger.info(
        "Creating/updating agent id=%s app=%s type=%s name=%r",
        agent_id, app_id, agent_data.type, agent_data.name,
    )

    try:
        # Validate before writing anything so a bad selection leaves the agent untouched.
        middleware_ids = None
        if agent_data.middleware_ids is not None:
            middleware_ids = AgentService.validate_middleware_selection(
                db, app_id, agent_data.middleware_ids, bool(agent_data.has_memory)
            )
        elif agent_id:
            # Chain not sent: it stays as is, but must still fit the agent's new settings
            # (e.g. memory cannot be turned off under a human-approval middleware).
            AgentService.validate_current_middlewares(db, app_id, agent_id, bool(agent_data.has_memory))
        # Create or update the agent; A2A connection ids are validated first (400, nothing saved) and
        # linked after the save (None = unchanged).
        created_agent_id = agent_service.save_agent(
            db, app_id, agent_dict, agent_data.type, a2a_connection_ids=agent_data.a2a_connection_ids
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # Update tools, MCPs, and skills (always call to handle empty arrays for unselecting)
    agent_service.update_agent_tools(db, created_agent_id, agent_data.tool_ids, {})
    agent_service.update_agent_mcps(db, created_agent_id, agent_data.mcp_config_ids, {})
    agent_service.update_agent_skills(db, created_agent_id, agent_data.skill_ids, {})
    if middleware_ids is not None:
        agent_service.update_agent_middlewares(db, created_agent_id, middleware_ids)

    # Return updated agent (reuse the GET logic)
    return await get_agent(app_id, created_agent_id, auth_context, role, db, agent_service)


@agents_router.delete("/{agent_id}",
                     summary="Delete agent",
                     tags=["Agents"])
def delete_agent(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Delete an agent.
    """
    # Check if agent exists and belongs to this app
    _get_agent_or_404(db, agent_id, app_id)

    # Delete agent
    success = agent_service.delete_agent(db, agent_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete agent"
        )

    return {"message": "Agent deleted successfully"}


@agents_router.get("/{agent_id}/mcp-usage",
                   summary="Get MCP servers using this agent",
                   tags=["Agents"])
async def get_agent_mcp_usage(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Get list of MCP servers that use this agent.
    Used to warn users before unmarking an agent as tool or deleting it.
    """
    # Check if agent exists and belongs to this app
    agent = _get_agent_or_404(db, agent_id, app_id)

    # Get MCP servers using this agent
    servers = MCPServerService.get_mcp_servers_using_agent(db, agent_id)

    return {
        "agent_id": agent_id,
        "is_tool": agent.is_tool,
        "mcp_servers": servers,
        "used_in_mcp_servers": len(servers) > 0
    }


@agents_router.get("/{agent_id}/available-chat-filter-fields",
                   summary="Get available chat-time dropdown filter fields",
                   tags=["Agents"])
async def get_available_chat_filter_fields(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
    tool_ids: Annotated[List[int], Query()] = [],
    silo_ids: Annotated[List[int], Query()] = [],
):
    """
    Get the union of metadata filter fields available to expose as end-user
    chat-time dropdown filters, aggregated from the given candidate subagents'
    silos plus the given silos (typically the orchestrator's own).

    agent_id is accepted for REST consistency / future permission scoping, but
    the fields are computed purely from the tool_ids/silo_ids query params — the
    agent itself need not exist yet (e.g. this endpoint is also called while
    still creating a new agent, using the "new agent" sentinel agent_id=0).
    """
    fields = agent_service.get_available_chat_filter_fields(db, tool_ids, silo_ids, app_id=app_id)
    return {"fields": fields}


@agents_router.get("/{agent_id}/chat-filters",
                   summary="Get chat-time dropdown filter values for an agent",
                   tags=["Agents"])
async def get_chat_filter_values(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Get the distinct values for each metadata field the designer exposed via
    ``exposed_chat_filters``, for use by the Playground's chat-time dropdown
    filters. Any user able to chat with the agent can call this (viewer role).
    """
    agent = _get_agent_or_404(db, agent_id, app_id)
    filters = agent_service.get_chat_filter_values(db, agent)
    return {"filters": filters}


@agents_router.get("/{agent_id}/chat-filters/{field_name}/values",
                   summary="Search the values of one chat-time filter field",
                   tags=["Agents"])
async def search_chat_filter_field_values(
    app_id: int,
    agent_id: int,
    field_name: str,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
    q: Annotated[str, Query(max_length=100)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    """
    Live, case-insensitive substring search over the values of one exposed
    chat filter field, aggregated across the agent's own and its subagents'
    silos. Backs the Playground filter select when a field has more values
    than the preloaded list. 404 if the field is not exposed by this agent.
    """
    agent = _get_agent_or_404(db, agent_id, app_id)
    values = agent_service.get_chat_filter_field_values(
        db, agent, field_name, query=q.strip() or None, limit=limit
    )
    if values is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Filter '{field_name}' not found for this agent",
        )
    return {"values": values[:limit]}


@agents_router.post("/{agent_id}/update-prompt",
                   summary="Update agent prompt",
                   tags=["Agents"])
async def update_agent_prompt(
    app_id: int,
    agent_id: int,
    prompt_data: UpdatePromptSchema,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Update agent system prompt or prompt template.
    """
    # Validate prompt type
    if prompt_data.type not in ['system', 'template']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid prompt type. Must be 'system' or 'template'"
        )

    # Check if agent exists and belongs to this app
    _get_agent_or_404(db, agent_id, app_id)

    # Update prompt using service
    success = agent_service.update_agent_prompt(db, agent_id, prompt_data.type, prompt_data.prompt)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=AGENT_NOT_FOUND_ERROR
        )
    
    return {"message": f"{prompt_data.type.capitalize()} prompt updated successfully"}


# ==================== PLAYGROUND & ANALYTICS ====================

@agents_router.get("/{agent_id}/playground",
                  summary="Get agent playground",
                  tags=["Agents", "Playground"])
async def agent_playground(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Get agent playground interface data.
    """
    # Verify agent belongs to this app
    _get_agent_or_404(db, agent_id, app_id)

    playground_data = agent_service.get_agent_playground_data(db, agent_id)
    
    if not playground_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=AGENT_NOT_FOUND_ERROR
        )
    
    return playground_data


@agents_router.get("/{agent_id}/analytics",
                  summary="Get agent analytics",
                  tags=["Agents", "Analytics"])
async def agent_analytics(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Get agent analytics data (premium feature).
    """
    # Verify agent belongs to this app
    _get_agent_or_404(db, agent_id, app_id)

    analytics_data = agent_service.get_agent_analytics(db, agent_id)
    
    if not analytics_data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=AGENT_NOT_FOUND_ERROR
        )
    
    return analytics_data


# ==================== CHAT ENDPOINTS ====================


def _parse_optional_json(value: Optional[str], param_name: str) -> Any:
    """Parse a JSON-encoded optional string, logging a warning on decode failure."""
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        logger.warning(f"Invalid {param_name} JSON, ignoring")
        return None


def _extract_jwt_token(request: Request) -> Optional[str]:
    """Extract the JWT bearer token from the Authorization header."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header.split(" ")[1]
    return None




async def _save_uploaded_file(upload_file: UploadFile) -> str:
    """Save uploaded file to temporary location and return file path"""
    import asyncio
    import tempfile

    from utils.config import get_app_config
    app_config = get_app_config()
    tmp_base_folder = app_config['TMP_BASE_FOLDER']
    uploads_dir = os.path.join(tmp_base_folder, "uploads")
    os.makedirs(uploads_dir, exist_ok=True)

    suffix = os.path.splitext(upload_file.filename)[1] if upload_file.filename else ''
    content = await upload_file.read()

    def _write_temp(data: bytes) -> str:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir=uploads_dir) as tf:
            tf.write(data)
            return tf.name

    return await asyncio.get_event_loop().run_in_executor(None, _write_temp, content)


@agents_router.post(
    "/{agent_id}/chat",
    summary="Chat with agent",
    tags=["Agents"],
    response_model=ChatResponseSchema,
    responses={
        404: {"description": "Agent not found"},
        409: {"description": "A service used by this resource was retired"},
        429: {"description": "Marketplace call quota exceeded"},
        500: {"description": "Internal server error"},
    },
)
async def chat_with_agent(
    app_id: int,
    agent_id: int,
    request: Request,
    message: Annotated[str, Form()],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(enforce_file_size_limit)],
    files: Annotated[Optional[List[UploadFile]], File()] = None,
    file_references: Annotated[Optional[str], Form()] = None,
    search_params: Annotated[Optional[str], Form()] = None,
    conversation_id: Annotated[Optional[int], Form()] = None,
):
    """
    Internal API: Chat with agent for playground (OAuth authentication)
    
    Args:
        agent_id: ID of the agent
        message: User message
        files: Optional uploaded files
        file_references: Optional JSON array of file_ids to include. If not provided, all files are included.
        search_params: Optional search parameters
        conversation_id: Optional conversation ID to continue existing conversation
    """
    fms = FileManagementService()
    all_file_references: list = []
    try:
        # Fetch agent and verify it belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)

        # Check marketplace quota enforcement (only for public marketplace agents)
        _check_marketplace_quota(agent, auth_context, db)

        parsed_search_params = _parse_optional_json(search_params, "search_params")
        parsed_file_references = _parse_optional_json(file_references, "file_references")
        if not isinstance(parsed_file_references, list):
            parsed_file_references = None

        jwt_token = _extract_jwt_token(request)
        if jwt_token:
            logger.debug(f"Extracted JWT token for MCP auth (length: {len(jwt_token)})")

        user_context = {
            "user_id": int(auth_context.identity.id),
            "email": auth_context.identity.email,
            "oauth": True,
            "app_id": app_id,
            "token": jwt_token,
        }

        ChatAttachmentService.require_owned_conversation(
            db, conversation_id, user_context, agent_id, bool(agent.has_memory)
        )
        all_file_references = await fms.resolve_chat_files(
            files=files,
            file_reference_ids=parsed_file_references,
            agent_id=agent_id,
            user_context=user_context,
            conversation_id=conversation_id,
            has_memory=bool(agent.has_memory),
        )

        execution_service = AgentExecutionService()
        result = await execution_service.execute_agent_chat_with_file_refs(
            agent_id=agent_id,
            message=message,
            file_references=all_file_references,
            search_params=parsed_search_params,
            user_context=user_context,
            conversation_id=conversation_id,
            db=db,
        )

        # Increment marketplace usage counter (if marketplace agent and not exempt)
        _try_increment_marketplace_usage(agent, auth_context, db)

        logger.info(f"Chat request processed for agent {agent_id} by user {auth_context.identity.id}")
        return ChatResponseSchema(**result)

    except (HTTPException, ServiceRetiredError):
        raise
    except Exception as e:
        logger.error(f"Error in chat endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail=INTERNAL_SERVER_ERROR)
    finally:
        await fms.cleanup_ephemeral_refs(all_file_references)


@agents_router.post(
    "/{agent_id}/chat/stream",
    summary="Chat with agent (streaming)",
    tags=["Agents"],
    responses={
        409: {"description": "A service used by this resource was retired"},
        500: {"description": "Internal server error"},
    },
)
async def chat_with_agent_stream(
    app_id: int,
    agent_id: int,
    request: Request,
    message: Annotated[str, Form()],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(enforce_file_size_limit)],
    files: Annotated[Optional[List[UploadFile]], File()] = None,
    file_references: Annotated[Optional[str], Form()] = None,
    search_params: Annotated[Optional[str], Form()] = None,
    conversation_id: Annotated[Optional[int], Form()] = None,
):
    """
    Internal API: Chat with agent using Server-Sent Events streaming (OAuth authentication)

    Returns a stream of SSE events with types: metadata, token, tool_start, tool_end,
    thinking, done, error.  The playground uses this endpoint for real-time responses.
    """
    try:
        # Verify agent exists and belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)

        parsed_search_params = _parse_optional_json(search_params, "search_params")
        parsed_file_references = _parse_optional_json(file_references, "file_references")
        if not isinstance(parsed_file_references, list):
            parsed_file_references = None

        jwt_token = _extract_jwt_token(request)

        user_context = {
            "user_id": int(auth_context.identity.id),
            "email": auth_context.identity.email,
            "oauth": True,
            "app_id": app_id,
            "token": jwt_token,
        }

        fms = FileManagementService()
        ChatAttachmentService.require_owned_conversation(
            db, conversation_id, user_context, agent_id, bool(agent.has_memory)
        )
        all_file_references = await fms.resolve_chat_files(
            files=files,
            file_reference_ids=parsed_file_references,
            agent_id=agent_id,
            user_context=user_context,
            conversation_id=conversation_id,
            has_memory=bool(agent.has_memory),
        )

        streaming_service = AgentStreamingService(db)
        base_generator = streaming_service.stream_agent_chat(
            agent_id=agent_id,
            message=message,
            file_references=all_file_references,
            search_params=parsed_search_params,
            user_context=user_context,
            conversation_id=conversation_id,
            db=db,
        )

        # Wrap so ephemeral uploads are cleaned when the consumer is done
        # streaming, not when the endpoint returns its StreamingResponse.
        async def generator() -> AsyncGenerator[str, None]:
            try:
                async for chunk in guard_agent_stream(base_generator):
                    yield chunk
            finally:
                # Release the request DB session: get_db teardown runs too late
                # for a StreamingResponse, leaving the connection checked out.
                db.close()
                await fms.cleanup_ephemeral_refs(all_file_references)

        logger.info(f"Streaming chat request for agent {agent_id} by user {auth_context.identity.id}")
        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    except (HTTPException, ServiceRetiredError):
        raise
    except Exception as e:
        logger.error(f"Error in streaming chat endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail=INTERNAL_SERVER_ERROR)


@agents_router.post(
    "/{agent_id}/reset",
    summary="Reset conversation",
    tags=["Agents"],
    response_model=ResetResponseSchema,
    responses={500: {"description": "Internal server error"}},
)
async def reset_conversation(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    conversation_id: Optional[int] = None,
):
    """
    Internal API: Reset conversation for playground (OAuth authentication)
    """
    try:
        # Verify agent belongs to this app
        _get_agent_or_404(db, agent_id, app_id)

        # Create user context for OAuth user
        user_context = {
            "user_id": int(auth_context.identity.id),
            "oauth": True,
            "app_id": app_id,
            "conversation_id": conversation_id,
        }

        # Use unified service layer
        execution_service = AgentExecutionService()
        success = await execution_service.reset_agent_conversation(
            agent_id=agent_id,
            user_context=user_context,
            db=db
        )
        
        if success:
            logger.info(f"Conversation reset for agent {agent_id} by user {auth_context.identity.id}")
            return ResetResponseSchema(success=True, message="Conversation reset successfully")
        else:
            return ResetResponseSchema(success=False, message="Failed to reset conversation")
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in reset endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail=INTERNAL_SERVER_ERROR)


@agents_router.get(
    "/{agent_id}/conversation-history",
    summary="Get conversation history",
    tags=["Agents"],
    response_model=ConversationHistorySchema,
    responses={404: {"description": "Agent not found"}, 500: {"description": "Internal server error"}},
)
async def get_conversation_history(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
    agent_service: Annotated[AgentService, Depends(get_agent_service)],
):
    """
    Internal API: Get conversation history for playground (OAuth authentication)
    """
    try:
        # Get agent and verify it belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)
        
        # Create user context for OAuth user
        user_context = {
            "user_id": int(auth_context.identity.id),
            "oauth": True,
            "app_id": app_id
        }
        
        # Use unified service layer
        execution_service = AgentExecutionService()
        messages = await execution_service.get_conversation_history(
            agent_id=agent_id,
            user_context=user_context,
            db=db
        )
        
        logger.info(f"Retrieved {len(messages)} messages for agent {agent_id} by user {auth_context.identity.id}")
        return ConversationHistorySchema(
            messages=messages,
            agent_id=agent_id,
            has_memory=agent.has_memory
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in conversation history endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail=INTERNAL_SERVER_ERROR)


@agents_router.post(
    "/{agent_id}/upload-file",
    summary="Upload file for chat",
    tags=["Agents"],
    responses={
        409: {"description": "A service used by this resource was retired"},
        500: {"description": "File upload failed"},
    },
)
async def upload_file_for_chat(
    app_id: int,
    agent_id: int,
    file: Annotated[UploadFile, File()],
    conversation_id: Annotated[Optional[int], Form()] = None,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)] = None,
    role: Annotated[AppRole, Depends(require_min_role("viewer"))] = None,
    db: Annotated[Session, Depends(get_db)] = None,
    _: Annotated[None, Depends(enforce_file_size_limit)] = None,
):
    """
    Internal API: Upload file for chat (OAuth authentication)

    Args:
        conversation_id: Optional conversation ID to associate the file with.
                        If provided, file will be specific to that conversation
                        and vectorizable files (PDF, text) are indexed into the
                        temp playground silo immediately at upload time.
    """
    try:
        # Verify agent belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)

        # Create user context for OAuth user
        user_context = {
            "user_id": int(auth_context.identity.id),
            "oauth": True,
            "app_id": app_id
        }

        ChatAttachmentService.require_owned_conversation(
            db, conversation_id, user_context, agent_id, bool(getattr(agent, "has_memory", False))
        )

        def _conversation_session_id() -> Optional[str]:
            from services.conversation_service import ConversationService
            conversation = ConversationService.get_conversation(db, conversation_id, user_context, agent_id)
            return conversation.session_id if conversation else None

        payload = await ChatAttachmentService.upload(
            db,
            file,
            agent_id=agent_id,
            app_id=app_id,
            user_context=user_context,
            conversation_id=conversation_id,
            has_memory=bool(getattr(agent, "has_memory", False)),
            resolve_session_id=_conversation_session_id,
        )
        logger.info(
            f"File uploaded for agent {agent_id} by user {auth_context.identity.id} "
            f"(vectorized={payload['vectorized']})"
        )
        return payload

    except (HTTPException, ServiceRetiredError):
        raise
    except Exception as e:
        logger.error(f"Error in file upload endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail="File upload failed")


@agents_router.get(
    "/{agent_id}/files",
    summary="List attached files",
    tags=["Agents"],
    responses={500: {"description": "Failed to list files"}},
)
async def list_attached_files(
    app_id: int,
    agent_id: int,
    conversation_id: Optional[int] = None,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)] = None,
    role: Annotated[AppRole, Depends(require_min_role("viewer"))] = None,
    db: Annotated[Session, Depends(get_db)] = None,
):
    """
    Internal API: List attached files for chat (OAuth authentication)

    Args:
        conversation_id: Optional conversation ID to filter files.
                        If provided, only files for that conversation are returned.
    """
    try:
        # Verify agent belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)

        # Create user context for OAuth user
        user_context = {
            "user_id": int(auth_context.identity.id),
            "oauth": True,
            "app_id": app_id
        }

        ChatAttachmentService.require_owned_conversation(
            db, conversation_id, user_context, agent_id, bool(agent.has_memory)
        )
        return await ChatAttachmentService.list_files(agent_id, user_context, conversation_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in list files endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to list files")


@agents_router.delete(
    "/{agent_id}/files/{file_id}",
    summary="Remove attached file",
    tags=["Agents"],
    responses={500: {"description": "Failed to remove file"}},
)
async def remove_attached_file(
    app_id: int,
    agent_id: int,
    file_id: str,
    conversation_id: Optional[int] = None,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)] = None,
    role: Annotated[AppRole, Depends(require_min_role("viewer"))] = None,
    db: Annotated[Session, Depends(get_db)] = None,
):
    """
    Internal API: Remove attached file (OAuth authentication)

    Args:
        conversation_id: Optional conversation ID for conversation-specific files.
    """
    try:
        # Verify agent belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)

        # Create user context for OAuth user
        user_context = {
            "user_id": int(auth_context.identity.id),
            "oauth": True,
            "app_id": app_id
        }

        ChatAttachmentService.require_owned_conversation(
            db, conversation_id, user_context, agent_id, bool(agent.has_memory)
        )
        success = await ChatAttachmentService.remove(file_id, agent_id, user_context, conversation_id)

        if success:
            logger.info(f"File {file_id} removed for agent {agent_id} by user {auth_context.identity.id}")
            return {"success": True, "message": "File removed successfully"}
        else:
            return {"success": False, "message": "File not found or already removed"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in remove file endpoint: {str(e)}")
        raise HTTPException(status_code=500, detail="Failed to remove file") 


@agents_router.get(
    "/{agent_id}/files/{file_id}/download",
    summary="Download a file (uploaded or agent-generated)",
    tags=["Agents"],
    responses={404: {"description": "File not found"}, 500: {"description": "File download failed"}},
)
async def download_file(
    app_id: int,
    agent_id: int,
    file_id: str,
    request: Request,
    conversation_id: Optional[int] = None,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)] = None,
    role: Annotated[AppRole, Depends(require_min_role("viewer"))] = None,
    db: Annotated[Session, Depends(get_db)] = None,
):
    """
    Internal API: Download an uploaded or agent-generated file.

    Looks up the file by file_id scoped to the calling user's session,
    returns a signed URL for the /static/ endpoint (no auth required).
    """
    try:
        # Verify agent belongs to this app
        agent = _get_agent_or_404(db, agent_id, app_id)

        user_context = {
            "user_id": int(auth_context.identity.id),
            "oauth": True,
            "app_id": app_id
        }

        ChatAttachmentService.require_owned_conversation(
            db, conversation_id, user_context, agent_id, bool(agent.has_memory)
        )

        # Try with conversation_id first, then fall back to the global session so that
        # files registered before the conversation was known (first-message auto-create)
        # are still resolved correctly.
        conv_ids_to_try = [str(conversation_id), None] if conversation_id else [None]
        file_data = await ChatAttachmentService.find(file_id, agent_id, user_context, conv_ids_to_try)
        download = ChatAttachmentService.build_download(
            file_data, auth_context.identity.email, str(request.base_url)
        )
        if download is None:
            raise HTTPException(status_code=404, detail="File not found")
        return download

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in download file endpoint: {e}")
        raise HTTPException(status_code=500, detail="File download failed")


# ==================== MARKETPLACE MANAGEMENT ====================


@agents_router.put("/{agent_id}/marketplace-visibility",
                   summary="Update marketplace visibility",
                   tags=["Agents", "Marketplace"])
async def update_marketplace_visibility(
    app_id: int,
    agent_id: int,
    data: MarketplaceVisibilityUpdateSchema,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Update an agent's marketplace visibility (unpublished/private/public)."""
    _get_agent_or_404(db, agent_id, app_id)
    try:
        agent = MarketplaceService.update_marketplace_visibility(
            db=db,
            agent_id=agent_id,
            app_id=app_id,
            visibility_str=data.marketplace_visibility,
        )
        return {"marketplace_visibility": agent.marketplace_visibility.value}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@agents_router.get("/{agent_id}/marketplace-profile",
                   summary="Get marketplace profile",
                   tags=["Agents", "Marketplace"],
                   response_model=MarketplaceProfileSchema)
async def get_marketplace_profile(
    app_id: int,
    agent_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Get the marketplace profile for an agent (EDITOR+ management view)."""
    _get_agent_or_404(db, agent_id, app_id)
    profile = MarketplaceService.get_marketplace_profile(db, agent_id, app_id)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Marketplace profile not found",
        )
    return profile


@agents_router.put("/{agent_id}/marketplace-profile",
                   summary="Create or update marketplace profile",
                   tags=["Agents", "Marketplace"],
                   response_model=MarketplaceProfileSchema)
async def update_marketplace_profile(
    app_id: int,
    agent_id: int,
    profile_data: MarketplaceProfileCreateUpdateSchema,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    db: Annotated[Session, Depends(get_db)],
):
    """Create or update the marketplace profile for an agent."""
    _get_agent_or_404(db, agent_id, app_id)
    try:
        profile = MarketplaceService.create_or_update_marketplace_profile(
            db=db,
            agent_id=agent_id,
            app_id=app_id,
            profile_data=profile_data,
        )
        return MarketplaceProfileSchema.model_validate(profile)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


# ==================== PLAYGROUND MEDIA ====================

@agents_router.post(
    "/{agent_id}/playground-media",
    summary="Upload media to playground temp repository",
    tags=["Agents"],
    responses={500: {"description": "Media upload failed"}},
)
async def upload_playground_media(
    app_id: int,
    agent_id: int,
    background_tasks: BackgroundTasks,
    files: Annotated[List[UploadFile], File(...)],
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    session_id: Annotated[str, Form(...)],
    transcription_service_id: Annotated[Optional[int], Form()] = None,
    video_ai_service_id: Annotated[Optional[int], Form()] = None,
    embedding_service_id: Annotated[Optional[int], Form()] = None,
    forced_language: Annotated[Optional[str], Form()] = None,
    chunk_min_duration: Annotated[Optional[int], Form()] = None,
    chunk_max_duration: Annotated[Optional[int], Form()] = None,
    chunk_overlap: Annotated[Optional[int], Form()] = None,
    _: Annotated[None, Depends(enforce_file_size_limit)] = None,
):
  
    _get_agent_or_404(db, agent_id, app_id)
    try:
        result = await PlaygroundMediaService.upload_media_files(
            app_id=app_id,
            agent_id=agent_id,
            session_id=session_id,
            files=files,
            db=db,
            background_tasks=background_tasks,
            transcription_service_id=transcription_service_id,
            video_ai_service_id=video_ai_service_id,
            embedding_service_id=embedding_service_id,
            forced_language=forced_language,
            chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration,
            chunk_overlap=chunk_overlap,
        )

        from schemas.media_schemas import MediaResponse as MR
        return {
            "message": f"Uploaded {len(result['created_media'])} media file(s)",
            "repository_id": result["repository_id"],
            "silo_id": result["silo_id"],
            "created_media": [
                MR.model_validate(m, from_attributes=True) for m in result["created_media"]
            ],
            "failed_files": result["failed_files"],
        }
    except (HTTPException, ServiceRetiredError):
        raise
    except (ValueError, ValidationError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error uploading playground media: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Media upload failed")


@agents_router.post(
    "/{agent_id}/playground-media/youtube",
    summary="Add YouTube video to playground temp repository",
    tags=["Agents"],
    responses={400: {"description": "Invalid URL"}, 500: {"description": "Upload failed"}},
)
async def add_playground_youtube(
    app_id: int,
    agent_id: int,
    background_tasks: BackgroundTasks,
    url: Annotated[str, Form(...)],
    session_id: Annotated[str, Form(...)],
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    transcription_service_id: Annotated[Optional[int], Form()] = None,
    video_ai_service_id: Annotated[Optional[int], Form()] = None,
    embedding_service_id: Annotated[Optional[int], Form()] = None,
    forced_language: Annotated[Optional[str], Form()] = None,
    chunk_min_duration: Annotated[Optional[int], Form()] = None,
    chunk_max_duration: Annotated[Optional[int], Form()] = None,
    chunk_overlap: Annotated[Optional[int], Form()] = None,
):
    """Add a YouTube URL to the playground temp repository."""
    _get_agent_or_404(db, agent_id, app_id)
    try:
        result = await PlaygroundMediaService.upload_youtube(
            app_id=app_id,
            agent_id=agent_id,
            session_id=session_id,
            url=url,
            db=db,
            background_tasks=background_tasks,
            transcription_service_id=transcription_service_id,
            video_ai_service_id=video_ai_service_id,
            embedding_service_id=embedding_service_id,
            forced_language=forced_language,
            chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration,
            chunk_overlap=chunk_overlap,
        )

        from schemas.media_schemas import MediaResponse as MR
        return {
            "repository_id": result["repository_id"],
            "silo_id": result["silo_id"],
            "media": MR.model_validate(result["media"], from_attributes=True),
        }
    except (HTTPException, ServiceRetiredError):
        raise
    except (ValueError, ValidationError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error adding playground YouTube: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to add YouTube video")


@agents_router.get(
    "/{agent_id}/playground-media",
    summary="List playground media",
    tags=["Agents"],
)
async def list_playground_media(
    app_id: int,
    agent_id: int,
    session_id: str,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """List media items in the playground temp repository."""
    _get_agent_or_404(db, agent_id, app_id)
    return PlaygroundMediaService.list_media(app_id, agent_id, session_id, db)


@agents_router.delete(
    "/{agent_id}/playground-media",
    summary="Delete playground temp repository and media",
    tags=["Agents"],
)
def delete_playground_media(
    app_id: int,
    agent_id: int,
    session_id: str,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """Delete the temp playground repository, its silo, and all vector data."""
    _get_agent_or_404(db, agent_id, app_id)
    deleted = PlaygroundMediaService.cleanup(app_id, agent_id, session_id, db)
    return {"success": deleted, "message": "Playground media cleaned up" if deleted else "No playground media found"}


@agents_router.get(
    "/{agent_id}/playground-media/{media_id}/stream",
    summary="Stream a playground media file (video/audio)",
    tags=["Agents"],
)
async def stream_playground_media(
    app_id: int,
    agent_id: int,
    media_id: int,
    session_id: str,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
   
    import os
    from fastapi.responses import StreamingResponse
    from repositories.media_repository import MediaRepository

    _get_agent_or_404(db, agent_id, app_id)

    # Verify media belongs to the temp repo for this agent+session
    repo = PlaygroundMediaService.get_temp_repository(app_id, agent_id, session_id, db)
    if not repo:
        raise HTTPException(status_code=404, detail="Playground repository not found")

    media = MediaRepository.get_by_id(media_id, db)
    if not media or media.repository_id != repo.repository_id:
        raise HTTPException(status_code=404, detail="Media not found in playground repository")

    if not media.file_path or not os.path.exists(media.file_path):
        raise HTTPException(status_code=404, detail="Media file not found on disk")

    # Determine media type
    ext = os.path.splitext(media.file_path)[1].lower()
    media_types = {
        '.mp4': 'video/mp4', '.webm': 'video/webm', '.ogg': 'video/ogg',
        '.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.m4a': 'audio/mp4',
    }
    content_type = media_types.get(ext, 'application/octet-stream')
    file_size = os.path.getsize(media.file_path)

    # Support HTTP Range requests (required for video seeking/playback)
    range_header = request.headers.get("range")
    if range_header and range_header.strip().startswith("bytes="):
        # Parse "bytes=start-end"; reject malformed/unsatisfiable ranges with 416.
        range_spec = range_header.split("=", 1)[1].strip()
        first, _, last = range_spec.partition("-")
        try:
            start = int(first) if first else 0
            end = int(last) if last else file_size - 1
        except ValueError:
            raise HTTPException(
                status_code=416,
                detail="Invalid Range header",
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        end = min(end, file_size - 1)
        if start < 0 or start > end or start >= file_size:
            raise HTTPException(
                status_code=416,
                detail="Requested range not satisfiable",
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        length = end - start + 1

        def ranged_file():
            with open(media.file_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(8192, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            ranged_file(),
            status_code=206,
            media_type=content_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(length),
            },
        )

    # Full file response (no Range header)
    def full_file():
        with open(media.file_path, "rb") as f:
            while chunk := f.read(8192):
                yield chunk

    return StreamingResponse(
        full_file(),
        media_type=content_type,
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
        },
    )
