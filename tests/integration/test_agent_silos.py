"""The silos attached to an agent (FR-6): order, and what deleting an agent or a silo removes."""

import pytest
from models.agent import Agent, AgentSilo
from models.silo import Silo
from repositories.agent_repository import AgentRepository
from services.app_service import AppService
from services.silo_service import SiloService
from sqlalchemy import select

from tests.factories import AppFactory, SiloFactory, configure_factories


@pytest.fixture
def attached(db):
    """An agent with three silos, attached in an order that is not the one of their ids."""
    configure_factories(db)
    app = AppFactory()
    first, second, third = (SiloFactory(app=app) for _ in range(3))
    db.flush()
    agent = Agent(name="agent", app_id=app.app_id)
    agent.silo_associations = [
        AgentSilo(silo=silo, position=position) for position, silo in enumerate((third, first, second))
    ]
    db.add(agent)
    db.flush()
    db.expire_all()
    return agent, [third.silo_id, first.silo_id, second.silo_id]


def rows(db, agent_id):
    query = select(AgentSilo.silo_id).where(AgentSilo.agent_id == agent_id).order_by(AgentSilo.position)
    return list(db.scalars(query))


def test_the_order_is_kept(attached):
    agent, silo_ids = attached
    assert agent.silo_ids == silo_ids
    assert [silo.silo_id for silo in agent.silos] == silo_ids


def test_deleting_a_silo_detaches_only_that_one(db, attached):
    agent, (first, *others) = attached
    db.delete(db.get(Silo, first))
    db.flush()
    db.expire_all()

    assert rows(db, agent.agent_id) == others == agent.silo_ids


def test_deleting_an_agent_keeps_its_silos(db, attached):
    agent, silo_ids = attached
    agent_id = agent.agent_id
    db.delete(agent)
    db.flush()

    assert rows(db, agent_id) == []
    assert set(db.scalars(select(Silo.silo_id).where(Silo.silo_id.in_(silo_ids)))) == set(silo_ids)


def test_a_detached_silo_loses_only_its_row(db, attached):
    agent, (first, second, third) = attached
    agent.silo_associations.remove(agent.silo_associations[1])
    db.flush()

    assert rows(db, agent.agent_id) == [first, third]
    assert db.get(Silo, second) is not None


@pytest.mark.parametrize("loaded", [True, False], ids=["silos loaded", "silos not loaded"])
def test_the_agent_repository_deletes_an_agent_and_keeps_its_silos(db, attached, loaded):
    agent, silo_ids = attached
    agent_id = agent.agent_id
    if loaded:
        assert agent.silo_ids == silo_ids
    assert AgentRepository.delete(db, agent) is True

    assert rows(db, agent_id) == []
    assert set(db.scalars(select(Silo.silo_id).where(Silo.silo_id.in_(silo_ids)))) == set(silo_ids)


def test_deleting_a_silo_through_the_service_keeps_the_agent(db, attached):
    agent, (first, *others) = attached
    agent_id = agent.agent_id
    assert agent.silo_ids  # loaded in the session, as a caller may have it
    SiloService.delete_silo(first, db)
    db.expire_all()

    assert db.get(Silo, first) is None
    assert db.get(Agent, agent_id).silo_ids == others


def test_deleting_the_app_removes_the_attachments(db, attached):
    agent, silo_ids = attached
    agent_id, app_id = agent.agent_id, agent.app_id

    assert AppService(db).delete_app(app_id) is True
    db.expire_all()

    assert rows(db, agent_id) == []
    assert db.get(Agent, agent_id) is None
    assert list(db.scalars(select(Silo.silo_id).where(Silo.silo_id.in_(silo_ids)))) == []
