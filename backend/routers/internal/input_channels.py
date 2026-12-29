"""Internal API of the input channels of an App (AD-13).

HTTP only: every rule lives in ``InputChannelService``, which has no role checks, so each route is gated here
(VIEWER reads, ADMINISTRATOR writes and tests). Errors are mapped to ``{"detail", "error_code"}`` with fixed
messages. Included under ``/apps/{app_id}``. Static paths come before ``/{channel_id}``.
"""

from collections.abc import Callable
from typing import Annotated

from db.database import get_db
from fastapi import APIRouter, Depends, Response, status
from lks_idprovider import AuthContext
from routers.controls.app_error_route import app_error_route
from routers.controls.rate_limit import RateLimitExceededError, enforce_keyed_rate_limit
from routers.controls.role_authorization import AppRole, require_min_role
from routers.internal.auth_utils import get_current_user_oauth
from schemas.input_channel_schemas import (
    AgentOptionRead,
    ConnectionTestResponse,
    InputChannelCreate,
    InputChannelList,
    InputChannelProviderRead,
    InputChannelRead,
    InputChannelUpdate,
)
from services.input_channels import api_errors as codes
from services.input_channels.api_errors import InputChannelError
from services.input_channels.channel_service import InputChannelService
from services.input_channels.provider_catalog import list_provider_descriptions
from sqlalchemy.orm import Session
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

_InputChannelRoute = app_error_route(
    InputChannelError, RateLimitExceededError, scrub_validation_errors=True
)

input_channels_router = APIRouter(route_class=_InputChannelRoute)

DbDep = Annotated[Session, Depends(get_db)]
AuthDep = Annotated[AuthContext, Depends(get_current_user_oauth)]
ViewerRole = Annotated[AppRole, Depends(require_min_role("viewer"))]
AdminRole = Annotated[AppRole, Depends(require_min_role("administrator"))]


def get_input_cfg() -> InputChannelsConfig:
    """Resolved input channels configuration (overridable in tests)."""
    return get_input_channels_config()


CfgDep = Annotated[InputChannelsConfig, Depends(get_input_cfg)]


def get_input_channel_service(db: DbDep, cfg: CfgDep) -> InputChannelService:
    return InputChannelService(db, cfg)


ServiceDep = Annotated[InputChannelService, Depends(get_input_channel_service)]


# The per-user budget spans every App the user administers: with only a per (App, user) key, an administrator of
# many Apps would multiply the outbound provider calls (Entra token requests) by the number of Apps. It is a fixed
# multiple of the per-App limit (0 stays "unlimited").
_USER_BUDGET_MULTIPLE = 3


def _spend_test_budget(app_id: int, auth: AuthDep, cfg: CfgDep) -> Callable[[], None]:
    """Budget of every route that calls the provider (create, update with a test, test)."""

    def consume() -> None:
        limit = cfg.test_rate_limit_per_minute
        enforce_keyed_rate_limit(
            f"input_channel_test:{app_id}:{auth.identity.id}", limit, codes.RATE_LIMITED
        )
        enforce_keyed_rate_limit(
            f"input_channel_test_user:{auth.identity.id}",
            limit * _USER_BUDGET_MULTIPLE,
            codes.RATE_LIMITED,
        )

    return consume


BudgetDep = Annotated[Callable[[], None], Depends(_spend_test_budget)]


@input_channels_router.get(
    "/input-channel-providers",
    response_model=list[InputChannelProviderRead],
    summary="List input channel providers",
)
def list_input_channel_providers(
    app_id: int, _role: ViewerRole
) -> list[InputChannelProviderRead]:
    return list_provider_descriptions()


@input_channels_router.get(
    "/input-channels", response_model=InputChannelList, summary="List input channels"
)
def list_input_channels(
    app_id: int, _role: ViewerRole, service: ServiceDep
) -> InputChannelList:
    return service.list(app_id)


@input_channels_router.get(
    "/input-channels/agent-options",
    response_model=list[AgentOptionRead],
    summary="Agents a channel can be bound to",
)
def list_input_channel_agent_options(
    app_id: int, _role: ViewerRole, service: ServiceDep
) -> list[AgentOptionRead]:
    return service.agent_options(app_id)


@input_channels_router.post(
    "/input-channels",
    response_model=InputChannelRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create an input channel",
)
async def create_input_channel(
    app_id: int,
    data: InputChannelCreate,
    _role: AdminRole,
    auth: AuthDep,
    service: ServiceDep,
    budget: BudgetDep,
) -> InputChannelRead:
    return await service.create(
        app_id, data, int(auth.identity.id), before_network=budget
    )


@input_channels_router.get(
    "/input-channels/{channel_id}",
    response_model=InputChannelRead,
    summary="Get an input channel",
)
def get_input_channel(
    app_id: int, channel_id: int, _role: ViewerRole, service: ServiceDep
) -> InputChannelRead:
    return service.get(app_id, channel_id)


@input_channels_router.patch(
    "/input-channels/{channel_id}",
    response_model=InputChannelRead,
    summary="Update an input channel",
)
async def update_input_channel(
    app_id: int,
    channel_id: int,
    data: InputChannelUpdate,
    _role: AdminRole,
    service: ServiceDep,
    budget: BudgetDep,
) -> InputChannelRead:
    return await service.update(app_id, channel_id, data, before_network=budget)


@input_channels_router.delete(
    "/input-channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an input channel",
)
async def delete_input_channel(
    app_id: int, channel_id: int, _role: AdminRole, service: ServiceDep
) -> Response:
    await service.delete(app_id, channel_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@input_channels_router.post(
    "/input-channels/{channel_id}/test",
    response_model=ConnectionTestResponse,
    summary="Test an input channel",
)
async def test_input_channel(
    app_id: int,
    channel_id: int,
    _role: AdminRole,
    service: ServiceDep,
    budget: BudgetDep,
) -> ConnectionTestResponse:
    return await service.test(app_id, channel_id, before_network=budget)
