"""ToolPolicyError is mapped to 409 TOOL_POLICY_INVALID / 503 TOOL_POLICY_UNAVAILABLE by the app-level handler (main.py).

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
from utils.tool_policy_errors import (
    TOOL_POLICY_UNAVAILABLE_CODE,
    TOOL_POLICY_UNAVAILABLE_MESSAGE,
    ToolPolicyError,
)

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


def test_create_returns_503_when_the_engine_cannot_be_imported(monkeypatch, tool_policy_reset):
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
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "30"
    assert resp.json() == {"detail": TOOL_POLICY_UNAVAILABLE_MESSAGE, "error_code": TOOL_POLICY_UNAVAILABLE_CODE}


def test_non_policy_type_is_unaffected_by_an_unavailable_engine(monkeypatch, tool_policy_reset):
    """The pre-body warm-up swallows the failure: only tool_authorization needs the engine."""
    monkeypatch.setitem(sys.modules, "tenuo", None)
    tool_policy_reset.reset_for_tests()
    body = {"name": "Limit", "middleware_type": "model_call_limit", "config": {"run_limit": 3}}
    resp = _client().post("/apps/1/middlewares/0", json=body)
    assert resp.status_code != 503
    assert resp.json().get("error_code") != TOOL_POLICY_UNAVAILABLE_CODE


def test_write_routes_are_sync_so_validation_runs_in_the_threadpool():
    import inspect

    from routers.internal import middlewares as mw

    assert not inspect.iscoroutinefunction(mw.create_or_update_middleware)
    assert not inspect.iscoroutinefunction(mw.import_middleware)


def test_invalid_config_is_409():
    resp = _client_for_error(ToolPolicyError(reason="invalid_config"))
    assert resp.status_code == 409
    assert "Retry-After" not in resp.headers
    assert resp.json()["error_code"] == "TOOL_POLICY_INVALID"


def _client_for_error(exc: Exception):
    app = FastAPI()
    app.add_exception_handler(ToolPolicyError, main_app.exception_handlers[ToolPolicyError])

    @app.get("/boom")
    async def boom():
        raise exc

    return TestClient(app, raise_server_exceptions=False).get("/boom")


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


def test_policy_compile_runs_off_the_loop_and_the_validator_hits_the_cache(monkeypatch, tool_policy_reset):
    import threading

    from tools.middleware import tool_policy

    tool_policy_reset.reset_for_tests()
    compile_threads: list[int] = []
    validator_threads: list[int] = []
    real_compile, real_compile_policy = tool_policy._compile, tool_policy.compile_policy
    monkeypatch.setattr(tool_policy, "_compile", lambda cfg: (compile_threads.append(threading.get_ident()),
                                                              real_compile(cfg))[1])

    def spy(cfg):
        validator_threads.append(threading.get_ident())
        return real_compile_policy(cfg)

    monkeypatch.setattr(tool_policy, "compile_policy", spy)
    body = {
        "name": "Policy", "middleware_type": "tool_authorization",
        "config": {"default": "allow", "mode": "enforce", "tools": {"t": {}}},
    }
    _client().post("/apps/1/middlewares/0", json=body)

    assert len(compile_threads) == 1, "the validator's compile must be a cache hit"
    # The first compile_policy call is the warm-up thread, the last is the body validator on the loop thread.
    assert validator_threads[0] == compile_threads[0] != validator_threads[-1]


def test_import_route_rejects_an_oversized_file():
    from routers.internal import middlewares as mw

    big = b"{" + b" " * (mw.MAX_IMPORT_BYTES + 1) + b"}"
    resp = _client().post("/apps/1/middlewares/import", files={"file": ("m.json", big, "application/json")})
    assert resp.status_code == 413
