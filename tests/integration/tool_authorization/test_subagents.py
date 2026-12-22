"""AC-15: policies of parents and sub-agents (agent-as-tool) are independent (step_013).

Real ``create_agent`` + real ``IACTTool`` for the sub-agent (its own middleware chain, its own warrant); only the
LLMs are scripted and the leaf tool is a counting fake.
"""
import pytest
from langchain_core.messages import AIMessage

from models.agent import AgentTool
from tests.integration.tool_authorization._support import (
    DENIED_PREFIX, ENFORCE_POLICY, FAKE_TOOL, build_agent, tool_call,
)
from tools.agentTools import create_agent
from utils.schema_utils import sanitize_identifier

pytestmark = pytest.mark.integration


def _sub_agent(db, rig, app, parent_agent_id, *, policy, script, name):
    """A sub-agent (own AI service + scripted model, own fake leaf tool) attached to ``parent_agent_id``."""
    sub = build_agent(db, rig, app, policy=policy, script=script, name=name, is_tool=True)
    db.add(AgentTool(agent_id=parent_agent_id, tool_id=sub.agent_id))
    db.flush()
    return sub


async def _run_parent(db, parent_id):
    from langchain_core.messages import HumanMessage
    from models.agent import Agent

    agent = db.get(Agent, parent_id)
    db.refresh(agent)
    chain, _ = await create_agent(agent)
    return await chain.ainvoke({"messages": [HumanMessage(content="go")]}, config={})


class TestSubAgentOwnPolicy:
    @pytest.mark.asyncio
    async def test_the_sub_agent_policy_denies_even_if_the_parent_has_none(self, db, rig, fake_app):
        sub_name = "sub_agent_with_policy"
        parent = build_agent(db, rig, fake_app, policy=None, with_tool=False, name="parent_without_policy",
                             script=[tool_call(sanitize_identifier(sub_name), {"query": "do it"}),
                                     AIMessage(content="parent done")])
        sub = _sub_agent(db, rig, fake_app, parent.agent_id, policy=ENFORCE_POLICY, name=sub_name,
                         script=[tool_call(FAKE_TOOL, {"k": 9}), AIMessage(content="sub done")])

        result = await _run_parent(db, parent.agent_id)

        assert result["messages"][-1].content == "parent done"
        assert rig.executed == []  # the leaf tool never ran
        assert len(sub.model.denials()) == 1  # the SUB-agent's model got the denial
        assert parent.model.denials() == []  # the parent has no policy: nothing denied at its level

    @pytest.mark.asyncio
    async def test_the_sub_agent_policy_still_allows_what_it_lists(self, db, rig, fake_app):
        sub_name = "sub_agent_allowed"
        parent = build_agent(db, rig, fake_app, policy=None, with_tool=False, name="parent_allowed",
                             script=[tool_call(sanitize_identifier(sub_name), {"query": "do it"}),
                                     AIMessage(content="parent done")])
        sub = _sub_agent(db, rig, fake_app, parent.agent_id, policy=ENFORCE_POLICY, name=sub_name,
                         script=[tool_call(FAKE_TOOL, {"k": 2}), AIMessage(content="sub done")])

        result = await _run_parent(db, parent.agent_id)

        assert result["messages"][-1].content == "parent done"
        assert rig.executed == [(FAKE_TOOL, {"k": 2, "q": "x"})]
        assert sub.model.denials() == []


class TestParentPolicyControlsTheSubAgentCall:
    @pytest.mark.asyncio
    async def test_a_deny_policy_that_does_not_list_the_sub_agent_never_invokes_it(self, db, rig, fake_app):
        sub_name = "sub_agent_not_listed"
        parent_policy = {"default": "deny", "mode": "enforce", "tools": {"some_other_tool": {}}}
        parent = build_agent(db, rig, fake_app, policy=parent_policy, with_tool=False, name="parent_denying",
                             script=[tool_call(sanitize_identifier(sub_name), {"query": "do it"}),
                                     AIMessage(content="parent done")])
        sub = _sub_agent(db, rig, fake_app, parent.agent_id, policy=None, name=sub_name,
                         script=[tool_call(FAKE_TOOL, {"k": 1}), AIMessage(content="sub done")])

        result = await _run_parent(db, parent.agent_id)

        assert result["messages"][-1].content == "parent done"
        assert sub.model.seen == []  # the sub-agent was never invoked (its LLM never called)
        assert rig.executed == []
        assert len(parent.model.denials()) == 1 and parent.model.denials()[0].startswith(DENIED_PREFIX)
        # and it was not even offered to the model of the parent
        assert all(sanitize_identifier(sub_name) not in names for names in
                   ({getattr(t, "name", None) for t in tools} for tools in parent.model.bound))

    @pytest.mark.asyncio
    async def test_a_policy_listing_the_sub_agent_lets_the_call_through(self, db, rig, fake_app):
        sub_name = "sub_agent_listed"
        listed = sanitize_identifier(sub_name)
        parent_policy = {"default": "deny", "mode": "enforce", "tools": {listed: {}}}
        parent = build_agent(db, rig, fake_app, policy=parent_policy, with_tool=False, name="parent_listing",
                             script=[tool_call(listed, {"query": "do it"}), AIMessage(content="parent done")])
        sub = _sub_agent(db, rig, fake_app, parent.agent_id, policy=None, name=sub_name,
                         script=[tool_call(FAKE_TOOL, {"k": 9}), AIMessage(content="sub done")])

        result = await _run_parent(db, parent.agent_id)

        assert result["messages"][-1].content == "parent done"
        assert sub.model.seen  # invoked
        assert rig.executed == [(FAKE_TOOL, {"k": 9, "q": "x"})]  # the sub-agent has no policy of its own
        assert parent.model.denials() == []
