"""DB-free check of the harness and the log/privacy contract used by ``tests/integration/tool_authorization``.

The integration suite needs the test database; this file runs the same scripted model, policies and log collector
against the real middleware chain without it, so the assumptions of those tests (policy constants validate, the
``tool_policy.decision`` line format, no argument value in any log) are verified even where the DB is down.
"""
import logging
import re
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent as create_langchain_agent
from langchain_core.messages import AIMessage, HumanMessage

from models.middleware import MiddlewareType
from schemas.middleware_schemas import parse_middleware_config
from tests.support import tool_authorization as S
from tools.middleware.factory import _bind_tool_authorization, build_agent_middlewares

pytestmark = pytest.mark.unit

MARKER = "ZX9-UNIQUE-MARKER-7f3a1c"
ONE_OF = {"default": "deny", "mode": "enforce",
          "tools": {S.FAKE_TOOL: {"args": {"q": {"type": "one_of", "values": ["alpha", "beta"]}}}}}


@pytest.fixture(autouse=True)
def _clean(tool_policy_reset):
    import tenuo.config

    yield
    tenuo.config.reset_config()


def _chain(config, model, tool):
    agent = SimpleNamespace(agent_id=1, app_id=5, has_memory=False, app=None, middleware_associations=[
        SimpleNamespace(middleware=SimpleNamespace(
            middleware_id=9, middleware_type=MiddlewareType.TOOL_AUTHORIZATION, config=config))])
    middleware = build_agent_middlewares(agent, model)
    _bind_tool_authorization(middleware, [tool], None)
    return create_langchain_agent(model=model, tools=[tool], middleware=middleware)


def test_policy_constants_are_what_the_suite_assumes():
    for config in (S.ENFORCE_POLICY, S.OBSERVE_POLICY, ONE_OF):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, config)
    with pytest.raises(Exception):  # the stored-invalid row really is invalid
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, S.INVALID_POLICY)


@pytest.mark.asyncio
async def test_denial_reaches_the_model_and_the_tool_does_not_run():
    rig = S.Rig()
    model = S.scripted(S.tool_call(S.FAKE_TOOL, {"k": 9}), AIMessage(content="done"))
    graph = _chain(S.ENFORCE_POLICY, model, rig.make_tool())

    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert result["messages"][-1].content == "done"
    assert rig.executed == [] and len(model.denials()) == 1 and model.cursor[0] == 2


@pytest.mark.asyncio
async def test_marker_is_in_no_log_and_the_decision_line_has_the_identifiers():
    from tools.middleware import tool_authorization

    collector = S.LogCollector()
    attached = [logging.getLogger()]
    attached[0].addHandler(collector)
    for lg in list(logging.root.manager.loggerDict.values()):
        if isinstance(lg, logging.Logger) and not lg.propagate:
            lg.addHandler(collector)
            attached.append(lg)
    old = attached[0].level
    attached[0].setLevel(logging.INFO)
    try:
        rig = S.Rig()
        model = S.scripted(S.tool_call(S.FAKE_TOOL, {"q": MARKER}), AIMessage(content="done"))
        graph = _chain(ONE_OF, model, rig.make_tool(schema=S.QueryArgs))
        await graph.ainvoke({"messages": [HumanMessage(content="hi")]})
    finally:
        for lg in attached:
            lg.removeHandler(collector)
        attached[0].setLevel(old)

    assert tool_authorization.logger in attached  # the project logger does not propagate: it was swept
    assert rig.executed == []
    assert [ln for ln in collector.lines if MARKER in ln] == []
    (line,) = collector.decision_lines()
    assert "agent_id=1 " in line and "app_id=5 " in line and f"tool='{S.FAKE_TOOL}'" in line
    assert "error_type=constraint_violation" in line and "field='q'" in line
    assert re.search(r"warrant_id=(?!None)\S+ ", line) and re.search(r"ref=\S+ exc_class=\S+$", line), line
