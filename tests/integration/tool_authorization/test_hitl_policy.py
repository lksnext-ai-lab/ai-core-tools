"""AC-12 and AC-16: human approval and tool policy together, with the real ``create_agent`` (step_013).

The LangGraph checkpointer is an in-memory saver shared by the rebuilds (a resume always rebuilds the agent, so the
policy is read again from the database); everything else is the real stack.
"""
import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from models.agent import Agent
from models.middleware import AgentMiddleware, MiddlewareType
from tests.integration.routers.internal.test_middlewares import middleware_payload, middlewares_url
from tests.integration.tool_authorization._support import FAKE_TOOL, build_agent, tool_call
from tools.agentTools import create_agent

pytestmark = pytest.mark.integration

HITL = (MiddlewareType.HUMAN_IN_THE_LOOP,
        {"interrupt_on": {FAKE_TOOL: {"allowed_decisions": ["approve", "edit", "reject"]}}})


def _policy(max_k: int) -> dict:
    return {"default": "deny", "mode": "enforce", "tools": {FAKE_TOOL: {"args": {"k": {"type": "range", "max": max_k}}}}}


@pytest.fixture
def saver(monkeypatch):
    from services.agent_cache_service import CheckpointerCacheService

    shared = InMemorySaver()

    async def get_async_checkpointer():
        return shared

    monkeypatch.setattr(CheckpointerCacheService, "get_async_checkpointer", get_async_checkpointer)
    return shared


def _config(thread: str) -> dict:
    return {"configurable": {"thread_id": thread}}


def _start(db, agent_id: int, thread: str):
    """Build the agent and run until the human-approval pause."""
    async def go():
        agent = db.get(Agent, agent_id)
        db.refresh(agent)
        chain, _ = await create_agent(agent)
        return await chain.ainvoke({"messages": [HumanMessage(content="go")]}, config=_config(thread))

    return asyncio.run(go())


def _resume(db, agent_id: int, thread: str, decision: dict):
    """What an approval does: rebuild the agent from the database and answer the pause."""
    async def go():
        agent = db.get(Agent, agent_id)
        db.refresh(agent)
        chain, _ = await create_agent(agent)
        return await chain.ainvoke(Command(resume={"decisions": [decision]}), config=_config(thread))

    return asyncio.run(go())


@pytest.mark.parametrize("policy_attached_first", [True, False])
def test_ac12_an_edit_approved_by_the_human_is_still_denied(db, rig, saver, fake_app, policy_attached_first):
    built = build_agent(db, rig, fake_app, policy=_policy(5), has_memory=True, extra_middlewares=[HITL],
                        script=[tool_call(FAKE_TOOL, {"k": 1}), AIMessage(content="done")])
    if not policy_attached_first:  # HITL attached before the policy: the policy must still end up last
        for assoc in db.query(AgentMiddleware).filter(AgentMiddleware.agent_id == built.agent_id):
            assoc.order = 1 - assoc.order
        db.flush()

    paused = _start(db, built.agent_id, "ac12")
    assert "__interrupt__" in paused
    assert rig.executed == []

    result = _resume(db, built.agent_id, "ac12",
                     {"type": "edit", "edited_action": {"name": FAKE_TOOL, "args": {"k": 9}}})

    assert rig.executed == []  # k=9 never ran
    assert result["messages"][-1].content == "done"
    # HITL wraps an edited call's answer with its own text, so "in", not "startswith"
    assert any("Tool call not authorized by policy (ref: " in str(msg.content)
               for msg in result["messages"] if getattr(msg, "type", "") == "tool")


def test_ac16_control_without_a_policy_change_the_approved_call_runs(db, rig, saver, fake_app):
    built = build_agent(db, rig, fake_app, policy=_policy(10), has_memory=True, extra_middlewares=[HITL],
                        script=[tool_call(FAKE_TOOL, {"k": 9}), AIMessage(content="done")])

    assert "__interrupt__" in _start(db, built.agent_id, "ac16c")
    _resume(db, built.agent_id, "ac16c", {"type": "approve"})

    assert rig.executed == [(FAKE_TOOL, {"k": 9, "q": "x"})]


def test_ac16_a_policy_changed_while_paused_applies_on_resume(db, client, rig, saver, fake_app, app_admin_headers):
    built = build_agent(db, rig, fake_app, policy=_policy(10), has_memory=True, extra_middlewares=[HITL],
                        script=[tool_call(FAKE_TOOL, {"k": 9}), AIMessage(content="done")])
    policy_mw = db.query(AgentMiddleware).filter(AgentMiddleware.agent_id == built.agent_id).all()
    policy_id = next(a.middleware_id for a in policy_mw if a.middleware.middleware_type == MiddlewareType.TOOL_AUTHORIZATION)
    app_id = fake_app.app_id

    assert "__interrupt__" in _start(db, built.agent_id, "ac16")  # k=9 <= 10: allowed, paused for a human

    update = client.post(middlewares_url(app_id, policy_id), headers=app_admin_headers,
                         json=middleware_payload(name="Policy", middleware_type="tool_authorization",
                                                 config=_policy(5)))  # now k=9 is out of range
    assert update.status_code == 200, update.text
    db.expire_all()

    result = _resume(db, built.agent_id, "ac16", {"type": "approve"})

    assert rig.executed == []  # the human approved, the NEW policy denied
    assert result["messages"][-1].content == "done"
    assert len(built.model.denials()) == 1
