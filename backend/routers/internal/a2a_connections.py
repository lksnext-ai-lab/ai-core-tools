"""Internal API for A2A (remote agent) connections of an App (plan AD-14).

HTTP only: every rule lives in ``A2AConnectionService``, which has no role checks, so each mutating or network
route is gated here. Errors are mapped to ``{"detail", "error_code"}`` with fixed, URL-free messages.
"""

from typing import Annotated

from db.database import get_db
from fastapi import APIRouter, Depends, Response, status
from lks_idprovider import AuthContext
from routers.controls.app_error_route import app_error_route
from routers.controls.rate_limit import RateLimitExceededError, enforce_keyed_rate_limit
from routers.controls.role_authorization import AppRole, require_min_role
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
from services.a2a_client.connection_service import A2AConnectionService
from services.a2a_client.errors import MESSAGES, A2AClientAppError
from services.a2a_client.factory import build_a2a_connection_service
from sqlalchemy.orm import Session
from utils.a2a_client_config import A2AClientConfig, get_a2a_client_config
from utils.error_handlers import ConflictError, NotFoundError, ValidationError


def _safe_message(exc: Exception) -> str | None:
    """The fixed, URL-free message of an A2A code, whatever text the raiser attached (None = default)."""
    return MESSAGES[exc.code] if isinstance(exc, A2AClientAppError) else None


_A2ARoute = app_error_route(
    A2AClientAppError,
    NotFoundError,
    ValidationError,
    ConflictError,
    RateLimitExceededError,
    scrub_validation_errors=True,
    message_for=_safe_message,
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
