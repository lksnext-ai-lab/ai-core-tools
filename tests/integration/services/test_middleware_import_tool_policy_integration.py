"""Integration: a tool_authorization middleware survives export -> import into another App unchanged, an invalid
file is rejected with the field path (AC-19) and renamed tool agents move their rules. Needs the test DB (port 5433)."""
import pytest

from models.app import App
from models.middleware import MiddlewareType
from schemas.export_schemas import ExportMetadataSchema, MiddlewareExportFileSchema
from schemas.import_schemas import ConflictMode
from schemas.middleware_schemas import CreateUpdateMiddlewareSchema
from services.middleware_export_service import MiddlewareExportService
from services.middleware_import_service import MiddlewareImportService
from services.middleware_service import MiddlewareService
from utils.tool_policy_errors import ToolPolicyConfigError

pytestmark = pytest.mark.integration

POLICY = {
    "mode": "enforce",
    "default": "allow",
    "tools": {"helper_agent": {"args": {"limit": {"type": "range", "max": 5}}}, "server:web": {}},
}


def _create(db, app_id, name="Policy", config=None):
    return MiddlewareService.create_or_update_middleware(
        db, app_id, 0,
        CreateUpdateMiddlewareSchema(
            name=name, description="", middleware_type=MiddlewareType.TOOL_AUTHORIZATION.value,
            config=config or POLICY,
        ),
    )


def _other_app(db, fake_user) -> App:
    app = App(name="Import target", slug="import-target-tool-policy", owner_id=fake_user.user_id)
    db.add(app)
    db.flush()
    return app


def test_export_import_into_another_app_reproduces_identical_config(db, fake_app, fake_user):
    source = _create(db, fake_app.app_id)
    exported = MiddlewareExportService(db).export_middleware(source.middleware_id, fake_app.app_id)
    target = _other_app(db, fake_user)

    summary = MiddlewareImportService(db).import_middleware(exported, target.app_id, ConflictMode.FAIL)

    imported = MiddlewareImportService(db).get_by_name_and_app("Policy", target.app_id)
    assert imported is not None and imported.middleware_id == summary.component_id
    assert imported.config == source.config


def test_invalid_import_reports_field_path_and_creates_nothing(db, fake_app):
    bad = MiddlewareExportFileSchema.model_validate({
        "metadata": ExportMetadataSchema().model_dump(mode="json"),
        "middleware": {
            "name": "Bad", "middleware_type": "tool_authorization",
            "config": {"default": "allow", "tools": {"t": {"args": {"k": {"type": "bogus-secret"}}}}},
        },
    })
    with pytest.raises(ToolPolicyConfigError) as exc:
        MiddlewareImportService(db).import_middleware(bad, fake_app.app_id, ConflictMode.FAIL)
    assert exc.value.path and "bogus-secret" not in str(exc.value)
    assert MiddlewareImportService(db).get_by_name_and_app("Bad", fake_app.app_id) is None


def test_import_with_tool_renames_moves_the_rule(db, fake_app):
    source = _create(db, fake_app.app_id)
    exported = MiddlewareExportService(db).export_middleware(source.middleware_id, fake_app.app_id)

    summary = MiddlewareImportService(db).import_middleware(
        exported, fake_app.app_id, ConflictMode.RENAME
    )
    # Same file, imported with the tool agent renamed (as agent import does for a bundled tool agent).
    renamed = MiddlewareImportService(db).import_item(
        exported.middleware.model_copy(update={"name": "Policy renamed"}), fake_app.app_id, ConflictMode.FAIL,
        tool_renames={"helper_agent": "helper_agent_1"},
    )
    assert summary.component_id != renamed.component_id
    row = MiddlewareImportService(db).get_by_name_and_app("Policy renamed", fake_app.app_id)
    assert set(row.config["tools"]) == {"helper_agent_1", "server:web"}


def test_full_app_import_with_invalid_policy_creates_no_app(db, fake_user):
    """Policies are validated before the first write: a valid AI service + an invalid policy leaves no new App."""
    from schemas.export_schemas import AppExportFileSchema
    from services.full_app_import_service import FullAppImportService

    export = AppExportFileSchema.model_validate({
        "metadata": ExportMetadataSchema().model_dump(mode="json"),
        "app": {"name": "Policy import app"},
        "ai_services": [{"name": "svc", "provider": "OpenAI", "model_name": "gpt-4o", "api_key": "x"}],
        "middlewares": [{
            "name": "Bad", "middleware_type": "tool_authorization",
            "config": {"default": "allow", "tools": {"t": {"args": {"k": {"type": "bogus"}}}}},
        }],
    })
    before = db.query(App).filter(App.name.like("Policy import app%")).count()
    with pytest.raises(ToolPolicyConfigError):
        FullAppImportService(db).import_full_app(export, fake_user.user_id, ConflictMode.FAIL)
    assert db.query(App).filter(App.name.like("Policy import app%")).count() == before
