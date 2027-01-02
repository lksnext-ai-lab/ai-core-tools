"""A repository import that changes the repository of a silo turns "save files" off on it (FR-14)."""

import pytest
from models.agent import Agent
from models.repository import Repository
from schemas.export_schemas import (
    AppExportFileSchema,
    ExportMetadataSchema,
    ExportRepositorySchema,
    RepositoryExportFileSchema,
)
from schemas.import_schemas import ConflictMode
from services import repository_import_service
from services.full_app_export_service import FullAppExportService
from services.full_app_import_service import FullAppImportService
from services.repository_import_service import RepositoryImportService
from sqlalchemy import select

from tests.factories import SiloFactory

CHANGED = "the repository of the silo changed"


def _turned_off(silo, agent):
    return f"'Save files' was turned off for silo '{silo}' of agent '{agent}': {CHANGED}."


@pytest.fixture
def world(factories, fake_app, tmp_path, monkeypatch):
    """Silos ``old`` (with the repository ``kb``), ``new`` and ``other``, and agents that may save in them."""
    db = factories
    monkeypatch.setattr(repository_import_service, "REPO_BASE_FOLDER", str(tmp_path))
    silos = {name: SiloFactory(app=fake_app, name=name) for name in ("old", "new", "other")}
    db.flush()
    db.add(Repository(name="kb", app_id=fake_app.app_id, silo_id=silos["old"].silo_id, type="default"))
    agents = {}
    for name, saving in (
        ("writer", ("old", "new", "other")), ("reader", ()), ("newcomer", ("new",)),
    ):
        agent = Agent(name=name, app_id=fake_app.app_id, has_memory=False)
        agent.set_silo_ids([silo.silo_id for silo in silos.values()])
        for association, silo_name in zip(agent.silo_associations, silos, strict=True):
            association.can_save_files = silo_name in saving
        db.add(agent)
        agents[name] = agent
    db.commit()
    return type("World", (), {"db": db, "app": fake_app, "silos": silos, "agents": agents})


def _saving(world):
    """{agent name: names of the silos where it may save}."""
    world.db.expire_all()
    names = {silo.silo_id: name for name, silo in world.silos.items()}
    return {
        name: [names[a.silo_id] for a in agent.silo_associations if a.can_save_files]
        for name, agent in world.agents.items()
    }


def _import(world, name, silo_name, mode=ConflictMode.OVERRIDE):
    export = RepositoryExportFileSchema(
        metadata=ExportMetadataSchema(),
        repository=ExportRepositorySchema(name=name, type="default", silo_name=silo_name),
    )
    return RepositoryImportService(world.db).import_repository(export, world.app.app_id, mode)


BEFORE = {"writer": ["old", "new", "other"], "reader": [], "newcomer": ["new"]}


def test_moving_a_repository_turns_saving_off_on_the_old_and_the_new_silo(world):
    summary = _import(world, "kb", "new")

    assert _saving(world) == {"writer": ["other"], "reader": [], "newcomer": []}
    assert summary.warnings == [
        "Existing files preserved",
        _turned_off("old", "writer"), _turned_off("new", "writer"), _turned_off("new", "newcomer"),
    ]


def test_binding_a_new_repository_to_an_existing_silo_turns_saving_off(world):
    summary = _import(world, "second", "new", ConflictMode.FAIL)

    assert _saving(world) == {"writer": ["old", "other"], "reader": [], "newcomer": []}
    assert summary.warnings == [_turned_off("new", "writer"), _turned_off("new", "newcomer")]


def test_a_renamed_copy_of_a_repository_on_the_same_silo_turns_saving_off(world):
    summary = _import(world, "kb", "old", ConflictMode.RENAME)

    assert summary.created and _saving(world) == {"writer": ["new", "other"], "reader": [], "newcomer": ["new"]}
    assert summary.warnings == [_turned_off("old", "writer")]


@pytest.mark.parametrize("silo_name", ["old", None])
def test_a_repository_that_stays_on_its_silo_keeps_saving(world, silo_name):
    summary = _import(world, "kb", silo_name)

    assert _saving(world) == BEFORE
    assert summary.warnings == ["Existing files preserved"]


def test_a_full_app_import_leaves_the_source_alone_and_its_copy_without_saving(world, fake_user, fake_ai_service):
    db = world.db
    fake_ai_service.description = "gpt-4o-mini"
    for agent in world.agents.values():
        agent.service_id = fake_ai_service.service_id
    for silo in world.silos.values():
        silo.silo_type = "CUSTOM"
    db.commit()
    export = FullAppExportService(db).export_full_app(world.app.app_id, fake_user.user_id)
    export = AppExportFileSchema.model_validate_json(export.model_dump_json())
    assert [r.name for r in export.repositories] == ["kb"]

    summary = FullAppImportService(db).import_full_app(export, fake_user.user_id, new_name="copy of the app")

    assert (summary.components_imported["repositories"], summary.components_imported["agents"]) == (1, 3)
    assert len([w for w in summary.total_warnings if "the file had it on" in w]) == 4  # writer 3, newcomer 1
    assert not any(CHANGED in w for w in summary.total_warnings)  # no agent existed yet in the new App
    assert _saving(world) == BEFORE
    db.expire_all()
    copies = db.scalars(select(Agent).where(Agent.app_id == summary.app_id)).all()
    assert [len(agent.silo_associations) for agent in copies] == [3, 3, 3]
    assert not any(a.can_save_files for agent in copies for a in agent.silo_associations)
