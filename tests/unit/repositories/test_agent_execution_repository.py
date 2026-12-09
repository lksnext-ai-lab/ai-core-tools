from unittest.mock import MagicMock

from repositories.agent_execution_repository import AgentExecutionRepository


def test_update_agent_request_count_commits_one_update():
    db = MagicMock()
    db.execute.return_value.rowcount = 1

    result = AgentExecutionRepository.update_agent_request_count(db, agent_id=123)

    assert result is True
    db.execute.assert_called_once()
    sql = str(db.execute.call_args.args[0])
    assert sql.startswith('UPDATE "Agent" SET')
    assert "request_count" in sql and "last_used_date" in sql
    db.commit.assert_called_once_with()
    db.rollback.assert_not_called()


def test_update_agent_request_count_unknown_agent_returns_false():
    db = MagicMock()
    db.execute.return_value.rowcount = 0

    assert AgentExecutionRepository.update_agent_request_count(db, agent_id=123) is False


def test_update_agent_request_count_rolls_back_on_error():
    db = MagicMock()
    db.execute.side_effect = RuntimeError("db down")

    assert AgentExecutionRepository.update_agent_request_count(db, agent_id=123) is False
    db.rollback.assert_called_once_with()
