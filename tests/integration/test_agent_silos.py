"""The silos attached to an agent (FR-6): order, and what deleting an agent or a silo removes."""

import pytest
from models.agent import Agent, AgentSilo
from models.silo import Silo
from sqlalchemy import select

from tests.factories import AppFactory, SiloFactory, configure_factories


@pytest.fixture
def attached(db):
    """An agent with three silos, attached in an order that is not the one of their ids."""
    configure_factories(db)
    app = AppFactory()
    first, second, third = (SiloFactory(app=app) for _ in range(3))
    db.flush()
    agent = Agent(name="agent", app_id=app.app_id, silo_id=third.silo_id)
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
    assert agent.silo_id is None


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
