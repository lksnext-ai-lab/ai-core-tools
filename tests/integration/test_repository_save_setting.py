"""Deleting the repository of a silo turns "save files" off on that silo (FR-14).

Same committed rows, real PGVector store and guarded storage as test_repository_deleted_content.py.
"""

import logging

import pytest
from models.agent import Agent, AgentSilo
from models.repository import Repository
from models.silo import Silo, SiloType
from repositories.repository_repository import RepositoryRepository
from services import repository_service
from sqlalchemy import select

from tests.integration.test_repository_deleted_content import (  # noqa: F401
    db_repos,
    delete_repository,
    live,
)


@pytest.fixture
def attach(live):  # noqa: F811
    """Create an agent with the silo of ``live`` attached; returns its id."""
    created = []

    def _attach(can_save_files):
        agent = Agent(name=f"agent {len(created)}", app_id=live.ids.app, has_memory=False)
        agent.set_silo_ids([live.silo_id])
        agent.silo_associations[0].can_save_files = can_save_files
        live.db.add(agent)
        live.db.commit()
        created.append(agent.agent_id)
        return agent.agent_id

    yield _attach
    live.db.rollback()
    for agent_id in created:
        if agent := live.db.get(Agent, agent_id):
            live.db.delete(agent)
    live.db.commit()


@pytest.fixture
def log(caplog):
    """The lines about "save files" (the project logger does not propagate to the root one)."""
    repository_service.logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO)
    yield lambda: [r.getMessage() for r in caplog.records if "'save files'" in r.getMessage()]
    repository_service.logger.removeHandler(caplog.handler)


def _saving(live):  # noqa: F811
    live.db.expire_all()
    query = select(AgentSilo.agent_id, AgentSilo.can_save_files).where(AgentSilo.silo_id == live.silo_id)
    return dict(live.db.execute(query).tuples().all())


def test_a_silo_that_stays_after_its_repository_loses_saving(live, attach, log):  # noqa: F811
    """The silo is kept because it is not only the repository's own; its next repository starts without."""
    live.db.get(Silo, live.silo_id).silo_type = SiloType.CUSTOM.value
    live.db.commit()
    on, off = attach(True), attach(False)
    live.allow_repository_delete()

    delete_repository(live)

    assert _saving(live) == {on: False, off: False}
    line = (
        f"Turned off 'save files' on 1 agent attachment(s) of silo {live.silo_id}: "
        f"repository {live.own_id} was deleted"
    )
    assert log() == [line]


def test_deleting_one_of_two_repositories_of_a_silo_turns_saving_off(live, attach, log):  # noqa: F811
    copy = Repository(name="copy", app_id=live.ids.app, silo_id=live.silo_id, type="repo", status="active")
    live.db.add(copy)
    live.db.commit()
    copy_id, agent_id = copy.repository_id, attach(True)

    try:
        repository_service.RepositoryService.delete_repository(live.db.get(Repository, copy_id), live.db)

        assert live.db.get(Repository, copy_id) is None and _saving(live) == {agent_id: False}
        assert len(log()) == 1
    finally:
        live.db.rollback()
        live.db.query(Repository).filter(Repository.repository_id == copy_id).delete()
        live.db.commit()


def test_a_deletion_that_fails_keeps_the_setting(live, attach, log, mocker):  # noqa: F811
    """The setting changes in the transaction that removes the repository."""
    live.db.get(Silo, live.silo_id).silo_type = SiloType.CUSTOM.value
    live.db.commit()
    agent_id = attach(True)
    mocker.patch.object(RepositoryRepository, "delete", side_effect=RuntimeError("database down"))

    with pytest.raises(RuntimeError):
        delete_repository(live)

    assert _saving(live) == {agent_id: True} and log() == []


def test_a_silo_deleted_with_its_repository_takes_its_attachments(live, attach, log):  # noqa: F811
    attach(True)
    live.allow_repository_delete()

    delete_repository(live)

    assert _saving(live) == {} and log() == []
