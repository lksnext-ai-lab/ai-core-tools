"""Import routes map an invalid tool policy to 422 (with the field path) and let an engine failure reach the global
handler (503) instead of 400/500."""
import asyncio
import io
import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, UploadFile

from utils.tool_policy_errors import ToolPolicyConfigError, ToolPolicyError

pytestmark = pytest.mark.unit

CONFIG_ERR = ToolPolicyConfigError("tools.x.args.k", "Middleware 'p' is not valid: bad rule")


def _upload(payload) -> UploadFile:
    return UploadFile(file=io.BytesIO(json.dumps(payload).encode()), filename="f.json")


def _mw_file():
    return {"metadata": {}, "middleware": {"name": "p", "middleware_type": "tool_authorization", "config": {}}}


def _call_mw_import(exc):
    from routers.internal import middlewares

    with patch.object(middlewares.MiddlewareImportService, "import_middleware", side_effect=exc):
        return middlewares.import_middleware(1, _upload(_mw_file()), MagicMock(), MagicMock(), MagicMock())


def test_middleware_import_invalid_policy_is_422_with_path():
    with pytest.raises(HTTPException) as exc:
        _call_mw_import(CONFIG_ERR)
    assert exc.value.status_code == 422 and "tools.x.args.k" in exc.value.detail


def test_middleware_import_plain_value_error_stays_400():
    with pytest.raises(HTTPException) as exc:
        _call_mw_import(ValueError("nope"))
    assert exc.value.status_code == 400


def test_middleware_import_engine_failure_propagates():
    with pytest.raises(ToolPolicyError) as exc:
        _call_mw_import(ToolPolicyError(reason="engine_unavailable"))
    assert exc.value.status_code == 503


def _agent_file():
    return {"metadata": {}, "agent": {"name": "a", "system_prompt": "p", "service_name": "s"}}


def _call_agent_import(exc):
    from routers.internal import agents

    svc = MagicMock()
    svc.validate_import.return_value = MagicMock(requires_ai_service_selection=False)
    svc.import_agent.side_effect = exc
    with patch.object(agents, "AgentImportService", return_value=svc), \
            patch.object(agents, "AgentExportFileSchema", return_value=MagicMock()):
        return asyncio.run(agents.import_agent(
            1, _upload(_agent_file()), agents.ImportOptions(), MagicMock(), MagicMock(), MagicMock()))


def test_agent_import_invalid_policy_is_422():
    with pytest.raises(HTTPException) as exc:
        _call_agent_import(CONFIG_ERR)
    assert exc.value.status_code == 422 and "tools.x.args.k" in exc.value.detail


def test_agent_import_engine_failure_is_not_swallowed():
    with pytest.raises(ToolPolicyError):
        _call_agent_import(ToolPolicyError(reason="engine_unavailable"))


def _call_app_import(exc):
    from routers.internal import apps

    auth = MagicMock()
    auth.identity.id = "1"
    with patch("services.full_app_import_service.FullAppImportService") as svc_cls, \
            patch.object(apps, "AppExportFileSchema", return_value=MagicMock()):
        svc_cls.return_value.import_full_app.side_effect = exc
        return asyncio.run(apps.import_full_app(
            _upload({}), auth, MagicMock(), apps.ConflictMode.FAIL, None, None, None))


def test_app_import_invalid_policy_is_422():
    with pytest.raises(HTTPException) as exc:
        _call_app_import(CONFIG_ERR)
    assert exc.value.status_code == 422


def test_app_import_engine_failure_is_not_swallowed():
    with pytest.raises(ToolPolicyError):
        _call_app_import(ToolPolicyError(reason="engine_unavailable"))


@pytest.mark.parametrize("err", [CONFIG_ERR, ToolPolicyError(reason="engine_unavailable")])
def test_full_app_service_aborts_on_policy_errors(err):
    """A policy error is not a per-component error (which would be swallowed into ``total_errors``)."""
    from services.full_app_import_service import FullAppImportService

    svc = FullAppImportService.__new__(FullAppImportService)
    svc.session = MagicMock()
    svc._create_new_app = MagicMock(return_value=(7, "app"))
    svc._import_component_type = MagicMock(side_effect=err)
    export = MagicMock()
    with pytest.raises(type(err)):
        svc.import_full_app(export, 1, MagicMock(), None, None, None)
    svc.session.rollback.assert_called()


def _full_app_svc():
    from services.full_app_import_service import FullAppImportService

    svc = FullAppImportService.__new__(FullAppImportService)
    svc.session = MagicMock()
    svc._create_new_app = MagicMock(return_value=(7, "app"))
    svc._import_component_type = MagicMock(return_value=(0, [], {}))
    return svc


@pytest.mark.parametrize("err", [CONFIG_ERR, ToolPolicyError(reason="engine_unavailable")])
def test_full_app_import_validates_policies_before_any_write(err):
    svc = _full_app_svc()
    with patch("services.full_app_import_service.MiddlewareImportService.validate_tool_policies",
               side_effect=err), pytest.raises(type(err)):
        svc.import_full_app(MagicMock(), 1, MagicMock(), None, None, None)
    svc._create_new_app.assert_not_called()
    svc._import_component_type.assert_not_called()


def test_selection_auto_includes_the_policy_of_selected_agents():
    from schemas.export_schemas import AppExportFileSchema, ExportAgentSchema, ExportMiddlewareSchema, ExportMetadataSchema

    agent = ExportAgentSchema.model_construct(name="a", middleware_names=["pol", "other"], agent_tool_refs=[])
    export = AppExportFileSchema.model_construct(
        metadata=ExportMetadataSchema(), agents=[agent],
        middlewares=[
            ExportMiddlewareSchema(name="pol", middleware_type="tool_authorization", config={}),
            ExportMiddlewareSchema(name="other", middleware_type="guardrails", config={}),
        ],
    )
    for field in ("ai_services", "embedding_services", "output_parsers", "mcp_configs", "a2a_connections",
                  "silos", "repositories", "domains"):
        setattr(export, field, [])
    svc = _full_app_svc()
    seen = {}

    def capture(component_type, data, *a, **k):
        if component_type == "middlewares":
            seen["names"] = [m.name for m in data.middlewares]
        return 0, [], {}

    svc._import_component_type = MagicMock(side_effect=capture)
    svc._create_new_app = MagicMock(return_value=(7, "app"))
    result = svc.import_full_app(export, 1, MagicMock(), None, {"agent": ["a"], "middleware": []}, None)
    assert seen["names"] == ["pol"]  # the unselected guardrails is left out, the policy is forced in
    assert [w for w in result.total_warnings if "'pol'" in w and "not selected" in w]
    svc.session.commit.assert_called()


def test_no_auto_include_warning_when_the_policy_was_selected():
    from schemas.export_schemas import AppExportFileSchema, ExportAgentSchema, ExportMiddlewareSchema, ExportMetadataSchema

    agent = ExportAgentSchema.model_construct(name="a", middleware_names=["pol"], agent_tool_refs=[])
    export = AppExportFileSchema.model_construct(
        metadata=ExportMetadataSchema(), agents=[agent],
        middlewares=[ExportMiddlewareSchema(name="pol", middleware_type="tool_authorization", config={})],
    )
    for field in ("ai_services", "embedding_services", "output_parsers", "mcp_configs", "a2a_connections",
                  "silos", "repositories", "domains"):
        setattr(export, field, [])
    svc = _full_app_svc()
    result = svc.import_full_app(export, 1, MagicMock(), None, {"agent": ["a"], "middleware": ["pol"]}, None)
    assert not [w for w in result.total_warnings if "not selected" in w]


def test_app_is_committed_before_components_and_survives_a_failed_middleware():
    from schemas.export_schemas import AppExportFileSchema, ExportMiddlewareSchema, ExportMetadataSchema

    export = AppExportFileSchema.model_construct(
        metadata=ExportMetadataSchema(), agents=[],
        middlewares=[ExportMiddlewareSchema(name="g", middleware_type="guardrails", config={})],
    )
    for field in ("ai_services", "embedding_services", "output_parsers", "mcp_configs", "a2a_connections",
                  "silos", "repositories", "domains"):
        setattr(export, field, [])
    from services.full_app_import_service import FullAppImportService

    svc = FullAppImportService.__new__(FullAppImportService)
    svc.session = MagicMock()
    order = []
    svc._create_new_app = MagicMock(side_effect=lambda *a: order.append("create") or (7, "app"))
    svc.session.commit.side_effect = lambda: order.append("commit")
    with patch("services.full_app_import_service.MiddlewareImportService") as mw_cls:
        mw_cls.validate_tool_policies = MagicMock()
        mw_cls.return_value.import_item.side_effect = ValueError("boom")
        result = svc.import_full_app(export, 1, MagicMock(), None, None, None)
    assert order[:2] == ["create", "commit"]
    assert any("'g' was not imported" in w for w in result.total_warnings)
