"""Internal API for A2A (remote agent) connections of an App (plan AD-14).

HTTP only: every rule lives in ``A2AConnectionService``, which has no role checks, so each mutating or network
route is gated here. Errors are mapped to ``{"detail", "error_code"}`` with fixed, URL-free messages.
"""

import json
from typing import Annotated

from db.database import get_db
from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from fastapi.responses import JSONResponse
from lks_idprovider import AuthContext
from routers.controls.app_error_route import app_error_route
from routers.controls.rate_limit import RateLimitExceededError, enforce_keyed_rate_limit
from routers.controls.role_authorization import AppRole, has_min_role, require_min_role
from routers.internal.auth_utils import get_current_user_oauth
from schemas.a2a_connection_schemas import (
    A2AConnectionCreate,
    A2AConnectionDetail,
    A2AConnectionListItem,
    A2AConnectionUpdate,
    DiscoverRequest,
    DiscoverResponse,
    RefreshResponse,
    TestResponse,
    UsageResponse,
)
from schemas.export_schemas import A2AConnectionExportFileSchema
from schemas.import_schemas import ConflictMode, ImportResponseSchema
from services.a2a_client.connection_service import A2AConnectionService
from services.a2a_client.errors import A2AClientAppError, safe_message
from services.a2a_client.export_service import A2AConnectionExportService
from services.a2a_client.factory import build_a2a_connection_service
from services.a2a_client.import_service import A2AConnectionImportService, max_import_bytes
from sqlalchemy.orm import Session
from utils.a2a_client_config import A2AClientConfig, get_a2a_client_config
from utils.error_handlers import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)


_A2ARoute = app_error_route(
    A2AClientAppError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
    ConflictError,
    RateLimitExceededError,
    scrub_validation_errors=True,
    message_for=safe_message,
)


a2a_connections_router = APIRouter(route_class=_A2ARoute)

DbDep = Annotated[Session, Depends(get_db)]
AuthDep = Annotated[AuthContext, Depends(get_current_user_oauth)]
ViewerRole = Annotated[AppRole, Depends(require_min_role("viewer"))]
AdminRole = Annotated[AppRole, Depends(require_min_role("administrator"))]


def get_a2a_cfg() -> A2AClientConfig:
    """Resolved A2A client configuration (overridable in tests)."""
    return get_a2a_client_config()


CfgDep = Annotated[A2AClientConfig, Depends(get_a2a_cfg)]


def get_a2a_connection_service(db: DbDep, cfg: CfgDep) -> A2AConnectionService:
    """Build the service with the real discovery stack."""
    return build_a2a_connection_service(db, cfg)


ServiceDep = Annotated[A2AConnectionService, Depends(get_a2a_connection_service)]


def get_a2a_import_service(db: DbDep, cfg: CfgDep) -> A2AConnectionImportService:
    """Import service (synchronous, no network: it needs no discovery stack)."""
    return A2AConnectionImportService(db, cfg)


ImportServiceDep = Annotated[A2AConnectionImportService, Depends(get_a2a_import_service)]


_RATE_LIMITED_CODE = "A2A_RATE_LIMITED"


def _budget_key(app_id: int, auth: AuthContext) -> str:
    return f"a2a_client_admin:{app_id}:{auth.identity.id}"


def _consume_admin_budget(app_id: int, auth: AuthContext, cfg: A2AClientConfig) -> None:
    """Spend one request of the per-minute budget of this user and App (shared by the network routes)."""
    enforce_keyed_rate_limit(
        _budget_key(app_id, auth), cfg.admin_rate_limit_per_minute, _RATE_LIMITED_CODE
    )


def _admin_rate_limit(
    app_id: int, _role: AdminRole, auth: AuthDep, cfg: CfgDep
) -> None:
    """ADMINISTRATOR role check plus the shared budget."""
    _consume_admin_budget(app_id, auth, cfg)


AdminRateLimited = [Depends(_admin_rate_limit)]


# ==================== STATIC ROUTES (before /{connection_id}) ====================


@a2a_connections_router.post(
    "/discover",
    response_model=DiscoverResponse,
    summary="Preview a remote agent card",
    dependencies=AdminRateLimited,
)
async def discover_a2a_connection(
    app_id: int, data: DiscoverRequest, service: ServiceDep
) -> DiscoverResponse:
    return await service.discover(app_id, data)


@a2a_connections_router.get(
    "/", response_model=list[A2AConnectionListItem], summary="List A2A connections"
)
async def list_a2a_connections(
    app_id: int, _role: ViewerRole, service: ServiceDep
) -> list[A2AConnectionListItem]:
    return service.list(app_id)


@a2a_connections_router.post(
    "/",
    response_model=A2AConnectionDetail,
    status_code=status.HTTP_201_CREATED,
    summary="Create an A2A connection",
    dependencies=AdminRateLimited,
)
async def create_a2a_connection(
    app_id: int, data: A2AConnectionCreate, service: ServiceDep
) -> A2AConnectionDetail:
    return await service.create(app_id, data)


@a2a_connections_router.post(
    "/import",
    response_model=ImportResponseSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Import an A2A connection from an export file",
    tags=["Export/Import"],
)
async def import_a2a_connection(
    app_id: int,
    file: Annotated[UploadFile, File(...)],
    _role: AdminRole,
    db: DbDep,
    cfg: CfgDep,
    service: ImportServiceDep,
    conflict_mode: Annotated[ConflictMode, Query()] = ConflictMode.FAIL,
    new_name: Annotated[str | None, Query(max_length=100)] = None,
) -> ImportResponseSchema:
    """Import a connection file. It makes no network call (so it does not spend the discovery rate-limit
    budget); the file never carries credentials and the connection needs them entered before use."""
    limit = max_import_bytes(cfg)
    content = await file.read(limit + 1)
    if len(content) > limit:
        raise ValidationError("The import file is too large.")
    try:
        export_data = A2AConnectionExportFileSchema(**json.loads(content))
    except (ValueError, TypeError, RecursionError):  # JSON errors and pydantic errors are ValueErrors
        raise ValidationError("The import file is not a valid A2A connection export.") from None
    summary = service.import_a2a_connection(export_data, app_id, conflict_mode, new_name)
    db.commit()
    return ImportResponseSchema(
        success=True,
        message=f"A2A connection '{summary.component_name}' imported successfully",
        summary=summary,
    )


# ==================== ROUTES WITH {connection_id} ====================


@a2a_connections_router.get(
    "/{connection_id}",
    response_model=A2AConnectionDetail,
    summary="Get an A2A connection",
)
async def get_a2a_connection(
    app_id: int, connection_id: int, _role: ViewerRole, service: ServiceDep
) -> A2AConnectionDetail:
    return service.get(app_id, connection_id)


@a2a_connections_router.get(
    "/{connection_id}/usage",
    response_model=UsageResponse,
    summary="Agents using an A2A connection",
)
async def get_a2a_connection_usage(
    app_id: int, connection_id: int, _role: ViewerRole, service: ServiceDep
) -> UsageResponse:
    return service.usage(app_id, connection_id)


@a2a_connections_router.put(
    "/{connection_id}",
    response_model=A2AConnectionDetail,
    summary="Update an A2A connection",
)
async def update_a2a_connection(
    app_id: int,
    connection_id: int,
    data: A2AConnectionUpdate,
    _role: AdminRole,
    auth: AuthDep,
    cfg: CfgDep,
    service: ServiceDep,
) -> A2AConnectionDetail:
    return await service.update(
        app_id,
        connection_id,
        data,
        before_network=lambda: _consume_admin_budget(app_id, auth, cfg),
    )


@a2a_connections_router.delete(
    "/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an A2A connection",
)
async def delete_a2a_connection(
    app_id: int, connection_id: int, _role: AdminRole, service: ServiceDep
) -> Response:
    service.delete(app_id, connection_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@a2a_connections_router.post(
    "/{connection_id}/test",
    response_model=TestResponse,
    summary="Test an A2A connection",
    dependencies=AdminRateLimited,
)
async def test_a2a_connection(
    app_id: int, connection_id: int, service: ServiceDep
) -> TestResponse:
    return await service.test(app_id, connection_id)


@a2a_connections_router.post(
    "/{connection_id}/refresh",
    response_model=RefreshResponse,
    summary="Re-fetch the card snapshot of an A2A connection",
    dependencies=AdminRateLimited,
)
async def refresh_a2a_connection(
    app_id: int, connection_id: int, service: ServiceDep
) -> RefreshResponse:
    return await service.refresh(app_id, connection_id)


@a2a_connections_router.post(
    "/{connection_id}/export",
    summary="Export an A2A connection (credentials removed; ADMINISTRATOR when it uses authentication)",
    tags=["Export/Import"],
)
async def export_a2a_connection(
    app_id: int, connection_id: int, role: ViewerRole, auth: AuthDep, db: DbDep
) -> JSONResponse:
    export_data = A2AConnectionExportService(db).export_a2a_connection(
        connection_id,
        app_id,
        getattr(auth, "user_id", None),
        include_authenticated=has_min_role(role, AppRole.ADMINISTRATOR),
    )
    return JSONResponse(
        content=export_data.model_dump(mode="json"),
        headers={"Content-Disposition": f'attachment; filename="a2a_connection_{connection_id}.json"'},
    )
