import json
from functools import partial

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from models.agent import Agent, AgentMCP, AgentMCPToolProfile, AgentTool
from models.ai_service import AIService
from models.app import App
from models.mcp_config import MCPConfig, MCPToolProfile
from repositories.agent_repository import AgentRepository
from schemas.export_schemas import AgentExportFileSchema, AppExportFileSchema, MCPConfigExportFileSchema
from schemas.import_schemas import ConflictMode
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from services.full_app_export_service import FullAppExportService
from services.full_app_import_service import FullAppImportService
from services.mcp_config_export_service import MCPConfigExportService
from services.mcp_config_import_service import MCPConfigImportService
from services.mcp_policy_portability import MCPPortabilityError
from tools.mcp_tool_policy import policy_from_association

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
    tables = (App, AIService, MCPConfig, Agent, AgentMCP, MCPToolProfile, AgentMCPToolProfile)
    return tuple(db.scalar(select(func.count()).select_from(model)) for model in tables)


@pytest.fixture
def profiled_connection(db, fake_agent, connection, monkeypatch):
    def unexpected_discovery(*args, **kwargs):
        pytest.fail("Portability must not discover or invoke remote tools")

    monkeypatch.setattr("services.mcp_config_service._new_mcp_client", unexpected_discovery)
    fake_agent.ai_service.description = "gpt-4o-mini"
    connection.config = {
        **connection.config,
        "warehouse": {**connection.config["warehouse"], "headers": {"Authorization": "Bearer export-test-secret"}},
    }
    profiles = [
        MCPToolProfile(config_id=connection.config_id, name="Read only", tools=ALLOWED),
        MCPToolProfile(config_id=connection.config_id, name="Store", tools=[*ALLOWED, {"server": "retail", "tool": "Read.Stock"}]),
        MCPToolProfile(config_id=connection.config_id, name="Retail", tools=[{"server": "retail", "tool": "Read.Stock"}]),
        MCPToolProfile(config_id=connection.config_id, name="Unassigned", tools=[{"server": "warehouse", "tool": "Write.Stock"}]),
    ]
    link = get_link(db, fake_agent.agent_id)
    link.tools_mode, link.allowed_tools = "profiles", None
    db.add_all(profiles)
    db.flush()
    AgentRepository.replace_mcp_profile_ids(db, fake_agent.agent_id, connection.config_id, [p.profile_id for p in profiles[:3]])
    db.flush()
    return connection


@pytest.mark.parametrize(("mode", "tools"), [("custom", ALLOWED), ("all", None)])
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
        AgentMCP(agent_id=child.agent_id, config_id=connection.config_id, tools_mode="all"),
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
    assert (child_link.tools_mode, child_link.allowed_tools) == ("all", None)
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


def test_old_policy_file_cannot_override_profile_link(db, fake_agent, connection):
    exporter = AgentExportService(db)
    previous_export = exporter.export_agent(fake_agent.agent_id, fake_agent.app_id, include_mcp_configs=False)
    link = get_link(db, fake_agent.agent_id)
    link.tools_mode, link.allowed_tools = "profiles", None
    db.flush()

    importer = AgentImportService(db)
    with pytest.raises(MCPPortabilityError, match="cannot override"):
        importer.import_agent(previous_export, fake_agent.app_id, conflict_mode=ConflictMode.OVERRIDE)
    assert "profiles" == get_link(db, fake_agent.agent_id).tools_mode


@pytest.mark.parametrize("copy_kind", ["bundled_agent", "unbundled_agent", "app"])
@pytest.mark.parametrize("selection", ["overlapping", "single_profile"])
def test_profile_round_trip_preserves_effective_permissions(db, fake_agent, profiled_connection, copy_kind, selection):
    connection = profiled_connection
    ids = AgentRepository.get_mcp_profile_ids(db, fake_agent.agent_id)[connection.config_id]
    if selection != "overlapping":
        ids = ids[-1:]
        AgentRepository.replace_mcp_profile_ids(db, fake_agent.agent_id, connection.config_id, ids)
    if copy_kind == "app":
        exported = FullAppExportService(db).export_full_app(fake_agent.app_id, fake_agent.app.owner_id)
        payload = exported.model_dump_json()
        result = FullAppImportService(db).import_full_app(
            AppExportFileSchema.model_validate_json(payload), fake_agent.app.owner_id, new_name="Profiled App copy",
        )
        agent = db.scalars(select(Agent).where(Agent.app_id == result.app_id)).one()
    else:
        exported = AgentExportService(db).export_agent(
            fake_agent.agent_id, fake_agent.app_id, include_mcp_configs=copy_kind == "bundled_agent",
        )
        payload = exported.model_dump_json()
        result = AgentImportService(db).import_agent(
            AgentExportFileSchema.model_validate_json(payload), fake_agent.app_id, ConflictMode.RENAME,
            selected_ai_service_id=fake_agent.service_id,
        )
        agent = db.get(Agent, result.component_id)

    assert "1.2.0" == exported.metadata.export_version
    assert "export-test-secret" not in payload
    link = get_link(db, agent.agent_id)
    assert (link.tools_mode, link.allowed_tools) == ("profiles", None)
    copied_ids = AgentRepository.get_mcp_profile_ids(db, agent.agent_id).get(link.config_id, [])
    assert len(copied_ids) == len(ids)
    if copy_kind == "unbundled_agent":
        assert link.config_id == connection.config_id
        assert copied_ids == ids
    else:
        assert link.config_id != connection.config_id
        assert not set(copied_ids).intersection(ids)
        assert link.mcp.app_id == agent.app_id
    tools = AgentRepository.get_mcp_profile_tools(db, agent.app_id, agent.agent_id, link.config_id)
    policy = policy_from_association(link, profile_tools=tools)
    expected = {("warehouse", "Read.Stock"), ("retail", "Read.Stock")} if selection == "overlapping" else {("retail", "Read.Stock")}
    assert policy.allowed == expected
    assert not policy.permits("warehouse", "Write.Stock")


@pytest.mark.parametrize("issue", ["other_connection", "different_tools", "wrong_version", "missing_refs"])
def test_unbundled_profile_copy_rejects_unusable_links_atomically(db, fake_agent, profiled_connection, issue):
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id, include_mcp_configs=False)
    payload = exported.model_dump()
    profile_id = AgentRepository.get_mcp_profile_ids(db, fake_agent.agent_id)[profiled_connection.config_id][0]
    profile = db.get(MCPToolProfile, profile_id)
    message = "unavailable or incompatible"
    if issue == "other_connection":
        other = MCPConfig(app_id=fake_agent.app_id, name="Other inventory", config=profiled_connection.config)
        db.add(other)
        db.flush()
        db.add(MCPToolProfile(config_id=other.config_id, name=profile.name, tools=profile.tools))
        profile.name = "Moved to a different name"
    elif issue == "different_tools":
        profile.tools = [{"server": "warehouse", "tool": "Write.Stock"}]
    elif issue == "wrong_version":
        payload["metadata"]["export_version"] = "1.1.0"
        message = "require export version"
    else:
        payload["agent"]["agent_mcp_refs"][0].pop("profile_refs")
        message = "requires explicit profile_refs"
    before = row_counts(db)
    parsed = AgentExportFileSchema.model_validate(payload)
    importer = AgentImportService(db)
    with pytest.raises(MCPPortabilityError, match=message):
        importer.import_agent(parsed, fake_agent.app_id, ConflictMode.RENAME)
    assert row_counts(db) == before


def test_connection_override_reuses_exact_profiles_and_rejects_conflicts(db, fake_agent, profiled_connection):
    exported = MCPConfigExportService(db).export_mcp_config(profiled_connection.config_id, fake_agent.app_id)
    payload = exported.model_dump()
    for definition in payload["mcp_config"]["tool_profiles"]:
        definition["tools"].reverse()
    importer = MCPConfigImportService(db)
    before = row_counts(db)
    importer.import_mcp_config(MCPConfigExportFileSchema.model_validate(payload), fake_agent.app_id, ConflictMode.OVERRIDE)
    assert row_counts(db) == before
    payload["mcp_config"]["description"] = "Should not be written"
    payload["mcp_config"]["tool_profiles"][0]["tools"] = [{"server": "warehouse", "tool": "Write.Stock"}]
    parsed = MCPConfigExportFileSchema.model_validate(payload)
    with pytest.raises(MCPPortabilityError, match="Conflicting MCP profile"):
        importer.import_mcp_config(parsed, fake_agent.app_id, ConflictMode.OVERRIDE)
    assert row_counts(db) == before
    assert profiled_connection.description != "Should not be written"


@pytest.mark.parametrize("issue", ["duplicate_definition", "changed_definition"])
def test_full_app_rejects_conflicting_profile_bundle_atomically(db, fake_app, profiled_connection, issue):
    exported = FullAppExportService(db).export_full_app(fake_app.app_id, fake_app.owner_id)
    payload = exported.model_dump()
    definitions = payload["mcp_configs"][0]["tool_profiles"]
    if issue == "duplicate_definition":
        definitions.append({**definitions[0], "tools": [{"server": "warehouse", "tool": "Write.Stock"}]})
        message = "duplicate MCP profile name"
    else:
        definitions[0]["tools"] = [{"server": "warehouse", "tool": "Write.Stock"}]
        message = "unavailable or incompatible"
    parsed = AppExportFileSchema.model_validate(payload)
    importer = FullAppImportService(db)
    before = row_counts(db)
    with pytest.raises(MCPPortabilityError, match=message):
        importer.import_full_app(parsed, fake_app.owner_id, new_name="Invalid profiled App")
    assert row_counts(db) == before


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
def test_mcp_import_failure_rolls_back_committed_dependencies(db, fake_app, fake_agent, profiled_connection, monkeypatch, full_app):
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
    assert "profiles" == get_link(db, fake_agent.agent_id).tools_mode

@pytest.mark.parametrize("issue", ["empty_custom", "no_profiles", "empty_profile_definition"])
def test_import_rejects_links_and_profiles_that_grant_no_tools(db, fake_agent, profiled_connection, issue):
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id)
    payload = exported.model_dump()
    ref = payload["agent"]["agent_mcp_refs"][0]
    if issue == "empty_custom":
        ref.update(tools_mode="custom", allowed_tools=[], profile_refs=None)
        message = "Custom mode requires at least one tool"
    elif issue == "no_profiles":
        ref["profile_refs"] = []
        message = "Profiles mode requires at least one profile"
    else:
        payload["mcp_configs"][0]["tool_profiles"][0]["tools"] = []
        message = "has no tools"
    before = row_counts(db)
    parsed = AgentExportFileSchema.model_validate(payload)
    with pytest.raises(MCPPortabilityError, match=message):
        AgentImportService(db).import_agent(parsed, fake_agent.app_id, conflict_mode=ConflictMode.RENAME)
    assert row_counts(db) == before


def test_import_omits_a_legacy_none_link(db, fake_agent, connection):
    # Simulate a database written before mcptp003 restricted tools_mode.
    db.execute(text("ALTER TABLE agent_mcps DROP CONSTRAINT ck_agent_mcps_tools_mode"))
    link = get_link(db, fake_agent.agent_id)
    link.tools_mode, link.allowed_tools = "none", None
    db.flush()
    exported = AgentExportService(db).export_agent(fake_agent.agent_id, fake_agent.app_id, include_ai_service=False)
    assert exported.agent.agent_mcp_refs[0].tools_mode == "none"
    parsed = AgentExportFileSchema.model_validate_json(exported.model_dump_json())
    result = AgentImportService(db).import_agent(
        parsed, fake_agent.app_id, conflict_mode=ConflictMode.RENAME, new_name="Copied agent",
        selected_ai_service_id=fake_agent.service_id,
    )
    assert db.scalars(select(AgentMCP).where(AgentMCP.agent_id == result.component_id)).all() == []
