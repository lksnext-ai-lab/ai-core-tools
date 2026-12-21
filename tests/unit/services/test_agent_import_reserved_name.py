"""Imported agents cannot take a reserved platform tool name / shape (they bypass AgentService)."""
from unittest.mock import MagicMock, patch

import pytest

from schemas.export_schemas import AgentExportFileSchema, ExportAgentSchema, ExportMetadataSchema
from schemas.import_schemas import ConflictMode
from services.agent_import_service import AgentImportService

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("name", ["python_repl", "search_docs_12", "a2a_remote", "python repl"])
def test_reserved_agent_name_is_rejected_before_any_side_effect(name):
    svc = AgentImportService.__new__(AgentImportService)
    svc.session = MagicMock()
    svc.get_by_name_and_app = MagicMock(return_value=None)
    export = AgentExportFileSchema(
        metadata=ExportMetadataSchema(),
        agent=ExportAgentSchema.model_construct(name=name, middleware_names=[]),
    )
    with pytest.raises(ValueError, match="reserved"):
        svc.import_agent(export, 1, ConflictMode.FAIL)
    svc.session.add.assert_not_called()


def test_new_name_that_is_reserved_is_rejected_too():
    svc = AgentImportService.__new__(AgentImportService)
    svc.session = MagicMock()
    svc.get_by_name_and_app = MagicMock(return_value=None)
    export = AgentExportFileSchema(
        metadata=ExportMetadataSchema(),
        agent=ExportAgentSchema.model_construct(name="fine", middleware_names=[]),
    )
    with pytest.raises(ValueError, match="reserved"):
        svc.import_agent(export, 1, ConflictMode.RENAME, new_name="python_repl")


def test_policies_are_validated_before_any_write():
    from schemas.export_schemas import ExportMiddlewareSchema
    from utils.tool_policy_errors import ToolPolicyConfigError

    svc = AgentImportService.__new__(AgentImportService)
    svc.session = MagicMock()
    svc.get_by_name_and_app = MagicMock(return_value=None)
    svc._find_ai_service_by_name = MagicMock()
    export = AgentExportFileSchema.model_construct(
        metadata=ExportMetadataSchema(),
        agent=ExportAgentSchema.model_construct(name="fine", middleware_names=["p"]),
        middlewares=[ExportMiddlewareSchema(name="p", middleware_type="tool_authorization", config={})],
        ai_service=None,
    )
    with patch("services.agent_import_service.MiddlewareImportService.validate_tool_policies",
               side_effect=ToolPolicyConfigError("tools", "bad")), pytest.raises(ToolPolicyConfigError):
        svc.import_agent(export, 1, ConflictMode.FAIL)
    svc._find_ai_service_by_name.assert_not_called()
    svc.session.add.assert_not_called()
    svc.session.commit.assert_not_called()


def test_missing_policy_in_middleware_map_fails_the_agent_import():
    from schemas.export_schemas import ExportMiddlewareSchema
    from utils.tool_policy_errors import ToolPolicyConfigError

    svc = AgentImportService.__new__(AgentImportService)
    export = AgentExportFileSchema.model_construct(
        metadata=ExportMetadataSchema(),
        agent=ExportAgentSchema.model_construct(name="fine", middleware_names=["p"]),
        middlewares=[ExportMiddlewareSchema(name="p", middleware_type="tool_authorization", config={})],
    )
    with pytest.raises(ToolPolicyConfigError):
        svc._resolve_middlewares(export, 1, {}, None, {}, [])


def test_linked_policy_check_rejects_a_policy_holding_a_renamed_tool_rule():
    from models.middleware import MiddlewareType
    from services.middleware_import_service import MiddlewareImportService
    from utils.tool_policy_errors import ToolPolicyConfigError

    policy = MagicMock(middleware_type=MiddlewareType.TOOL_AUTHORIZATION, config={"tools": {"old": {}}})
    policy.name = "kept"
    with pytest.raises(ToolPolicyConfigError):
        MiddlewareImportService.check_linked_policy_follows_renames(policy, {"old": "new"})
    MiddlewareImportService.check_linked_policy_follows_renames(policy, {"x": "y"})
    MiddlewareImportService.check_linked_policy_follows_renames(policy, None)
