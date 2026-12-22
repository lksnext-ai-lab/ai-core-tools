"""tool-catalog and effective-tools routes: role gate, mounting, 404 mapping (service mocked)."""
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from db.database import get_db
from routers.internal import agents as agents_module
from routers.internal import apps as apps_module
from routers.internal import tool_catalog as tool_catalog_module
from routers.controls.role_authorization import AppRole, RoleChecker
from routers.internal.auth_utils import get_current_user_oauth
from schemas.tool_catalog_schemas import EffectiveToolsResponse, ToolCatalogResponse
from utils.error_handlers import NotFoundError

pytestmark = pytest.mark.unit


def _route(router, suffix):
    router = tool_catalog_module.tool_catalog_router if suffix == "/tool-catalog" else agents_module.agents_router
    return next(r for r in router.routes
                if (r.path == "" if suffix == "/tool-catalog" else r.path.endswith(suffix)) and "GET" in r.methods)


def _role_checkers(route):
    return [d.call for d in route.dependant.dependencies if isinstance(d.call, RoleChecker)]


@pytest.mark.parametrize("suffix", ["/tool-catalog", "/effective-tools"])
def test_routes_are_mounted_and_require_viewer(suffix):
    route = _route(apps_module.apps_router, suffix)
    app = FastAPI()
    app.include_router(apps_module.apps_router, prefix="/internal/apps")
    paths = app.openapi()["paths"]
    assert "/internal/apps/{app_id}/tool-catalog" in paths
    assert "/internal/apps/{app_id}/agents/{agent_id}/effective-tools" in paths
    checkers = _role_checkers(route)
    assert len(checkers) == 1 and checkers[0].required_min_role == AppRole.VIEWER


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(apps_module.apps_router, prefix="/internal/apps")
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[get_current_user_oauth] = lambda: NS(identity=NS(id="1"))
    for suffix in ("/tool-catalog", "/effective-tools"):
        for checker in _role_checkers(_route(apps_module.apps_router, suffix)):
            app.dependency_overrides[checker] = lambda: AppRole.VIEWER
    return TestClient(app)


def test_catalog_route_returns_the_service_payload(client):
    with patch("routers.internal.tool_catalog.ToolCatalogService.platform_catalog",
               return_value=ToolCatalogResponse(tools=[])) as svc:
        r = client.get("/internal/apps/4/tool-catalog")
    assert r.status_code == 200 and r.json() == {"tools": []}
    assert svc.call_args.args[1] == 4


def test_effective_tools_route_maps_a_missing_agent_to_404(client):
    with patch.object(agents_module.ToolCatalogService, "effective_tools", side_effect=NotFoundError("Agent not found")):
        r = client.get("/internal/apps/4/agents/9/effective-tools")
    assert r.status_code == 404


def test_effective_tools_route_ok(client):
    payload = EffectiveToolsResponse(agent_id=9)
    with patch.object(agents_module.ToolCatalogService, "effective_tools", return_value=payload) as svc:
        r = client.get("/internal/apps/4/agents/9/effective-tools")
    assert r.status_code == 200 and r.json()["policy_status"] == "none"
    assert svc.call_args.args[1:] == (4, 9)


def test_role_checker_rejects_a_user_below_viewer():
    from fastapi import HTTPException

    checker = RoleChecker(required_min_role=AppRole.VIEWER)
    with patch("routers.controls.role_authorization.resolve_user_app_role", return_value=AppRole.USER):
        with pytest.raises(HTTPException) as exc:
            checker(app_id=4, auth_context=NS(identity=NS(id="1")), db=MagicMock())
    assert exc.value.status_code == 403
