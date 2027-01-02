"""Agents may not be named like a platform tool, and an approval rule never moves away from one."""

import pytest

from models.agent import Agent, AgentTool
from models.middleware import Middleware, MiddlewareType
from schemas.export_schemas import AgentExportFileSchema, ExportMiddlewareSchema
from schemas.import_schemas import ConflictMode
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from services.agent_service import AgentConfigError, AgentService
from services.middleware_import_service import MiddlewareImportService
from services.middleware_service import MiddlewareService
from tests.factories import AIServiceFactory, AppFactory
from utils.schema_utils import sanitize_identifier

pytestmark = pytest.mark.integration

TOOL = "save_file_to_repository"
RULE = {"allowed_decisions": ["approve", "reject"]}


def _agent(db, app, service, name, **fields) -> Agent:
    """Written directly: agents from before the names were reserved may have them."""
    agent = Agent(name=name, app_id=app.app_id, service_id=service.service_id, has_memory=False, **fields)
    db.add(agent)
    db.commit()
    return agent


def _save(db, app, service, name, agent_id=0) -> int:
    data = {"agent_id": agent_id, "app_id": app.app_id, "name": name, "service_id": service.service_id}
    return AgentService().create_or_update_agent(db, data, "agent")


def _hitl(db, app, interrupt_on, name="approvals") -> Middleware:
    middleware = Middleware(
        name=name, app_id=app.app_id, middleware_type=MiddlewareType.HUMAN_IN_THE_LOOP,
        config={"interrupt_on": interrupt_on},
    )
    db.add(middleware)
    db.commit()
    return middleware


def _export(db, agent) -> AgentExportFileSchema:
    export = AgentExportService(db).export_agent(agent.agent_id, agent.app_id)
    return AgentExportFileSchema.model_validate_json(export.model_dump_json())


@pytest.fixture
def world(factories, fake_app, fake_ai_service):
    db = factories
    other = AppFactory()
    other_service = AIServiceFactory(app=other)
    db.commit()
    return type("World", (), {
        "db": db, "app": fake_app, "ai": fake_ai_service, "other": other, "other_ai": other_service,
    })


@pytest.mark.parametrize("name", [TOOL, "save file to repository", "get_repository_file", "Bash"])
def test_an_agent_cannot_be_created_with_a_platform_tools_name(world, name):
    with pytest.raises(AgentConfigError, match="platform tool"):
        _save(world.db, world.app, world.ai, name)


def test_an_agent_cannot_be_renamed_to_a_platform_tools_name(world):
    agent = _agent(world.db, world.app, world.ai, "Archivist")

    with pytest.raises(AgentConfigError, match="platform tool"):
        _save(world.db, world.app, world.ai, TOOL, agent.agent_id)


def test_an_agent_that_already_has_such_a_name_stays_editable(world):
    agent = _agent(world.db, world.app, world.ai, TOOL)

    assert _save(world.db, world.app, world.ai, TOOL, agent.agent_id) == agent.agent_id


def test_renaming_such_an_agent_copies_the_rule_instead_of_moving_it(world):
    middleware = _hitl(world.db, world.app, {TOOL: RULE, "helper": RULE})

    MiddlewareService.rename_tool_in_approval_rules(world.db, world.app.app_id, TOOL, "archivist")
    MiddlewareService.rename_tool_in_approval_rules(world.db, world.app.app_id, "helper", "assistant")

    world.db.refresh(middleware)
    assert middleware.config["interrupt_on"] == {TOOL: RULE, "archivist": RULE, "assistant": RULE}


def test_an_imported_rule_is_copied_instead_of_moved():
    item = ExportMiddlewareSchema(name="approvals", middleware_type="human_in_the_loop", config={})
    config = {"interrupt_on": {TOOL: RULE, "helper": RULE}}

    made = MiddlewareImportService._validated_config(
        item, MiddlewareType.HUMAN_IN_THE_LOOP, config, {TOOL: "archivist", "helper": "assistant"}
    )

    assert set(made["interrupt_on"]) == {TOOL, "archivist", "assistant"}


def test_an_import_renames_the_agent_keeps_its_users_and_gates_it(world):
    sub = _agent(world.db, world.app, world.ai, TOOL, is_tool=True)
    parent = _agent(world.db, world.app, world.ai, "Parent")
    world.db.add(AgentTool(agent_id=parent.agent_id, tool_id=sub.agent_id))
    world.db.commit()
    exports = _export(world.db, sub), _export(world.db, parent)
    middleware = _hitl(world.db, world.other, {TOOL: RULE})
    unrelated = _hitl(world.db, world.other, {TOOL: RULE}, name="of other agents")
    importer = AgentImportService(world.db)

    imported = [
        importer.import_agent(
            export, world.other.app_id, ConflictMode.RENAME, selected_ai_service_id=world.other_ai.service_id,
            import_bundled_agent_tools=False, middleware_id_map={"approvals": middleware.middleware_id},
        )
        for export in exports
    ]

    new_name = imported[0].component_name
    assert new_name != TOOL and any("platform tool" in warning for warning in imported[0].warnings)
    uses = world.db.query(AgentTool).filter(AgentTool.agent_id == imported[1].component_id).all()
    assert [use.tool_id for use in uses] == [imported[0].component_id]
    world.db.refresh(middleware)
    assert set(middleware.config["interrupt_on"]) == {TOOL, sanitize_identifier(new_name)}
    world.db.refresh(unrelated)
    assert set(unrelated.config["interrupt_on"]) == {TOOL}, "a rule the import did not bring"


def test_the_previews_announce_the_rename(world):
    export = _export(world.db, _agent(world.db, world.app, world.ai, TOOL))
    importer = AgentImportService(world.db)
    expected = f"Agent '{TOOL}' will be imported as '{TOOL} (agent)': the name is a platform tool's"

    assert expected in importer.validate_import(export, world.other.app_id).warnings
    assert expected in importer.preview_import(export, world.other.app_id).global_warnings
    # Where the agent is already there, it is the chosen conflict mode that names the import.
    assert expected not in importer.validate_import(export, world.app.app_id).warnings


def test_an_import_refuses_a_chosen_platform_tools_name(world):
    export = _export(world.db, _agent(world.db, world.app, world.ai, "Archivist"))

    with pytest.raises(ValueError, match="platform tool"):
        AgentImportService(world.db).import_agent(
            export, world.other.app_id, ConflictMode.RENAME, new_name=TOOL,
            selected_ai_service_id=world.other_ai.service_id,
        )
