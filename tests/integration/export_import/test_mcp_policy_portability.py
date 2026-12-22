import json
from functools import partial

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models.agent import Agent, AgentMCP, AgentTool
from models.ai_service import AIService
from models.app import App
from models.mcp_config import MCPConfig
from schemas.export_schemas import AgentExportFileSchema, AppExportFileSchema
from schemas.import_schemas import ConflictMode
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from services.full_app_export_service import FullAppExportService
from services.full_app_import_service import FullAppImportService
from services.mcp_config_import_service import MCPConfigImportService
from services.mcp_policy_portability import MCPPortabilityError

pytestmark = pytest.mark.integration

ALLOWED = [{"server": "warehouse", "tool": "Read.Stock"}]


@pytest.fixture
def connection(db: Session, fake_app: App, fake_agent: Agent) -> MCPConfig:
    config = MCPConfig(
        app_id=fake_app.app_id,
        name="Inventory",
        ssl_verify=False,
        config={
            "warehouse": {"transport": "http", "url": "https://warehouse.example/mcp"},
            "retail": {"transport": "http", "url": "https://retail.example/mcp"},
        },
    )
    db.add(config)
    db.flush()
    db.add(AgentMCP(agent_id=fake_agent.agent_id, config_id=config.config_id, tools_mode="custom", allowed_tools=ALLOWED))
    db.flush()
    return config


def get_link(db: Session, agent_id: int) -> AgentMCP:
    return db.scalars(select(AgentMCP).where(AgentMCP.agent_id == agent_id)).one()


def row_counts(db: Session) -> tuple[int, ...]:
    return tuple(db.scalar(select(func.count()).select_from(model)) for model in (App, AIService, MCPConfig, Agent, AgentMCP))


@pytest.mark.parametrize(("mode", "tools"), [("custom", ALLOWED), ("custom", []), ("none", None), ("all", None)])
def test_agent_copy_round_trip_remaps_renamed_connection(db, fake_agent, connection, mode, tools):
    original = get_link(db, fake_agent.agent_id)
    original.tools_mode, original.allowed_tools = mode, tools
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id, include_ai_service=False)
    parsed = AgentExportFileSchema.model_validate_json(exported.model_dump_json())
    result = AgentImportService(db).import_agent(
        parsed, fake_agent.app_id, conflict_mode=ConflictMode.RENAME, new_name="Copied agent",
        selected_ai_service_id=fake_agent.service_id,
    )
    copied = get_link(db, result.component_id)
    assert copied.config_id != connection.config_id
    assert copied.mcp.app_id == fake_agent.app_id
    assert copied.mcp.name != connection.name
    assert copied.mcp.config == connection.config
    assert copied.mcp.ssl_verify is False
    assert (copied.tools_mode, copied.allowed_tools) == (mode, tools)


def test_bundle_remaps_tool_agent_policy(db, fake_agent, connection):
    child = Agent(app_id=fake_agent.app_id, name="Inventory tool", service_id=fake_agent.service_id, is_tool=True)
    db.add(child)
    db.flush()
    db.add_all([
        AgentTool(agent_id=fake_agent.agent_id, tool_id=child.agent_id),
        AgentMCP(agent_id=child.agent_id, config_id=connection.config_id, tools_mode="none"),
    ])
    db.flush()
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id, include_ai_service=False)
    result = AgentImportService(db).import_agent(
        exported, fake_agent.app_id, conflict_mode=ConflictMode.RENAME, new_name="Copied parent",
        selected_ai_service_id=fake_agent.service_id,
    )
    tool = db.scalars(select(AgentTool).where(AgentTool.agent_id == result.component_id)).one()
    parent_link = get_link(db, result.component_id)
    child_link = get_link(db, tool.tool_id)
    assert tool.tool_id != child.agent_id
    assert child_link.config_id == parent_link.config_id != connection.config_id
    assert (child_link.tools_mode, child_link.allowed_tools) == ("none", None)
    assert (parent_link.tools_mode, parent_link.allowed_tools) == ("custom", ALLOWED)


def test_unbundled_agent_copy_reuses_exact_connection(db, fake_agent, connection):
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id, include_mcp_configs=False)
    result = AgentImportService(db).import_agent(
        exported, fake_agent.app_id, conflict_mode=ConflictMode.RENAME, new_name="Copy with same connection",
        selected_ai_service_id=fake_agent.service_id,
    )
    copied = get_link(db, result.component_id)
    assert copied.config_id == connection.config_id
    assert (copied.tools_mode, copied.allowed_tools) == ("custom", ALLOWED)


def test_agent_copy_and_override_refuse_to_lose_profile_policy(db, fake_agent, connection):
    exporter = AgentExportService(db)
    previous_export = exporter.export_agent(fake_agent.agent_id, fake_agent.app_id, include_mcp_configs=False)
    link = get_link(db, fake_agent.agent_id)
    link.tools_mode, link.allowed_tools = "profiles", None
    db.flush()

    with pytest.raises(MCPPortabilityError, match="cannot be exported"):
        exporter.export_agent(fake_agent.agent_id, fake_agent.app_id)

    importer = AgentImportService(db)
    with pytest.raises(MCPPortabilityError, match="cannot override"):
        importer.import_agent(previous_export, fake_agent.app_id, conflict_mode=ConflictMode.OVERRIDE)
    assert "profiles" == get_link(db, fake_agent.agent_id).tools_mode


@pytest.mark.parametrize("override", [False, True])
def test_legacy_agent_import_only_defaults_new_links_to_all(db, fake_agent, connection, override):
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id, include_mcp_configs=False)
    payload = exported.model_dump()
    payload["metadata"]["export_version"] = "1.0.0"
    payload["agent"]["agent_mcp_refs"] = [{"mcp_name": connection.name}]
    result = AgentImportService(db).import_agent(
        AgentExportFileSchema.model_validate(payload), fake_agent.app_id,
        conflict_mode=ConflictMode.OVERRIDE if override else ConflictMode.RENAME,
        selected_ai_service_id=fake_agent.service_id,
    )
    link = get_link(db, result.component_id)
    assert link.config_id == connection.config_id
    assert (link.tools_mode, link.allowed_tools) == (("custom", ALLOWED) if override else ("all", None))


@pytest.mark.parametrize("issue", ["policy", "version", "server", "tool", "connection", "replacement"])
def test_agent_rejects_bad_mcp_reference_before_creating_dependencies(db, fake_agent, connection, monkeypatch, issue):
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id)
    payload = exported.model_dump()
    ref = payload["agent"]["agent_mcp_refs"][0]
    if issue in {"policy", "version"}:
        if issue == "version":
            payload["metadata"].pop("export_version")
        payload["agent"]["agent_mcp_refs"] = [{"mcp_name": connection.name}]
        message = "Missing explicit tool policy"
    elif issue == "server":
        ref["allowed_tools"][0]["server"] = "Warehouse"
        message = "Server key 'Warehouse'"
    elif issue == "tool":
        payload["mcp_configs"] = []
        monkeypatch.setattr(
            "services.mcp_policy_portability.get_published_tool_names", lambda config: {"warehouse": {"read.stock"}},
        )
        message = "Original tool 'Read.Stock' is missing"
    else:
        payload["mcp_configs"] = []
        if issue == "connection":
            ref["mcp_name"] = "Inventory (similar)"
            message = "Connection not found"
        else:
            connection.config = {"warehouse": {"transport": "http", "url": "https://replacement.example/mcp"}}
            db.flush()
            message = "Connection is incompatible"
    before = row_counts(db)
    parsed = AgentExportFileSchema.model_validate(payload)
    importer = AgentImportService(db)
    with pytest.raises(MCPPortabilityError, match=message):
        importer.import_agent(parsed, fake_agent.app_id, conflict_mode=ConflictMode.OVERRIDE)
    assert row_counts(db) == before
    assert get_link(db, fake_agent.agent_id).allowed_tools == ALLOWED


@pytest.mark.parametrize("legacy", [False, True])
def test_full_app_round_trip_uses_destination_connection(db, fake_app, fake_ai_service, connection, legacy):
    fake_ai_service.description = "gpt-4o-mini"
    db.flush()
    exported = FullAppExportService(db).export_full_app(fake_app.app_id, fake_app.owner_id)
    payload = json.loads(exported.model_dump_json())
    if legacy:
        payload["metadata"]["export_version"] = "1.0.0"
        payload["agents"][0]["agent_mcp_refs"] = [{"mcp_name": connection.name}]
    result = FullAppImportService(db).import_full_app(
        AppExportFileSchema.model_validate(payload), fake_app.owner_id, new_name="Imported inventory App",
    )
    assert not result.total_errors
    copied_agent = db.scalars(select(Agent).where(Agent.app_id == result.app_id)).one()
    link = get_link(db, copied_agent.agent_id)
    assert link.config_id != connection.config_id
    assert link.mcp.app_id == result.app_id
    assert (link.tools_mode, link.allowed_tools) == (("all", None) if legacy else ("custom", ALLOWED))


@pytest.mark.parametrize("issue", ["selection", "omitted_policy", "omitted_refs"])
def test_full_app_rejects_invalid_mcp_dependencies_without_creating_app(db, fake_app, fake_agent, connection, issue):
    exported = FullAppExportService(db).export_full_app(fake_app.app_id, fake_app.owner_id)
    selection = None
    payload = exported.model_dump()
    if issue == "selection":
        selection = {"agent": [fake_agent.name], "ai_service": [fake_agent.ai_service.name]}
        message = "Connection not found"
    elif issue == "omitted_policy":
        payload["agents"][0]["agent_mcp_refs"] = [{"mcp_name": connection.name}]
        message = "Missing explicit tool policy"
    else:
        payload["agents"][0].pop("agent_mcp_refs")
        message = "missing agent_mcp_refs"
    parsed = AppExportFileSchema.model_validate(payload)
    before = row_counts(db)
    importer = FullAppImportService(db)
    with pytest.raises(MCPPortabilityError, match=message):
        importer.import_full_app(
            parsed, fake_app.owner_id, new_name="Incomplete copy", component_selection=selection,
        )
    assert row_counts(db) == before


@pytest.mark.parametrize("full_app", [False, True])
def test_mcp_import_failure_rolls_back_committed_dependencies(db, fake_app, fake_agent, connection, monkeypatch, full_app):
    original = MCPConfigImportService.import_mcp_config

    def fail_after_write(service, *args, **kwargs):
        original(service, *args, **kwargs)
        raise MCPPortabilityError("Cannot attach imported connection")

    monkeypatch.setattr(MCPConfigImportService, "import_mcp_config", fail_after_write)
    before = row_counts(db)
    if full_app:
        exported = FullAppExportService(db).export_full_app(fake_app.app_id, fake_app.owner_id)
        import_copy = partial(FullAppImportService(db).import_full_app, exported, fake_app.owner_id, new_name="Rolled back App")
    else:
        exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id)
        import_copy = partial(AgentImportService(db).import_agent, exported, fake_app.app_id, conflict_mode=ConflictMode.RENAME)
    with pytest.raises(MCPPortabilityError, match="Cannot attach imported connection"):
        import_copy()
    assert row_counts(db) == before
    assert get_link(db, fake_agent.agent_id).allowed_tools == ALLOWED