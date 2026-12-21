"""Sub-agents (``IACTTool``) and OCR agents (``IACTOCRTool``) enforce their own policy at run time, and a parent's
policy governs the call to a sub-agent. Real constructed agents, scripted model, no DB."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from models.agent import Agent
from models.ai_service import AIService
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.ocr_agent import OCRAgent
from tools import agentTools
from utils.schema_utils import sanitize_identifier

from tests.unit.tools.tool_authorization.test_agent_construction import _build, _model, _tc, _agent as _plain_agent

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean(tool_policy_reset):
    import tenuo.config

    yield
    tenuo.config.reset_config()


@pytest.fixture(autouse=True)
def _no_a2a_db():
    with patch("tools.agentTools._load_a2a_specs", new=AsyncMock(return_value=[])):
        yield


class FetchArgs(BaseModel):
    file_url: str = "x"


def _fetch_tool(executed):
    def fn(**kwargs):
        executed.append(kwargs)
        return "file-content"

    return StructuredTool.from_function(func=fn, name="fetch_file_in_base64", description="d", args_schema=FetchArgs)


def _sub(name, policy, ocr=False):
    agent = (OCRAgent if ocr else Agent)(name=name, description="d", system_prompt="")
    if ocr:
        agent.type = "ocr_agent"
    agent.agent_id, agent.app_id = (21 if ocr else 20), 3
    agent.ai_service = AIService(name="svc", provider="OpenAI", description="m", api_key="k")
    if policy is not None:
        agent.middleware_associations = [AgentMiddleware(order=0, middleware=Middleware(
            middleware_id=9, middleware_type=MiddlewareType.TOOL_AUTHORIZATION, config=policy))]
    return agent


def _denials(model):
    return [m for batch in model.seen for m in batch
            if isinstance(m, ToolMessage) and "not authorized by policy" in str(m.content)]


DENY_FETCH = {"default": "deny", "mode": "enforce", "tools": {"something_else": {}}}


async def _make(agent, model, executed, ocr=False):
    cls = agentTools.IACTOCRTool if ocr else agentTools.IACTTool
    with patch("tools.agentTools.get_llm", return_value=model), \
            patch.object(agentTools, "fetch_file_in_base64", _fetch_tool(executed)), \
            patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=None)):
        return await cls.create(agent)


@pytest.mark.asyncio
async def test_ac11_subagent_policy_denies_its_unlisted_tool_on_the_async_path():
    executed: list = []
    model = _model(_tc("fetch_file_in_base64", {"file_url": "u"}), AIMessage(content="sub done"))
    tool = await _make(_sub("Sub", DENY_FETCH), model, executed)

    assert await tool._arun("q") == "sub done"
    assert executed == [] and len(_denials(model)) == 1


@pytest.mark.asyncio
async def test_ac11_subagent_policy_applies_on_the_sync_run_path():
    executed: list = []
    model = _model(_tc("fetch_file_in_base64", {"file_url": "u"}), AIMessage(content="sub done"))
    tool = await _make(_sub("Sub", DENY_FETCH), model, executed)

    assert await asyncio.to_thread(tool._run, "q") == "sub done"
    assert executed == [] and len(_denials(model)) == 1


@pytest.mark.asyncio
async def test_listed_tool_runs_in_the_subagent():
    executed: list = []
    model = _model(_tc("fetch_file_in_base64", {"file_url": "u"}), AIMessage(content="sub done"))
    policy = {"default": "deny", "mode": "enforce", "tools": {"fetch_file_in_base64": {}}}
    tool = await _make(_sub("Sub", policy), model, executed)

    assert await tool._arun("q") == "sub done"
    assert executed == [{"file_url": "u"}] and _denials(model) == []


@pytest.mark.asyncio
async def test_ac15_subagent_policy_applies_even_when_the_parent_has_no_policy():
    executed: list = []
    sub_model = _model(_tc("fetch_file_in_base64", {"file_url": "u"}), AIMessage(content="sub done"))
    sub = await _make(_sub("Sub Agent", DENY_FETCH), sub_model, executed)
    parent_model = _model(_tc(sub.name, {"query": "go"}), AIMessage(content="parent done"))
    graph = __import__("langchain.agents", fromlist=["create_agent"]).create_agent(model=parent_model, tools=[sub])

    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert result["messages"][-1].content == "parent done"
    assert executed == [] and len(_denials(sub_model)) == 1


@pytest.mark.asyncio
async def test_ac15_parent_deny_policy_without_the_subagent_name_blocks_the_call():
    executed: list = []
    sub_model = _model(AIMessage(content="never"))
    sub = await _make(_sub("Sub Agent", None), sub_model, executed)
    assert sub.name == sanitize_identifier("Sub Agent")
    parent_model = _model(_tc(sub.name, {"query": "go"}), AIMessage(content="parent done"))
    cfg = {"default": "deny", "mode": "enforce", "tools": {"other": {}}}
    graph, _ = _build(_plain_agent(cfg), parent_model, [sub])

    assert all(sub.name not in names for names in parent_model.bound_names())  # never offered
    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert sub_model.cursor[0] == 0  # the sub-agent never ran
    assert any("not authorized by policy" in str(m.content) for m in result["messages"] if isinstance(m, ToolMessage))


@pytest.mark.asyncio
async def test_ac15_parent_policy_listing_the_subagent_lets_it_run():
    executed: list = []
    sub_model = _model(AIMessage(content="sub done"))
    sub = await _make(_sub("Sub Agent", None), sub_model, executed)
    parent_model = _model(_tc(sub.name, {"query": "go"}), AIMessage(content="parent done"))
    cfg = {"default": "deny", "mode": "enforce", "tools": {sub.name: {}}}
    graph, _ = _build(_plain_agent(cfg), parent_model, [sub])

    await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert sub_model.cursor[0] == 1


@pytest.mark.asyncio
async def test_ocr_agent_denies_fetch_file_when_unlisted():
    executed: list = []
    model = _model(_tc("fetch_file_in_base64", {"file_url": "u"}), AIMessage(content="ocr done"))
    tool = await _make(_sub("OCR", DENY_FETCH, ocr=True), model, executed, ocr=True)

    result = await tool.react_agent.ainvoke({"messages": [HumanMessage(content="read it")]})

    assert result["messages"][-1].content == "ocr done"
    assert executed == [] and len(_denials(model)) == 1


@pytest.mark.asyncio
async def test_ocr_agent_listed_fetch_file_runs():
    executed: list = []
    model = _model(_tc("fetch_file_in_base64", {"file_url": "u"}), AIMessage(content="ocr done"))
    policy = {"default": "deny", "mode": "enforce", "tools": {"fetch_file_in_base64": {}}}
    tool = await _make(_sub("OCR", policy, ocr=True), model, executed, ocr=True)

    await tool.react_agent.ainvoke({"messages": [HumanMessage(content="read it")]})

    assert executed == [{"file_url": "u"}]
