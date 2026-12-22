"""effective-tools stays at a bounded number of SQL statements however many relations the agent has (test DB)."""
from sqlalchemy import event

from models.agent import Agent, AgentTool
from services.tool_catalog_service import ToolCatalogService


def test_effective_tools_query_count_does_not_grow_with_sub_agents(db, fake_app, fake_agent):
    def count(fn):
        statements = []

        def _on(conn, cursor, statement, *a):
            statements.append(statement)

        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", _on)
        try:
            fn()
        finally:
            event.remove(engine, "before_cursor_execute", _on)
        return len(statements)

    def load():
        db.expire_all()
        ToolCatalogService.effective_tools(db, fake_app.app_id, fake_agent.agent_id)

    few = count(load)
    for i in range(6):
        sub = Agent(name=f"Sub {i}", description="d", system_prompt="s", app_id=fake_app.app_id,
                    service_id=fake_agent.service_id, has_memory=False, temperature=0.5, is_tool=True)
        db.add(sub)
        db.flush()
        db.add(AgentTool(agent_id=fake_agent.agent_id, tool_id=sub.agent_id))
    db.flush()
    many = count(load)
    assert many == few  # no N+1
    assert few <= 9
