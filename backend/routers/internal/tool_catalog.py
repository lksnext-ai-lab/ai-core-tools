from typing import Annotated

from fastapi import APIRouter, Depends
from lks_idprovider import AuthContext
from sqlalchemy.orm import Session

from db.database import get_db
from routers.controls.role_authorization import AppRole, require_min_role
from routers.internal.auth_utils import get_current_user_oauth
from schemas.tool_catalog_schemas import ToolCatalogResponse
from services.tool_catalog_service import ToolCatalogService

tool_catalog_router = APIRouter()


@tool_catalog_router.get(
    "",
    response_model=ToolCatalogResponse,
    summary="Tools a tool policy of this App can name",
)
def get_tool_catalog(
    app_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    db: Annotated[Session, Depends(get_db)],
) -> ToolCatalogResponse:
    """Platform tool names (retrievers of the App's silos, workspace, skill and sandbox tools) and provider tools."""
    return ToolCatalogService.platform_catalog(db, app_id)
