from fastapi import APIRouter, Depends

# Import all public v1 routers
from .agents import agents_router
from .chat import chat_router
from .files import files_router
from .ocr import ocr_router
from .repositories import repositories_router
from .resources import resources_router
from .silos import silos_router
from .openai import openai_router
from .approvals import approvals_router
from .input_channel_events import input_channel_events_router
from routers.controls import enforce_allowed_origins, enforce_file_size_limit

# Create the main public v1 router
public_v1_router = APIRouter()

# Include sub-routers with proper app structure: /public/v1/app/{app_id}/... 
# Keep origin and file-size controls at the router level; execution limits are
# applied per agent in the endpoints that run an agent.
public_v1_router.include_router(agents_router, prefix="/app/{app_id}/agents", dependencies=[Depends(enforce_allowed_origins)])
public_v1_router.include_router(chat_router, prefix="/app/{app_id}/chat", dependencies=[Depends(enforce_file_size_limit), Depends(enforce_allowed_origins)])
public_v1_router.include_router(files_router, prefix="/app/{app_id}/files", dependencies=[Depends(enforce_file_size_limit), Depends(enforce_allowed_origins)])
public_v1_router.include_router(ocr_router, prefix="/app/{app_id}/ocr", dependencies=[Depends(enforce_file_size_limit), Depends(enforce_allowed_origins)])
public_v1_router.include_router(repositories_router, prefix="/app/{app_id}/repositories", dependencies=[Depends(enforce_allowed_origins)])
public_v1_router.include_router(resources_router, prefix="/app/{app_id}/resources", dependencies=[Depends(enforce_file_size_limit), Depends(enforce_allowed_origins)])
public_v1_router.include_router(silos_router, prefix="/app/{app_id}/silos", dependencies=[Depends(enforce_file_size_limit), Depends(enforce_allowed_origins)])
public_v1_router.include_router(openai_router, prefix="/app/{app_id}/openai/v1", dependencies=[Depends(enforce_file_size_limit), Depends(enforce_allowed_origins)])
public_v1_router.include_router(approvals_router, prefix="/app/{app_id}/approvals", dependencies=[Depends(enforce_allowed_origins)])
# Webhook called by the messaging platforms: no API key and no origin check (the provider proves the caller);
# the route itself is excluded from the OpenAPI schema.
public_v1_router.include_router(input_channel_events_router)
