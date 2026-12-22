"""AC-23: two turns of agents of different Apps in parallel share no warrant and no per-App module state (step_013)."""
import asyncio
from collections import OrderedDict
from unittest.mock import patch

import pytest
from langchain.agents import create_agent as real_create_agent
from langchain_core.messages import AIMessage, HumanMessage

from models.agent import Agent
from models.app import App
from tests.integration.tool_authorization._support import ENFORCE_POLICY, FAKE_TOOL, build_agent, tool_call
from tools.agentTools import create_agent
from tools.middleware.factory import tool_authorization_middleware

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_parallel_turns_of_two_apps_do_not_share_warrants_or_state(db, rig, fake_app, fake_user, all_logs):
    import tenuo

    from tools.middleware import tool_policy

    app_b = App(name="Other Workspace", slug="tauth-other-workspace", owner_id=fake_user.user_id,
                agent_rate_limit=0, max_file_size_mb=10)
    db.add(app_b)
    db.flush()
    a = build_agent(db, rig, fake_app, policy=ENFORCE_POLICY,
                    script=[tool_call(FAKE_TOOL, {"k": 9}), AIMessage(content="done a")])
    b = build_agent(db, rig, app_b, policy=ENFORCE_POLICY,
                    script=[tool_call(FAKE_TOOL, {"k": 3}), AIMessage(content="done b")])
    registry = tenuo.KeyRegistry.get_instance()
    keys_before = set(registry.list_keys())

    chains_by_model: dict[int, list] = {}

    def spy(**kwargs):
        chains_by_model[id(kwargs["model"])] = kwargs["middleware"]
        return real_create_agent(**kwargs)

    with patch("tools.agentTools.create_langchain_agent", side_effect=spy):
        built = await asyncio.gather(*(create_agent(db.get(Agent, x.agent_id)) for x in (a, b)))
    results = await asyncio.gather(*(chain.ainvoke({"messages": [HumanMessage(content="go")]}, config={})
                                     for chain, _ in built))

    mw_a = tool_authorization_middleware(chains_by_model[id(a.model)])
    mw_b = tool_authorization_middleware(chains_by_model[id(b.model)])
    assert mw_a is not mw_b
    assert mw_a._turn.warrant_id and mw_b._turn.warrant_id
    assert mw_a._turn.warrant_id != mw_b._turn.warrant_id
    assert mw_a._turn.bound is not mw_b._turn.bound
    assert (mw_a._app_id, mw_b._app_id) == (a.app_id, b.app_id)

    assert [r["messages"][-1].content for r in results] == ["done a", "done b"]
    assert rig.executed == [(FAKE_TOOL, {"k": 3, "q": "x"})]  # only App B's call (k=3) was allowed
    assert len(a.model.denials()) == 1 and b.model.denials() == []

    # the only decision logged belongs to App A and its own warrant
    (line,) = all_logs.decision_lines()
    assert f"app_id={a.app_id} " in line and f"warrant_id={mw_a._turn.warrant_id} " in line
    assert mw_b._turn.warrant_id not in line

    # no state keyed by App: the only container is the content-keyed cache; Tenuo's global registry is untouched
    for name, value in vars(tool_policy).items():
        if name.startswith("__") or not isinstance(value, (dict, list, set, OrderedDict)):
            continue
        assert not value or name in {"_FIXED_REASONS", "_policy_cache"}, name
    assert all(isinstance(k, str) and len(k) == 64 for k in tool_policy._policy_cache)
    assert set(registry.list_keys()) == keys_before
