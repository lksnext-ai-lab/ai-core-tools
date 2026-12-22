from fastapi import (
    APIRouter, Depends, HTTPException, status,
    UploadFile, File, Query, Response
)
from fastapi.responses import JSONResponse
from typing import List, Optional, Annotated
from lks_idprovider import AuthContext
from sqlalchemy.orm import Session

# Import schemas and auth
from schemas.mcp_config_schemas import (
    MCPConfigListItemSchema, MCPConfigDetailSchema,
    CreateUpdateMCPConfigSchema, MCPConfigCatalogSchema,
    CreateUpdateMCPToolProfileSchema, MCPToolProfileDetailSchema,
)
from schemas.import_schemas import ConflictMode, ImportResponseSchema
from schemas.export_schemas import MCPConfigExportFileSchema
from .auth_utils import get_current_user_oauth
from routers.controls.role_authorization import require_min_role, AppRole

# Import database and service
from db.database import get_db
from services.mcp_config_service import (
    MCPCatalogConfigChangedError, MCPConfigService, MCPDestinationReviewRequiredError,
    MCPProfileConflictError, MCPProfileNotFoundError,
)
from services.mcp_config_export_service import MCPConfigExportService
from services.mcp_config_import_service import MCPConfigImportService

# Import logger
from utils.logger import get_logger


import json

MCP_CONFIG_NOT_FOUND_ERROR = "MCP config not found"

logger = get_logger(__name__)

mcp_configs_router = APIRouter()

ProfileEditor = Annotated[AppRole, Depends(require_min_role("editor"))]
ProfileAdministrator = Annotated[AppRole, Depends(require_min_role("administrator"))]
ProfileDB = Annotated[Session, Depends(get_db)]
PROFILE_NOT_FOUND = "MCP connection or tool profile not found"


@mcp_configs_router.get("/{config_id}/tool-profiles", response_model=list[MCPToolProfileDetailSchema])
async def list_mcp_tool_profiles(app_id: int, config_id: int, db: ProfileDB, role: ProfileEditor):
    try:
        return MCPConfigService.list_tool_profiles(db, app_id, config_id)
    except MCPProfileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, PROFILE_NOT_FOUND) from None


@mcp_configs_router.get("/{config_id}/tool-profiles/{profile_id}", response_model=MCPToolProfileDetailSchema)
async def get_mcp_tool_profile(app_id: int, config_id: int, profile_id: int, db: ProfileDB, role: ProfileEditor):
    try:
        return MCPConfigService.list_tool_profiles(db, app_id, config_id, profile_id)[0]
    except MCPProfileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, PROFILE_NOT_FOUND) from None


async def _save_profile(
    db: Session, app_id: int, config_id: int, data: CreateUpdateMCPToolProfileSchema, profile_id: int | None = None,
) -> MCPToolProfileDetailSchema:
    try:
        return await MCPConfigService.save_tool_profile(db, app_id, config_id, data, profile_id)
    except MCPProfileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, PROFILE_NOT_FOUND) from None
    except MCPProfileConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Profile tools must match the current MCP catalog") from None


@mcp_configs_router.post("/{config_id}/tool-profiles", response_model=MCPToolProfileDetailSchema,
                         status_code=status.HTTP_201_CREATED)
async def create_mcp_tool_profile(
    app_id: int, config_id: int, data: CreateUpdateMCPToolProfileSchema, db: ProfileDB, role: ProfileAdministrator,
):
    return await _save_profile(db, app_id, config_id, data)


@mcp_configs_router.put("/{config_id}/tool-profiles/{profile_id}", response_model=MCPToolProfileDetailSchema)
async def update_mcp_tool_profile(
    app_id: int, config_id: int, profile_id: int, data: CreateUpdateMCPToolProfileSchema,
    db: ProfileDB, role: ProfileAdministrator,
):
    return await _save_profile(db, app_id, config_id, data, profile_id)


@mcp_configs_router.delete("/{config_id}/tool-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mcp_tool_profile(
    app_id: int, config_id: int, profile_id: int, db: ProfileDB, role: ProfileAdministrator,
) -> Response:
    try:
        MCPConfigService.delete_tool_profile(db, app_id, config_id, profile_id)
    except MCPProfileNotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, PROFILE_NOT_FOUND) from None
    except MCPProfileConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)

# ==================== STATIC ROUTES (without {config_id} parameter) ====================


@mcp_configs_router.post(
    "/import",
    summary="Import MCP Configuration",
    tags=["MCP Configs", "Export/Import"],
    response_model=ImportResponseSchema,
    status_code=status.HTTP_201_CREATED
)
async def import_mcp_config(
    app_id: int,
    file: Annotated[UploadFile, File(...)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
    conflict_mode: Annotated[ConflictMode, Query()] = ConflictMode.FAIL,
    new_name: Annotated[Optional[str], Query()] = None,
):
    """Import MCP Configuration from JSON file."""
    try:
        # Parse file
        content = await file.read()
        file_data = json.loads(content)
        export_data = MCPConfigExportFileSchema(**file_data)
        
        # Import
        import_service = MCPConfigImportService(db)
        summary = import_service.import_mcp_config(
            export_data,
            app_id,
            conflict_mode,
            new_name
        )
        
        return ImportResponseSchema(
            success=True,
            message=(
                f"MCP Configuration '{summary.component_name}' "
                f"imported successfully"
            ),
            summary=summary
        )
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON: {str(e)}")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON file")
    except MCPDestinationReviewRequiredError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except ValueError as e:
        logger.warning(f"Import failed: {str(e)}")
        if "already exists" in str(e):
            raise HTTPException(status.HTTP_409_CONFLICT, str(e))
        else:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"Invalid data: {str(e)}"
            )
    except Exception as e:
        logger.error(f"Import error: {str(e)}", exc_info=True)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Import failed"
        )


# ==================== DYNAMIC ROUTES (with {config_id} parameter) ====================


@mcp_configs_router.get("/", 
                        summary="List MCP configs",
                        tags=["MCP Configs"],
                        response_model=List[MCPConfigListItemSchema])
async def list_mcp_configs(
    app_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """
    List all MCP configs for a specific app.
    """
    
    try:
        return MCPConfigService.list_mcp_configs(db, app_id)
        
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error retrieving MCP configs: {str(e)}"
        )


@mcp_configs_router.get("/{config_id}",
                        summary="Get MCP config details",
                        tags=["MCP Configs"],
                        response_model=MCPConfigDetailSchema)
async def get_mcp_config(
    app_id: int,
    config_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """
    Get detailed information about a specific MCP config.
    """
    
    try:
        config_detail = MCPConfigService.get_mcp_config_detail(db, app_id, config_id)
        
        if config_detail is None and config_id != 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=MCP_CONFIG_NOT_FOUND_ERROR
            )
        
        return config_detail
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error retrieving MCP config: {str(e)}"
        )


@mcp_configs_router.post("/test-connection",
                         summary="Test MCP connection with provided config",
                         tags=["MCP Configs"])
async def test_mcp_connection_with_config(
    app_id: int,
    config_data: CreateUpdateMCPConfigSchema,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
):
    """
    Test connection to MCP server with provided config.
    """
    try:
        # Parse the config string to a dict
        try:
            actual_config = json.loads(config_data.config)
        except json.JSONDecodeError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid JSON in config field: {str(e)}"
            )
        
        # Validate config structure
        if not isinstance(actual_config, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Config must be a JSON object (dictionary)"
            )
        
        if not actual_config:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Config cannot be empty"
            )
             
        result = await MCPConfigService.test_connection_with_config(
            actual_config, ssl_verify=config_data.ssl_verify
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error testing MCP connection for app {app_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error testing MCP connection: {str(e)}"
        )


@mcp_configs_router.post("/{config_id}",
                         summary="Create or update MCP config",
                         tags=["MCP Configs"],
                         response_model=MCPConfigDetailSchema)
async def create_or_update_mcp_config(
    app_id: int,
    config_id: int,
    config_data: CreateUpdateMCPConfigSchema,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
):
    """
    Create a new MCP config or update an existing one.
    """
    
    try:
        config = MCPConfigService.create_or_update_mcp_config(db, app_id, config_id, config_data)
        
        if config is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=MCP_CONFIG_NOT_FOUND_ERROR
            )
        
        # Return updated config (reuse the GET logic) — keep argument order
        # in sync with get_mcp_config's signature (app_id, config_id, auth_context, db, role).
        return await get_mcp_config(app_id, config.config_id, auth_context, db, role)
        
    except MCPDestinationReviewRequiredError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error creating/updating MCP config: {str(e)}"
        )


@mcp_configs_router.delete("/{config_id}",
                           summary="Delete MCP config",
                           tags=["MCP Configs"])
async def delete_mcp_config(
    app_id: int,
    config_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
):
    """
    Delete an MCP config.
    """
    
    try:
        success = MCPConfigService.delete_mcp_config(db, app_id, config_id)
        
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=MCP_CONFIG_NOT_FOUND_ERROR
            )
        
        return {"message": "MCP config deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error deleting MCP config: {str(e)}"
        )


# ==================== EXPORT/IMPORT ENDPOINTS ====================


@mcp_configs_router.post(
    "/{config_id}/export",
    summary="Export MCP Configuration",
    tags=["MCP Configs", "Export/Import"],
    status_code=status.HTTP_200_OK
)
async def export_mcp_config(
    app_id: int,
    config_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """Export MCP Configuration to JSON file (sanitized)."""
    try:
        export_service = MCPConfigExportService(db)
        export_data = export_service.export_mcp_config(
            config_id,
            app_id,
            getattr(auth_context, 'user_id', None)
        )
        
        filename = (
            f"{export_data.mcp_config.name.replace(' ', '_')}"
            f"_mcp_config.json"
        )
        
        return JSONResponse(
            content=export_data.model_dump(mode='json'),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )
    except ValueError as e:
        logger.warning(f"Export failed: {str(e)}")
        if "not found" in str(e):
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(e))
        else:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    except Exception as e:
        logger.error(f"Export error: {str(e)}", exc_info=True)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Export failed")


@mcp_configs_router.get(
    "/{config_id}/tools-catalog", summary="Get saved MCP tool catalog", tags=["MCP Configs"],
)
async def get_mcp_tools_catalog(
    app_id: int,
    config_id: int,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role(AppRole.EDITOR))],
) -> MCPConfigCatalogSchema:
    catalog = await MCPConfigService.get_tools_catalog(db, app_id, config_id)
    if catalog is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, MCP_CONFIG_NOT_FOUND_ERROR)
    response.headers["Cache-Control"] = "no-store"
    return catalog


@mcp_configs_router.post(
    "/{config_id}/tools-catalog/refresh", summary="Discover and publish saved MCP tools",
    tags=["MCP Configs"],
)
async def refresh_mcp_tools_catalog(
    app_id: int,
    config_id: int,
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role(AppRole.ADMINISTRATOR))],
) -> MCPConfigCatalogSchema:
    try:
        catalog = await MCPConfigService.get_tools_catalog(db, app_id, config_id, publish=True)
    except MCPCatalogConfigChangedError:
        raise HTTPException(status.HTTP_409_CONFLICT, "MCP config changed during discovery") from None
    if catalog is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, MCP_CONFIG_NOT_FOUND_ERROR)
    return catalog


@mcp_configs_router.post("/{config_id}/test",
                         summary="Test MCP connection",
                         tags=["MCP Configs"])
async def test_mcp_connection(
    app_id: int,
    config_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
):
    """
    Test connection to MCP server and list tools.
    """
    try:
        return await MCPConfigService.test_connection(db, app_id, config_id)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error testing MCP connection: {str(e)}"
        ) 