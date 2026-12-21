"""ToolPolicyError is mapped to 409 TOOL_POLICY_INVALID by the app-level handler (main.py).

The real middlewares router is mounted on a small app (auth/role/db dependencies overridden) that reuses the
handler registered on ``main.app``; no DB needed.
"""
import sys
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from db.database import get_db
from main import app as main_app
from routers.controls.role_authorization import RoleChecker
from routers.internal.auth_utils import get_current_user_oauth
from routers.internal.middlewares import middlewares_router
from tests.unit.tools.tool_authorization.conftest import tool_policy_reset  # noqa: F401 (shared fixture)
from utils.tool_policy_errors import TOOL_POLICY_INVALID_MESSAGE, ToolPolicyError

pytestmark = pytest.mark.unit


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(middlewares_router, prefix="/apps/{app_id}/middlewares")
    app.add_exception_handler(ToolPolicyError, main_app.exception_handlers[ToolPolicyError])
    app.dependency_overrides[get_current_user_oauth] = lambda: MagicMock()
    app.dependency_overrides[get_db] = lambda: MagicMock()
    for route in middlewares_router.routes:
        for dep in route.dependant.dependencies:
            if isinstance(dep.call, RoleChecker):
                app.dependency_overrides[dep.call] = lambda: None
    return TestClient(app, raise_server_exceptions=False)


def test_handler_is_registered_on_the_real_app():
    assert ToolPolicyError in main_app.exception_handlers


def test_create_returns_409_when_the_engine_cannot_be_imported(monkeypatch, tool_policy_reset):
    monkeypatch.setitem(sys.modules, "tenuo", None)
    tool_policy_reset.reset_for_tests()
    try:
        body = {
            "name": "Policy", "middleware_type": "tool_authorization",
            "config": {"default": "allow", "mode": "enforce", "tools": {"t": {}}},
        }
        resp = _client().post("/apps/1/middlewares/0", json=body)
    finally:
        monkeypatch.undo()
    assert resp.status_code == 409
    assert resp.json() == {"detail": TOOL_POLICY_INVALID_MESSAGE, "error_code": "TOOL_POLICY_INVALID"}


def test_invalid_rule_is_still_a_scrubbed_422():
    secret = "SENTINEL-(-secret"
    body = {
        "name": "Policy", "middleware_type": "tool_authorization",
        "config": {"tools": {"http_get": {"args": {"url": {"type": "regex", "pattern": secret}}}}},
    }
    resp = _client().post("/apps/1/middlewares/0", json=body)
    assert resp.status_code == 422
    assert "invalid regular expression" in resp.text
    assert secret not in resp.text
