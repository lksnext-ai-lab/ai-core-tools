"""AgentExecutionRepository.update_agent_request_count against PostgreSQL (issue #309).

The increment must be a single atomic UPDATE: agents used as tools can be run several times in
parallel within one turn, and a read-modify-write on a stale ORM object loses increments.
"""
from sqlalchemy import select, update

from models.agent import Agent
from repositories.agent_execution_repository import AgentExecutionRepository


def _stored(db, agent_id):
    return db.execute(
        select(Agent.request_count, Agent.last_used_date).where(Agent.agent_id == agent_id)
    ).one()


def test_increments_from_null_and_sets_last_used_date(db, fake_agent):
    db.execute(update(Agent).where(Agent.agent_id == fake_agent.agent_id).values(request_count=None))

    assert AgentExecutionRepository.update_agent_request_count(db, fake_agent.agent_id) is True

    count, last_used = _stored(db, fake_agent.agent_id)
    assert count == 1
    assert last_used is not None


def test_does_not_lose_an_increment_made_elsewhere(db, fake_agent):
    """The session holds a stale Agent (count 0) while another writer already bumped the row."""
    agent_id = fake_agent.agent_id
    fake_agent.request_count = 0
    db.flush()
    # Another execution increments the row behind the ORM object's back (no identity-map sync).
    db.execute(
        update(Agent).where(Agent.agent_id == agent_id).values(request_count=Agent.request_count + 1),
        execution_options={"synchronize_session": False},
    )
    assert fake_agent.request_count == 0  # the session's copy is stale

    AgentExecutionRepository.update_agent_request_count(db, agent_id)

    assert _stored(db, agent_id).request_count == 2


def test_unknown_agent_returns_false(db):
    assert AgentExecutionRepository.update_agent_request_count(db, 987654321) is False
