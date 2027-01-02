"""Export and import of agents with several silos (FR-12, FR-14, FR-24, AC-22, AC-25, AC-49).

``data/*_single_silo.json`` were written by the exporter that only knew one silo per agent.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import event, func, select

from models.agent import Agent, AgentTool
from models.ai_service import AIService
from models.embedding_service import EmbeddingService
from models.ocr_agent import OCRAgent
from models.output_parser import OutputParser
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.silo import Silo
from schemas.export_schemas import AgentExportFileSchema, AppExportFileSchema
from schemas.import_schemas import ConflictMode
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from services.agent_silo_transfer import silo_entries
from services.full_app_export_service import FullAppExportService
from services.full_app_import_service import FullAppImportService
from services.output_parser_import_service import OutputParserImportService
from tests.factories import AppFactory, SiloFactory

DATA = Path(__file__).parent / "data"
SECRET = "north-secret-value"
REGION = [{"field": "region", "op": "$eq", "value": SECRET}]


def _silo(db, app, name, fields=None, embedding=None, repository=None):
    silo = SiloFactory(app=app, name=name)
    db.flush()
    silo.embedding_service_id = embedding.service_id if embedding else None
    if fields is not None:
        parser = OutputParser(name=f"{name} metadata", app_id=app.app_id,
                              fields=[{"name": n, "type": "str", "description": n} for n in fields])
        db.add(parser)
        db.flush()
        silo.metadata_definition_id = parser.parser_id
    if repository:
        db.add(Repository(name=f"{name} repository", app_id=app.app_id, silo_id=silo.silo_id, type=repository))
    db.flush()
    return silo


def _agent(db, app, service, name, silos=(), closed=(), cls=Agent, **fields):
    """An agent with ``silos`` attached in order; those in ``closed`` have "get files" off."""
    agent = cls(name=name, app_id=app.app_id, service_id=service.service_id, has_memory=False, **fields)
    agent.set_silo_ids([silo.silo_id for silo in silos])
    for association in agent.silo_associations:
        association.can_get_files = association.silo_id not in {silo.silo_id for silo in closed}
    db.add(agent)
    db.commit()
    return agent


def _attached(db, agent_id):
    """[(silo_id, can_get_files)] in order."""
    db.expire_all()
    return [(a.silo_id, a.can_get_files) for a in db.get(Agent, agent_id).silo_associations]


def _silo_count(db, app_id):
    return db.scalar(select(func.count()).select_from(Silo).where(Silo.app_id == app_id))


def _export(db, agent, **options):
    """The export as a client gets it: through JSON."""
    export = AgentExportService(db).export_agent(agent.agent_id, agent.app_id, **options)
    return AgentExportFileSchema.model_validate_json(export.model_dump_json())


def _import(db, export, app_id, mode=ConflictMode.RENAME, **options):
    summary = AgentImportService(db).import_agent(export, app_id, mode, **options)
    db.commit()
    return summary


@pytest.fixture
def world(factories, fake_app, fake_ai_service, fake_embedding_service):
    """``a`` and ``b`` belong to repositories and declare ``region``; ``plain`` declares nothing. ``foreign`` is of
    another App and ``temp`` is a conversation silo."""
    db = factories
    fake_ai_service.description = "gpt-4o-mini"
    fake_embedding_service.description = "text-embedding-3-small"
    other = AppFactory()
    silos = {
        "a": _silo(db, fake_app, "A", ["region"], fake_embedding_service, "default"),
        "b": _silo(db, fake_app, "B", ["region"], fake_embedding_service, "default"),
        "plain": _silo(db, fake_app, "plain"),
        "foreign": _silo(db, other, "foreign"),
        "temp": _silo(db, fake_app, "temp", repository=PLAYGROUND_MEDIA_REPO_TYPE),
    }
    db.commit()
    return type("World", (), {"db": db, "app": fake_app, "other": other, "ai": fake_ai_service, **silos})


# ==================== EXPORT ====================


def test_the_export_lists_every_silo_and_keeps_the_first_in_the_old_fields(world):
    agent = _agent(world.db, world.app, world.ai, "two", [world.b, world.a], closed=[world.a])

    export = _export(world.db, agent)

    assert export.agent.silo_names == ["B", "A"] and export.agent.silo_can_get_files == [True, False]
    assert [(s.name, s.silo.name) for s in export.silos] == [("B", "B"), ("A", "A")]
    assert [s.embedding_service.name for s in export.silos] == ["Test Embedding Service"] * 2
    assert [s.output_parser.name for s in export.silos] == ["B metadata", "A metadata"]
    assert export.agent.silo_name == "B" and export.silo == export.silos[0].silo
    assert export.silo_embedding_service == export.silos[0].embedding_service
    assert export.silo_output_parser == export.silos[0].output_parser
    assert export.warnings == [] and export.agent.has_fixed_filters is False


def test_without_bundled_silos_the_names_and_settings_are_still_exported(world):
    agent = _agent(world.db, world.app, world.ai, "two", [world.b, world.a], closed=[world.a])

    export = _export(world.db, agent, include_silo=False)

    assert export.silos == [] and export.silo is None
    assert export.agent.silo_names == ["B", "A"] and export.agent.silo_name == "B"
    summary = _import(world.db, export, world.app.app_id, selected_ai_service_id=world.ai.service_id)
    assert _attached(world.db, summary.component_id) == [(world.b.silo_id, True), (world.a.silo_id, False)]


def test_tool_agents_are_exported_without_silo_definitions(world):
    tool = _agent(world.db, world.app, world.ai, "helper", [world.a], is_tool=True, rag_fixed_filters=REGION)
    main = _agent(world.db, world.app, world.ai, "main", [world.b])
    world.db.add(AgentTool(agent_id=main.agent_id, tool_id=tool.agent_id))
    world.db.commit()

    export = _export(world.db, main)

    assert [t.silo_names for t in export.agent_tools] == [["A"]]
    assert [s.name for s in export.silos] == ["B"]
    assert len(export.warnings) == 1 and "Agent 'helper' has fixed filters" in export.warnings[0]
    summary = _import(world.db, export, world.app.app_id, selected_ai_service_id=world.ai.service_id)
    assert any("'helper" in w and "no access filter" in w for w in summary.warnings)


def test_a_silo_that_cannot_be_bundled_keeps_its_place(world):
    world.a.silo_type = None  # the silo export schema requires a type
    agent = _agent(world.db, world.app, world.ai, "two", [world.a, world.b])

    export = _export(world.db, agent)

    assert [(s.name, s.silo is not None) for s in export.silos] == [("A", False), ("B", True)]
    assert export.silo is None  # the old field never carries another silo as the first
    assert export.warnings == ["Silo 'A' could not be bundled; the file only references it by name."]


def test_fixed_filters_are_not_exported_and_both_sides_are_warned(world):
    agent = _agent(world.db, world.app, world.ai, "guarded", [world.a], rag_fixed_filters=REGION)

    export = _export(world.db, agent)

    assert export.agent.has_fixed_filters is True
    assert len(export.warnings) == 1 and "fixed filters" in export.warnings[0]
    assert SECRET not in export.model_dump_json()
    validation = AgentImportService(world.db).validate_import(export, world.app.app_id)
    preview = AgentImportService(world.db).preview_import(export, world.app.app_id)
    assert any("fixed filters" in w for w in validation.warnings)
    assert any("fixed filters" in w for w in preview.global_warnings)
    summary = _import(world.db, export, world.app.app_id, selected_ai_service_id=world.ai.service_id)
    assert any("no access filter" in w for w in summary.warnings)
    assert world.db.get(Agent, summary.component_id).rag_fixed_filters is None


def test_an_ocr_agent_exports_and_imports_without_silos(world):
    ocr = _agent(world.db, world.app, world.ai, "ocr", [world.a], cls=OCRAgent, vision_system_prompt="look")

    export = _export(world.db, ocr)

    assert export.agent.silo_name is None and export.agent.silo_names == [] and export.silos == []
    export.agent.silo_name = "A"  # an older export of an OCR agent that still had a silo
    summary = _import(world.db, export, world.app.app_id, selected_ai_service_id=world.ai.service_id,
                      selected_silo_id=world.a.silo_id)
    imported = world.db.get(Agent, summary.component_id)
    assert isinstance(imported, OCRAgent) and _attached(world.db, imported.agent_id) == []
    assert any("OCR agents have no silos" in w for w in summary.warnings)
    assert AgentImportService(world.db).preview_import(export, world.app.app_id).silos == []


# ==================== IMPORT OF BUNDLED SILOS ====================


def test_a_round_trip_into_another_app_creates_both_silos_in_order(world):
    db = world.db
    agent = _agent(db, world.app, world.ai, "two", [world.b, world.a], closed=[world.b])
    export = _export(db, agent)
    target = AppFactory()
    db.commit()

    summary = _import(db, export, target.app_id)

    attached = _attached(db, summary.component_id)
    silos = [db.get(Silo, silo_id) for silo_id, _ in attached]
    assert [(s.name, s.app_id) for s in silos] == [("B", target.app_id), ("A", target.app_id)]
    assert [can for _, can in attached] == [False, True]
    assert [s.metadata_definition.name for s in silos] == ["B metadata", "A metadata"]
    # The embedding service both silos share is created once.
    assert silos[0].embedding_service_id == silos[1].embedding_service_id
    assert db.scalar(select(func.count()).select_from(EmbeddingService)
                     .where(EmbeddingService.app_id == target.app_id)) == 1


def test_a_bundled_silo_whose_insert_fails_does_not_lose_the_others(world):
    db = world.db
    export = _export(db, _agent(db, world.app, world.ai, "two", [world.a, world.b]))
    export.silos[0].silo.type = "x" * 46  # longer than its column
    target = AppFactory()
    db.commit()

    def rows(model):
        return db.scalars(select(model).where(model.app_id == target.app_id)).all()

    summary = _import(db, export, target.app_id)

    assert "Failed to import bundled silo 'A': unexpected error" in summary.warnings
    [silo] = rows(Silo)
    assert silo.name == "B" and [i for i, _ in _attached(db, summary.component_id)] == [silo.silo_id]
    # The embedding service committed for "A" is used by "B", not created again.
    assert [s.service_id for s in rows(EmbeddingService)] == [silo.embedding_service_id]
    # The metadata definition of "A" was committed before its silo failed: it stays.
    assert sorted(p.name for p in rows(OutputParser)) == ["A metadata", "B metadata"]


def test_a_shared_metadata_definition_that_fails_leaves_the_silo_without_it(world, monkeypatch):
    db = world.db
    export = _export(db, _agent(db, world.app, world.ai, "one", [world.a]))
    target = AppFactory()
    db.commit()

    def failing(*args, **kwargs):
        raise ValueError("no")

    monkeypatch.setattr(OutputParserImportService, "import_output_parser", failing)

    summary = _import(db, export, target.app_id)

    [(silo_id, _)] = _attached(db, summary.component_id)
    assert db.get(Silo, silo_id).metadata_definition_id is None
    assert "Silo 'A' was imported without its metadata definition." in summary.warnings


# ==================== SELECTION OVER THE FILE ====================


def test_a_selection_is_used_instead_of_the_bundled_silo(world):
    db = world.db
    export = _export(db, _agent(db, world.app, world.ai, "two", [world.a, world.b]))
    before = _silo_count(db, world.app.app_id)

    summary = _import_here(world, export, silo_selection={0: world.plain.silo_id})

    first, second = [i for i, _ in _attached(db, summary.component_id)]
    assert first == world.plain.silo_id and db.get(Silo, second).name == "B two (1)"
    assert _silo_count(db, world.app.app_id) == before + 1  # "A" was not created


def test_selected_silo_id_is_ignored_with_a_warning_for_a_bundled_silo(world):
    db = world.db
    export = _export(db, _agent(db, world.app, world.ai, "one", [world.a]))

    summary = _import_here(world, export, selected_silo_id=world.plain.silo_id)

    [(silo_id, _)] = _attached(db, summary.component_id)
    assert db.get(Silo, silo_id).name == "A one (1)"
    assert "selected_silo_id was ignored for the first silo: the file bundles that silo." in summary.warnings


def test_silo_selection_goes_before_selected_silo_id(world):
    export = _names_export(world, world.a)

    summary = _import_here(
        world, export, selected_silo_id=world.b.silo_id, silo_selection={0: world.plain.silo_id}
    )

    assert [i for i, _ in _attached(world.db, summary.component_id)] == [world.plain.silo_id]
    assert "selected_silo_id was ignored for the first silo: silo_selection chooses it." in summary.warnings


# ==================== THE "GET FILES" SETTING ====================


def _override(world, export, existing, **options):
    export.agent.name = existing.name
    return _import_here(world, export, mode=ConflictMode.OVERRIDE, **options)


@pytest.mark.parametrize("settings", [None, [], [True]])
def test_a_setting_the_file_does_not_carry_keeps_the_stored_one(world, settings):
    db = world.db
    export = _names_export(world, world.a, world.b, world.plain)
    if settings is None:
        export = AgentExportFileSchema.model_validate(
            export.model_dump(mode="json", exclude={"agent": {"silo_can_get_files"}})
        )
    else:
        export.agent.silo_can_get_files = settings
    existing = _agent(db, world.app, world.ai, "kept", [world.b], closed=[world.b])

    summary = _override(world, export, existing)

    # "b" stays attached and keeps its setting; "a" and "plain" are new: on.
    assert _attached(db, existing.agent_id) == [
        (world.a.silo_id, True), (world.b.silo_id, False), (world.plain.silo_id, True),
    ]
    assert not any("turned on" in w for w in summary.warnings)


def test_a_file_that_turns_the_setting_on_is_obeyed_and_reported(world):
    db = world.db
    export = _names_export(world, world.a, world.b)
    existing = _agent(db, world.app, world.ai, "opened", [world.a], closed=[world.a])

    summary = _override(world, export, existing)

    assert _attached(db, existing.agent_id) == [(world.a.silo_id, True), (world.b.silo_id, True)]
    assert [w for w in summary.warnings if "turned on" in w] == [
        "'Get files' was turned on for silo 'A', as the file says."
    ]


@pytest.mark.parametrize("settings, expected", [
    ([False, True], False), ([True, False], False), ([False], False), ([True], True),
])
def test_an_explicit_off_wins_when_two_entries_are_one_silo(world, settings, expected):
    export = _names_export(world, world.a, world.b)
    export.agent.silo_can_get_files = settings

    summary = _import_here(world, export, silo_selection={0: world.plain.silo_id, 1: world.plain.silo_id})

    assert _attached(world.db, summary.component_id) == [(world.plain.silo_id, expected)]


# ==================== NAMES AND LISTS ====================


def test_names_are_resolved_with_one_query_and_the_missing_ones_reported_together(world):
    db = world.db
    export = _names_export(world, world.a, world.b, world.plain)
    export.agent.silo_names = ["gone", "B", "lost"]
    statements = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    connection = db.connection()
    event.listen(connection, "before_cursor_execute", listener)
    try:
        summary = _import_here(world, export)
    finally:
        event.remove(connection, "before_cursor_execute", listener)

    assert sum('"Silo".name IN' in s for s in statements) == 1
    assert not any('"Silo".name =' in s for s in statements)
    assert [w for w in summary.warnings if "not found" in w] == [
        "Silos 'gone', 'lost' not found. The agent was imported without them."
    ]


@pytest.mark.parametrize("change, message", [
    ({"silo_can_get_files": [True]}, "2 silos but 1 'get files' settings"),
    ({"silo_can_get_files": [True, True, True]}, "2 silos but 3 'get files' settings"),
    ({"silo_names": ["B", "A"]}, "do not match"),
    ({"silo_names": []}, "do not match"),
])
def test_inconsistent_lists_are_reported(world, change, message):
    export = _export(world.db, _agent(world.db, world.app, world.ai, "two", [world.a, world.b]))
    service = AgentImportService(world.db)
    assert not any(message in w for w in service.validate_import(export, world.app.app_id).warnings)
    for field, value in change.items():
        setattr(export.agent, field, value)

    assert any(message in w for w in service.validate_import(export, world.app.app_id).warnings)
    assert any(message in w for w in service.preview_import(export, world.app.app_id).global_warnings)
    summary = _import_here(world, export)
    assert any(message in w for w in summary.warnings)


# ==================== TOOL AGENTS ON OVERRIDE ====================


def _main_with_tool(world, tool_filters):
    db = world.db
    tool = _agent(db, world.app, world.ai, "helper", [world.a], is_tool=True, rag_fixed_filters=tool_filters)
    main = _agent(db, world.app, world.ai, "main", [world.b])
    db.add(AgentTool(agent_id=main.agent_id, tool_id=tool.agent_id))
    db.commit()
    return main, tool


def _linked(db, agent_id):
    db.expire_all()
    return [link.tool.name for link in db.query(AgentTool).filter(AgentTool.agent_id == agent_id)]


def test_an_override_that_swaps_a_filtered_tool_agent_for_a_copy_says_so(world):
    main, _ = _main_with_tool(world, REGION)
    export = _export(world.db, main)

    summary = _import_here(world, export, mode=ConflictMode.OVERRIDE)

    assert _linked(world.db, main.agent_id) == ["helper (1)"]
    assert (
        "Agent 'main' no longer uses agent 'helper', which has fixed filters. It now uses 'helper (1)', without "
        "them: set them there or link 'helper' again."
    ) in summary.warnings
    assert SECRET not in " ".join(summary.warnings)


@pytest.mark.parametrize("tool_filters, copies", [(None, True), (REGION, False)])
def test_no_warning_when_the_tool_link_loses_no_filter(world, tool_filters, copies):
    main, _ = _main_with_tool(world, tool_filters)
    export = _export(world.db, main)

    summary = _import_here(world, export, mode=ConflictMode.OVERRIDE, import_bundled_agent_tools=copies)

    assert _linked(world.db, main.agent_id) == ["helper (1)" if copies else "helper"]
    assert not any("no longer uses" in w for w in summary.warnings)


@pytest.mark.parametrize("in_file, warned", [(None, True), (False, False)])
def test_an_override_that_swaps_a_tool_agent_for_one_that_gets_files_says_so(world, in_file, warned):
    main, tool = _main_with_tool(world, None)
    tool.silo_associations[0].can_get_files = False
    world.db.commit()
    export = _export(world.db, main)
    bundled = export.agent_tools[0]
    getattr(bundled, "agent", bundled).silo_can_get_files = [] if in_file is None else [in_file]

    summary = _import_here(world, export, mode=ConflictMode.OVERRIDE)

    assert _linked(world.db, main.agent_id) == ["helper (1)"]
    message = (
        "Agent 'main' no longer uses agent 'helper'. It now uses 'helper (1)', which can get files from silo "
        f"'{world.a.name}', turned off in 'helper'."
    )
    assert (message in summary.warnings) is warned


# ==================== REJECTED OVERRIDE ====================


def test_a_rejected_override_names_the_silos_it_created(world):
    db = world.db
    export = _export(db, _agent(db, world.app, world.ai, "source", [world.plain, world.b]))
    existing = _agent(db, world.app, world.ai, "guarded", [world.a], rag_fixed_filters=REGION)

    summary = _override(world, export, existing)

    assert _attached(db, existing.agent_id) == []
    assert (
        "Silos created by this import stay in the app, not attached to the agent: "
        "'plain guarded', 'B guarded'."
    ) in summary.warnings
    names = db.scalars(select(Silo.name).where(Silo.app_id == world.app.app_id)).all()
    assert {"plain guarded", "B guarded"} <= set(names)


# ==================== WARNINGS BEFORE AN IMPORT ====================


def test_validate_and_preview_explain_both_modes_and_include_tool_agents(world):
    main, _ = _main_with_tool(world, REGION)
    main.rag_fixed_filters = REGION
    world.db.commit()
    export = _export(world.db, main)
    service = AgentImportService(world.db)

    def messages(app_id):
        validated = service.validate_import(export, app_id).warnings
        previewed = service.preview_import(export, app_id).global_warnings
        found = [[w for w in messages if "fixed filters" in w] for messages in (validated, previewed)]
        assert found[0] == found[1]
        return found[0]

    main_here, tool_here = messages(world.app.app_id)
    assert "Agent 'main'" in main_here and "Overriding the existing agent keeps the filters it has" in main_here
    assert "Agent 'helper'" in tool_here and "no access filter" in tool_here
    main_elsewhere, tool_elsewhere = messages(world.other.app_id)
    assert "no access filter" in main_elsewhere and "Overriding" not in main_elsewhere
    assert tool_elsewhere == tool_here


# ==================== RESOLUTION: SELECTION, NAME, MAP ====================


def _names_export(world, *silos, closed=()):
    agent = _agent(world.db, world.app, world.ai, "source", list(silos), closed=closed)
    return _export(world.db, agent, include_silo=False)


def _import_here(world, export, **options):
    return _import(world.db, export, world.app.app_id, selected_ai_service_id=world.ai.service_id, **options)


def test_a_missing_silo_is_reported_and_the_others_are_attached(world):
    export = _names_export(world, world.a, world.plain, world.b)
    export.agent.silo_names = ["A", "gone", "B"]

    summary = _import_here(world, export)

    assert [i for i, _ in _attached(world.db, summary.component_id)] == [world.a.silo_id, world.b.silo_id]
    assert "Silo 'gone' not found. The agent was imported without it." in summary.warnings
    validation = AgentImportService(world.db).validate_import(export, world.app.app_id)
    assert "Silo 'gone' not found. The agent will be imported without it." in validation.warnings


def test_the_selection_wins_over_the_name_and_keeps_the_position(world):
    export = _names_export(world, world.a, world.b, closed=[world.b])

    summary = _import_here(world, export, silo_selection={1: world.plain.silo_id})

    assert _attached(world.db, summary.component_id) == [(world.a.silo_id, True), (world.plain.silo_id, False)]


def test_selected_silo_id_still_chooses_the_first_silo(world):
    export = _names_export(world, world.a, world.b)

    summary = _import_here(world, export, selected_silo_id=world.plain.silo_id)
    assert [i for i, _ in _attached(world.db, summary.component_id)] == [world.plain.silo_id, world.b.silo_id]

    empty = _names_export(world)
    summary = _import_here(world, empty, selected_silo_id=world.plain.silo_id)
    assert [i for i, _ in _attached(world.db, summary.component_id)] == [world.plain.silo_id]


@pytest.mark.parametrize("which", ["foreign", "temp", "missing"])
@pytest.mark.parametrize("path", ["silo_selection", "selected_silo_id", "silo_id_map"])
def test_a_silo_outside_the_app_is_never_attached(world, which, path):
    silo_id = 999_999 if which == "missing" else getattr(world, which).silo_id
    export = _names_export(world, world.a, world.b)
    options = {
        "silo_selection": {"silo_selection": {0: silo_id}},
        "selected_silo_id": {"selected_silo_id": silo_id},
        "silo_id_map": {"silo_id_map": {"A": silo_id, "B": world.b.silo_id}},
    }[path]

    summary = _import_here(world, export, **options)

    assert [i for i, _ in _attached(world.db, summary.component_id)] == [world.b.silo_id]
    assert any("not found" in w for w in summary.warnings)


@pytest.mark.parametrize("which", ["foreign", "temp"])
def test_a_name_never_matches_a_silo_outside_the_app(world, which):
    export = _names_export(world, world.a)
    export.agent.silo_names = [which]

    summary = _import_here(world, export)

    assert _attached(world.db, summary.component_id) == []
    assert f"Silo '{which}' not found. The agent was imported without it." in summary.warnings
    assert AgentImportService(world.db).preview_import(export, world.app.app_id).silos[0].resolved_id is None


def test_the_name_to_id_map_replaces_the_lookup_by_name(world):
    export = _names_export(world, world.a, world.b)

    summary = _import_here(world, export, silo_id_map={"A": world.plain.silo_id})

    # "B" exists by name, but the App import did not create it.
    assert [i for i, _ in _attached(world.db, summary.component_id)] == [world.plain.silo_id]
    assert "Silo 'B' not found. The agent was imported without it." in summary.warnings


def test_entries_resolving_to_one_silo_attach_it_once_with_the_stricter_setting(world):
    export = _names_export(world, world.a, world.b, closed=[world.b])

    summary = _import_here(world, export, silo_selection={0: world.plain.silo_id, 1: world.plain.silo_id, 7: 1})

    assert _attached(world.db, summary.component_id) == [(world.plain.silo_id, False)]
    assert any("attached once" in w for w in summary.warnings)
    assert "There is no silo at position 7 in the file; that selection was ignored." in summary.warnings


# ==================== OVERRIDE ====================


def test_an_override_replaces_the_silos(world):
    db = world.db
    export = _names_export(world, world.b, world.a, closed=[world.a])
    existing = _agent(db, world.app, world.ai, "source-2", [world.plain])
    export.agent.name = existing.name

    _import_here(world, export, mode=ConflictMode.OVERRIDE)

    assert _attached(db, existing.agent_id) == [(world.b.silo_id, True), (world.a.silo_id, False)]


def test_an_override_keeps_the_fixed_filters_when_they_fit_and_locks_the_agent(world):
    db = world.db
    export = _names_export(world, world.a, world.b)
    existing = _agent(db, world.app, world.ai, "guarded", [world.a], rag_fixed_filters=REGION)
    export.agent.name = existing.name
    statements = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    connection = db.connection()
    event.listen(connection, "before_cursor_execute", listener)
    try:
        _import_here(world, export, mode=ConflictMode.OVERRIDE)
    finally:
        event.remove(connection, "before_cursor_execute", listener)

    assert _attached(db, existing.agent_id) == [(world.a.silo_id, True), (world.b.silo_id, True)]
    assert db.get(Agent, existing.agent_id).rag_fixed_filters == REGION
    lock = next(i for i, s in enumerate(statements) if "FOR NO KEY UPDATE" in s)
    writes = [s for s in statements[:lock] if s.startswith(("INSERT", "UPDATE", "DELETE")) and "agent_silos" in s]
    assert writes == []


def test_an_override_attaches_no_silo_when_the_fixed_filters_do_not_fit(world):
    db = world.db
    export = _names_export(world, world.b, world.plain)
    existing = _agent(db, world.app, world.ai, "guarded", [world.a], rag_fixed_filters=REGION)
    export.agent.name = existing.name
    export.agent.system_prompt = "imported"

    summary = _import_here(world, export, mode=ConflictMode.OVERRIDE)

    assert _attached(db, existing.agent_id) == []
    stored = db.get(Agent, existing.agent_id)
    assert (stored.rag_fixed_filters, stored.system_prompt) == (REGION, "imported")
    warning = next(w for w in summary.warnings if "not attached" in w)
    assert "silo 'plain' does not declare the field 'region'" in warning
    assert SECRET not in " ".join(summary.warnings)


def test_an_override_with_a_malformed_stored_filter_attaches_nothing_and_shows_no_value(world):
    db = world.db
    export = _names_export(world, world.b)
    existing = _agent(db, world.app, world.ai, "guarded", [world.a], rag_fixed_filters=[{"value": SECRET}])
    export.agent.name = existing.name

    summary = _import_here(world, export, mode=ConflictMode.OVERRIDE)

    assert _attached(db, existing.agent_id) == []
    assert SECRET not in " ".join(summary.warnings)
    assert any("stored fixed filters are not valid" in w for w in summary.warnings)


# ==================== PREVIEW ====================


def test_the_preview_describes_every_silo(world):
    export = _export(world.db, _agent(world.db, world.app, world.ai, "two", [world.b, world.a], closed=[world.a]))

    preview = AgentImportService(world.db).preview_import(export, world.app.app_id)

    assert [(s.index, s.name, s.bundled, s.resolved_id, s.can_get_files) for s in preview.silos] == [
        (0, "B", True, world.b.silo_id, True), (1, "A", True, world.a.silo_id, False),
    ]
    assert [(d.component_type.value, d.component_name, d.bundled, d.needs_api_key)
            for d in preview.silos[1].dependencies] == [
        ("embedding_service", "Test Embedding Service", True, True),
        ("output_parser", "A metadata", True, False),
    ]
    assert [d.depends_on_name for d in preview.dependencies if d.depends_on_type == "silo"] == ["B", "A"]
    assert [d.component_name for d in preview.silos[0].dependencies] == ["Test Embedding Service", "B metadata"]


# ==================== FILES OF BEFORE ====================


def _fixture(name, schema):
    return schema.model_validate(json.loads((DATA / name).read_text()))


def test_an_agent_file_of_before_imports_its_silo(world):
    export = _fixture("agent_export_single_silo.json", AgentExportFileSchema)
    assert "silo_names" not in (DATA / "agent_export_single_silo.json").read_text()

    preview = AgentImportService(world.db).preview_import(export, world.app.app_id)
    assert [(s.name, s.bundled, s.can_get_files) for s in preview.silos] == [("Handbook", True, None)]
    summary = _import(world.db, export, world.app.app_id)

    attached = _attached(world.db, summary.component_id)
    assert [(world.db.get(Silo, i).name, can) for i, can in attached] == [("Handbook", True)]


def test_a_full_app_file_of_before_imports_its_silo(world):
    export = _fixture("app_export_single_silo.json", AppExportFileSchema)
    assert "silo_names" not in (DATA / "app_export_single_silo.json").read_text()

    summary = FullAppImportService(world.db).import_full_app(export, world.app.owner_id, ConflictMode.RENAME)

    assert summary.total_errors == []
    agent = world.db.scalars(select(Agent).where(Agent.app_id == summary.app_id)).one()
    assert [(a.silo.name, a.can_get_files) for a in agent.silo_associations] == [("Handbook", True)]


# ==================== FULL APP ====================


def _full_export(db, app_id):
    export = FullAppExportService(db).export_full_app(app_id)
    return AppExportFileSchema.model_validate_json(export.model_dump_json())


@pytest.fixture
def source_app(factories, fake_user):
    """An App with an agent over two repository silos, in the order Second, First."""
    db = factories
    app = AppFactory(owner=fake_user)
    db.flush()
    service = AIService(name="LLM", app_id=app.app_id, provider="OpenAI", description="gpt-4o-mini")
    embedding = EmbeddingService(name="Embeddings", app_id=app.app_id, provider="OpenAI", description="small")
    db.add_all([service, embedding])
    db.flush()
    first = _silo(db, app, "First", ["region"], embedding, "default")
    second = _silo(db, app, "Second", None, embedding, "default")
    _agent(db, app, service, "assistant", [second, first], closed=[first], rag_fixed_filters=None)
    return app


def _imported_agent(db, app_id):
    db.expire_all()
    return db.scalars(select(Agent).where(Agent.app_id == app_id)).one()


def test_a_full_app_round_trip_keeps_both_silos(factories, source_app, fake_user):
    db = factories
    export = _full_export(db, source_app.app_id)
    assert [(a.silo_names, a.silo_can_get_files) for a in export.agents] == [(["Second", "First"], [True, False])]
    service = FullAppImportService(db)
    preview = service.preview_import(export, fake_user.user_id)
    assert [(d.depends_on_name, d.bundled) for d in preview.dependencies
            if d.source_type == "agent" and d.depends_on_type == "silo"] == [("Second", True), ("First", True)]

    summary = service.import_full_app(export, fake_user.user_id, ConflictMode.RENAME)

    assert summary.total_errors == []
    agent = _imported_agent(db, summary.app_id)
    assert [(a.silo.name, a.silo.app_id, a.can_get_files) for a in agent.silo_associations] == [
        ("Second", summary.app_id, True), ("First", summary.app_id, False),
    ]


def test_a_full_app_import_reports_a_silo_that_was_left_out(factories, source_app, fake_user):
    db = factories
    export = _full_export(db, source_app.app_id)
    selection = {"ai_service": ["LLM"], "embedding_service": ["Embeddings"], "silo": ["First"], "agent": ["assistant"]}

    summary = FullAppImportService(db).import_full_app(
        export, fake_user.user_id, ConflictMode.RENAME, component_selection=selection,
    )

    assert [a.silo.name for a in _imported_agent(db, summary.app_id).silo_associations] == ["First"]
    assert "Silo 'Second' not found. The agent was imported without it." in summary.total_warnings


def test_a_full_app_import_follows_a_renamed_silo_and_warns_about_equal_names(factories, source_app, fake_user):
    db = factories
    export = _full_export(db, source_app.app_id)
    # Two silos of one name: the import renames the second and the map points at it.
    names = {"Second": "First"}
    for silo in export.silos:
        silo.name = names.get(silo.name, silo.name)
    export.agents[0].silo_names = ["First"]
    export.repositories = []

    summary = FullAppImportService(db).import_full_app(export, fake_user.user_id, ConflictMode.RENAME)

    attached = [a.silo.name for a in _imported_agent(db, summary.app_id).silo_associations]
    assert len(attached) == 1 and attached[0].startswith("First (imported")
    assert "Several silos in the file are named 'First': check the silos of agent 'assistant'." in (
        summary.total_warnings
    )


def test_a_full_app_export_warns_about_fixed_filters(factories, source_app, fake_user):
    db = factories
    agent = db.scalars(select(Agent).where(Agent.app_id == source_app.app_id)).one()
    agent.rag_fixed_filters = REGION
    db.commit()

    export = _full_export(db, source_app.app_id)
    service = FullAppImportService(db)

    assert len(export.warnings) == 1 and "Agent 'assistant' has fixed filters" in export.warnings[0]
    assert SECRET not in export.model_dump_json()
    preview = service.preview_import(export, fake_user.user_id)
    assert any("fixed filters" in w for w in preview.global_warnings)
    summary = service.import_full_app(export, fake_user.user_id, ConflictMode.RENAME)
    assert any("fixed filters" in w and "no access filter" in w for w in summary.total_warnings)


@pytest.mark.parametrize("failing_first", [True, False])
def test_a_silo_that_fails_in_a_full_app_import_loses_only_itself(factories, source_app, fake_user, failing_first):
    db = factories
    export = _full_export(db, source_app.app_id)
    export.silos.sort(key=lambda silo: silo.name == "Second", reverse=failing_first)
    assert [silo.name for silo in export.silos][0 if failing_first else 1] == "Second"
    next(silo for silo in export.silos if silo.name == "Second").type = "x" * 46  # longer than its column
    export.repositories = [r for r in export.repositories if r.silo_name == "First"]

    summary = FullAppImportService(db).import_full_app(export, fake_user.user_id, ConflictMode.RENAME)

    assert summary.total_errors == ["silos: 'Second': unexpected error"]
    assert (summary.components_imported["silos"], summary.components_skipped["silos"]) == (1, 1)
    agent = _imported_agent(db, summary.app_id)
    assert [(a.silo.name, a.can_get_files) for a in agent.silo_associations] == [("First", False)]
    [repository] = db.scalars(select(Repository).where(Repository.app_id == summary.app_id)).all()
    assert repository.silo_id == agent.silo_associations[0].silo_id


def test_a_first_silo_that_fails_does_not_undo_the_new_app(factories, source_app, fake_user):
    db = factories
    export = _full_export(db, source_app.app_id)
    export.ai_services = export.embedding_services = export.output_parsers = []
    export.repositories = export.agents = []
    export.silos.sort(key=lambda silo: silo.name == "Second", reverse=True)
    for silo in export.silos:
        silo.embedding_service_name = silo.metadata_definition_name = None
    export.silos[0].type = "x" * 46

    summary = FullAppImportService(db).import_full_app(export, fake_user.user_id, ConflictMode.RENAME)

    assert len(summary.total_errors) == 1
    db.expire_all()
    assert db.scalars(select(Silo.name).where(Silo.app_id == summary.app_id)).all() == ["First"]


def test_an_agent_that_fails_in_a_full_app_import_is_rolled_back_alone(factories, source_app, fake_user, monkeypatch):
    db = factories
    export = _full_export(db, source_app.app_id)
    export.agents = [export.agents[0].model_copy(update={"name": "bad"}), export.agents[0]]
    original = AgentImportService._update_agent_mcps

    def failing(self, agent_id, *args):
        if self.session.get(Agent, agent_id).name == "bad":
            self.session.add(Silo(name="broken", app_id=-1))
            self.session.flush()  # a real database error, after the agent was written
        return original(self, agent_id, *args)

    monkeypatch.setattr(AgentImportService, "_update_agent_mcps", failing)

    summary = FullAppImportService(db).import_full_app(export, fake_user.user_id, ConflictMode.RENAME)

    assert "Agent 'bad' import failed: unexpected error" in summary.total_warnings
    assert _imported_agent(db, summary.app_id).name == "assistant"


# ==================== API ====================


@pytest.fixture
def api(client, world, owner_headers):
    world.db.commit()

    class Api:
        base = f"/internal/apps/{world.app.app_id}/agents"

        def send(self, action, export, headers=None, **params):
            return client.post(
                f"{self.base}/{action}", headers=headers or owner_headers, params=params,
                files={"file": ("agent.json", export.model_dump_json(), "application/json")},
            )

        def export(self, agent_id):
            return client.post(f"{self.base}/{agent_id}/export", headers=owner_headers)

    return Api()


def test_the_api_exports_previews_and_imports_with_a_selection(world, api):
    agent = _agent(world.db, world.app, world.ai, "two", [world.a, world.b], closed=[world.b])
    exported = api.export(agent.agent_id)
    assert exported.status_code == 200, exported.text
    export = AgentExportFileSchema.model_validate(exported.json())
    assert exported.json()["agent"]["silo_names"] == ["A", "B"] and len(exported.json()["silos"]) == 2

    preview = api.send("preview-import", export)
    assert preview.status_code == 200, preview.text
    assert [(s["index"], s["resolved_id"]) for s in preview.json()["silos"]] == [
        (0, world.a.silo_id), (1, world.b.silo_id),
    ]

    response = api.send(
        "import", export, conflict_mode="rename", import_bundled_silo=False,
        selected_ai_service_id=world.ai.service_id,
        silo_selection=[f"0:{world.plain.silo_id}", f"1:{world.foreign.silo_id}"],
    )
    assert response.status_code == 201, response.text
    summary = response.json()["summary"]
    assert _attached(world.db, summary["component_id"]) == [(world.plain.silo_id, True)]
    assert any(f"Selected silo {world.foreign.silo_id} not found" in w for w in summary["warnings"])


@pytest.mark.parametrize("values", [
    ["0"], ["a:1"], ["0:0"], ["-1:2"], ["0:99999999999"], ["0:2147483648"], ["0:1 "], ["0:1", "0:2"],
])
def test_the_api_rejects_a_malformed_selection(world, api, values):
    export = _names_export(world, world.a)
    before = world.db.scalar(select(func.count()).select_from(Agent))

    response = api.send("import", export, conflict_mode="rename", silo_selection=values,
                        selected_ai_service_id=world.ai.service_id)

    assert response.status_code == 400, response.text
    assert response.json()["detail"].startswith("silo_selection must be")
    assert world.db.scalar(select(func.count()).select_from(Agent)) == before


def test_the_api_rejects_too_many_silos_in_a_file(world, api):
    export = _names_export(world, world.a)
    export.agent.silo_names = [f"s{i}" for i in range(101)]  # assignment skips the schema

    response = api.send("import", export, conflict_mode="rename", selected_ai_service_id=world.ai.service_id)

    assert response.status_code == 400 and "at most 100" in response.text


# ==================== "SAVE FILES" (FR-14, AC-25) ====================


def _save_on(db, agent, *silos):
    wanted = {silo.silo_id for silo in silos}
    for association in agent.silo_associations:
        association.can_save_files = association.silo_id in wanted
    db.commit()
    return agent


def _saving(db, agent_id):
    """{silo_id: can_save_files}."""
    db.expire_all()
    return {a.silo_id: a.can_save_files for a in db.get(Agent, agent_id).silo_associations}


def _save_warnings(warnings):
    return [w for w in warnings if "'Save files'" in w]


def _file_had_it_on(silo, agent):
    return (
        f"'Save files' is off for silo '{silo}' of agent '{agent}': the file had it on, and an import always turns it "
        f"off. Turn it on in the agent form if the agent needs it."
    )


def _turned_off(silo, agent):
    return f"'Save files' was turned off for silo '{silo}' of agent '{agent}': an import always turns it off."


def test_the_export_carries_saving_next_to_each_silo(world):
    db = world.db
    agent = _save_on(db, _agent(db, world.app, world.ai, "two", [world.b, world.a]), world.a)

    for options in ({}, {"include_silo": False}):
        export = _export(db, agent, **options)
        assert export.agent.silo_names == ["B", "A"] and export.agent.silo_can_save_files == [False, True]


@pytest.mark.parametrize("include_silo", [True, False])
def test_an_import_leaves_saving_off_and_names_the_silos_that_had_it_on(world, include_silo):
    db = world.db
    agent = _agent(db, world.app, world.ai, "saver", [world.a, world.b])
    export = _export(db, _save_on(db, agent, world.b), include_silo=include_silo)

    summary = _import_here(world, export)

    assert list(_saving(db, summary.component_id).values()) == [False, False]
    assert _save_warnings(summary.warnings) == [_file_had_it_on("B", "saver (1)")]
    assert _saving(db, agent.agent_id) == {world.a.silo_id: False, world.b.silo_id: True}  # the source keeps it


def test_an_override_turns_saving_off_on_a_silo_that_stays_attached(world):
    """One warning for each silo the file had on, and one for each silo where the agent loses it."""
    db = world.db
    source = _agent(db, world.app, world.ai, "source", [world.a, world.b, world.plain])
    export = _export(db, _save_on(db, source, world.a, world.plain), include_silo=False)
    existing = _agent(db, world.app, world.ai, "target", [world.a, world.b])
    _save_on(db, existing, world.a, world.b)

    summary = _override(world, export, existing)

    silo_ids = [world.a.silo_id, world.b.silo_id, world.plain.silo_id]
    assert _saving(db, existing.agent_id) == dict.fromkeys(silo_ids, False)
    assert _save_warnings(summary.warnings) == [
        _file_had_it_on("A", "target"), _file_had_it_on("plain", "target"),
        _turned_off("A", "target"), _turned_off("B", "target"),
    ]


def test_an_override_with_a_selection_names_the_silo_that_lost_saving(world):
    """The file had it on under another name than the silo chosen for it, which had it on too."""
    db = world.db
    export = _names_export(world, world.b)
    export.agent.silo_can_save_files = [True]
    existing = _save_on(db, _agent(db, world.app, world.ai, "target", [world.a]), world.a)

    summary = _override(world, export, existing, silo_selection={0: world.a.silo_id})

    assert _saving(db, existing.agent_id) == {world.a.silo_id: False}
    assert _save_warnings(summary.warnings) == [_file_had_it_on("B", "target"), _turned_off("A", "target")]


def test_an_override_with_a_file_of_before_turns_saving_off(world):
    db = world.db
    export = _names_export(world, world.a)
    export = AgentExportFileSchema.model_validate(
        export.model_dump(mode="json", exclude={"agent": {"silo_can_save_files", "silo_can_get_files"}})
    )
    existing = _save_on(db, _agent(db, world.app, world.ai, "target", [world.a]), world.a)

    summary = _override(world, export, existing)

    assert _saving(db, existing.agent_id) == {world.a.silo_id: False}
    assert _save_warnings(summary.warnings) == [_turned_off("A", "target")]


def test_a_silo_that_had_saving_on_is_reported_even_if_it_is_not_attached(world):
    export = _names_export(world, world.a)
    export.agent.silo_names = ["gone"]
    export.agent.silo_can_save_files = [True]

    summary = _import_here(world, export)

    assert _saving(world.db, summary.component_id) == {}
    assert _save_warnings(summary.warnings) == [_file_had_it_on("gone", summary.component_name)]


def test_a_selected_silo_does_not_get_saving_from_the_file(world):
    export = _names_export(world, world.a, world.b)
    export.agent.silo_can_save_files = [True, True]

    summary = _import_here(world, export, silo_selection={0: world.plain.silo_id, 1: world.plain.silo_id})

    assert _saving(world.db, summary.component_id) == {world.plain.silo_id: False}
    assert len(_save_warnings(summary.warnings)) == 2


def test_a_tool_agent_of_the_file_is_imported_with_saving_off(world):
    db = world.db
    tool = _save_on(db, _agent(db, world.app, world.ai, "helper", [world.a], is_tool=True), world.a)
    main = _agent(db, world.app, world.ai, "main", [world.b])
    db.add(AgentTool(agent_id=main.agent_id, tool_id=tool.agent_id))
    db.commit()

    summary = _import_here(world, _export(db, main))

    copy = db.scalars(
        select(Agent).join(AgentTool, AgentTool.tool_id == Agent.agent_id)
        .where(AgentTool.agent_id == summary.component_id)
    ).one()
    assert copy.agent_id != tool.agent_id and list(_saving(db, copy.agent_id).values()) == [False]
    assert _save_warnings(summary.warnings) == [_file_had_it_on("A", copy.name)]


def test_files_of_before_say_nothing_about_saving(world):
    schema = _fixture("agent_export_single_silo.json", AgentExportFileSchema)

    assert schema.agent.silo_can_save_files == []
    assert [entry.can_save_files for entry in silo_entries(schema)] == [False]


def test_a_full_app_import_leaves_saving_off_and_says_so(factories, source_app, fake_user):
    db = factories
    source = db.scalars(select(Agent).where(Agent.app_id == source_app.app_id)).one()
    source.silo_associations[1].can_save_files = True
    db.commit()
    name = source.silo_associations[1].silo.name

    summary = FullAppImportService(db).import_full_app(
        _full_export(db, source_app.app_id), fake_user.user_id, new_name="copy of the app"
    )

    imported = _imported_agent(db, summary.app_id)
    assert list(_saving(db, imported.agent_id).values()) == [False, False]
    assert _save_warnings(summary.total_warnings) == [_file_had_it_on(name, imported.name)]
