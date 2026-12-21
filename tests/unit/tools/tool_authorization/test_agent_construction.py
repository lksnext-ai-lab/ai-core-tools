"""Real LangChain agents (``create_agent``) built with the middleware chain of ``build_agent_middlewares``.

DB-free counterpart of the integration tests: a scripted fake chat model, real tools, real middleware chain and
``InMemorySaver``. Covers the construction contract of step_006 (warrant bound before the first model call, never
deep-copied or checkpointed, server tools surviving the filter, order with HITL, structured output).
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any, List, Optional

import pytest
from langchain.agents import create_agent as create_langchain_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from pydantic import BaseModel

from models.middleware import MiddlewareType
from tools.middleware.factory import (
    _bind_tool_authorization,
    build_agent_middlewares,
    tool_authorization_middleware,
)
from tools.server_tools import SERVER_TOOL_FORMATS, server_tool_key

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean(tool_policy_reset):
    import tenuo.config

    yield
    tenuo.config.reset_config()


def _tc(name: str, args: dict, call_id: str = "c1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


class ScriptedModel(BaseChatModel):
    """Plays ``script`` message by message and records the tools each ``bind_tools`` call received."""

    script: List[Any]
    bound: List[Any] = []
    cursor: List[int] = [0]
    seen: List[Any] = []
    mutate_bound_dicts: bool = False

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self.bound.append(list(tools))
        if self.mutate_bound_dicts:  # like langchain-google-genai: converts the provider dict in place
            for t in tools:
                if isinstance(t, dict):
                    t["converted"] = True
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        i = self.cursor[0]
        self.cursor[0] += 1
        msg = self.script[min(i, len(self.script) - 1)]
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def bound_names(self) -> List[set]:
        out = []
        for tools in self.bound:
            out.append({t.get("type") or t.get("name") if isinstance(t, dict) else getattr(t, "name", None)
                        for t in tools})
        return out


def _model(*script) -> ScriptedModel:
    return ScriptedModel(script=list(script), bound=[], cursor=[0], seen=[])


class SearchArgs(BaseModel):
    k: int
    q: str = "x"


def _tool(name: str, executed: list, schema=SearchArgs):
    def fn(**kwargs):
        executed.append((name, kwargs))
        return "tool-result"

    return StructuredTool.from_function(func=fn, name=name, description="d", args_schema=schema)


def _agent(config, extra=()):
    rows = [SimpleNamespace(middleware=SimpleNamespace(
        middleware_id=9, middleware_type=MiddlewareType.TOOL_AUTHORIZATION, config=config))]
    for i, (t, c) in enumerate(extra):
        rows.append(SimpleNamespace(middleware=SimpleNamespace(middleware_id=20 + i, middleware_type=t, config=c)))
    return SimpleNamespace(agent_id=1, app_id=5, has_memory=False, middleware_associations=rows, app=None)


def _build(agent, model, tools, server_keys=None, checkpointer=None, **kwargs):
    chain = build_agent_middlewares(agent, model)
    _bind_tool_authorization(chain, tools, server_keys)
    assert tool_authorization_middleware(chain)._turn is not None  # bound before the first model call
    graph = create_langchain_agent(model=model, tools=tools, middleware=chain, checkpointer=checkpointer, **kwargs)
    return graph, chain


def _tool_messages(result):
    return [m for m in result["messages"] if isinstance(m, ToolMessage)]


@pytest.mark.asyncio
async def test_unlisted_tool_is_never_offered_and_listed_one_runs():
    ran: list = []
    tools = [_tool("search", ran), _tool("secret", ran)]
    model = _model(_tc("search", {"k": 2}), AIMessage(content="done"))
    graph, _ = _build(_agent({"default": "deny", "mode": "enforce", "tools": {"search": {}}}), model, tools)

    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert result["messages"][-1].content == "done"
    assert ran == [("search", {"k": 2, "q": "x"})]
    assert model.bound and all(names == {"search"} for names in model.bound_names())  # never pre-bound with "secret"


@pytest.mark.asyncio
async def test_hidden_tool_called_anyway_is_denied_not_executed():
    ran: list = []
    tools = [_tool("search", ran), _tool("secret", ran)]
    model = _model(_tc("secret", {"k": 1}), AIMessage(content="done"))
    graph, _ = _build(_agent({"default": "deny", "mode": "enforce", "tools": {"search": {}}}), model, tools)

    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert ran == []
    msgs = _tool_messages(result)
    assert len(msgs) == 1 and msgs[0].status == "error"
    assert msgs[0].content.startswith("Tool call not authorized by policy (ref: ")


@pytest.mark.asyncio
async def test_middleware_is_never_deep_copied_and_warrant_is_not_checkpointed():
    ran: list = []
    tools = [_tool("search", ran)]
    saver = InMemorySaver()
    model = _model(_tc("search", {"k": 1}), AIMessage(content="done"))
    graph, chain = _build(_agent({"default": "deny", "mode": "enforce", "tools": {"search": {}}}), model, tools,
                          checkpointer=saver)
    mw = tool_authorization_middleware(chain)
    with pytest.raises(Exception):  # sanity: the warrant really blocks deepcopy
        copy.deepcopy(mw._turn)

    cfg = {"configurable": {"thread_id": "t1"}}
    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]}, config=cfg)  # would raise on a copy

    assert result["messages"][-1].content == "done"
    assert mw._turn is not None and mw._turn.bound is not None
    stored = repr(saver.get_tuple(cfg))
    assert mw._turn.warrant_id not in stored and "TurnWarrant" not in stored
    # a second turn on the same thread (new chain, new warrant) also works
    model2 = _model(AIMessage(content="again"))
    graph2, _ = _build(_agent({"default": "deny", "mode": "enforce", "tools": {"search": {}}}), model2, tools,
                       checkpointer=saver)
    assert (await graph2.ainvoke({"messages": [HumanMessage(content="more")]}, config=cfg))["messages"][-1].content == "again"


@pytest.mark.parametrize("provider,tool", [(p, t) for p, fmts in SERVER_TOOL_FORMATS.items() for t in fmts])
@pytest.mark.asyncio
async def test_allowed_server_tool_survives_filtering_with_real_provider_definitions(provider, tool):
    tool_def = dict(SERVER_TOOL_FORMATS[provider][tool])
    ran: list = []
    other = dict(next(iter(SERVER_TOOL_FORMATS["OpenAI"].values())))
    keys = {server_tool_key(tool_def): f"server:{tool}"}
    model = _model(AIMessage(content="done"))
    cfg = {"default": "deny", "mode": "enforce", "tools": {"search": {}, f"server:{tool}": {}}}
    graph, _ = _build(_agent(cfg), model, [_tool("search", ran), tool_def], keys)

    await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    offered = model.bound[0]
    assert tool_def in offered and any(getattr(t, "name", None) == "search" for t in offered)


@pytest.mark.asyncio
async def test_server_tool_not_in_policy_or_unrecognised_dict_is_dropped():
    tool_def = dict(SERVER_TOOL_FORMATS["Anthropic"]["web_search"])
    ran: list = []
    keys = {server_tool_key(tool_def): "server:web_search"}
    model = _model(AIMessage(content="done"))
    graph, _ = _build(_agent({"default": "deny", "mode": "enforce", "tools": {"search": {}}}), model,
                      [_tool("search", ran), tool_def, {"type": "smuggled"}], keys)
    await graph.ainvoke({"messages": [HumanMessage(content="hi")]})
    assert [t for t in model.bound[0] if isinstance(t, dict)] == []


def test_server_tool_key_is_stable_across_key_order():
    assert server_tool_key({"a": 1, "b": 2}) == server_tool_key({"b": 2, "a": 1})


@pytest.mark.parametrize("hitl_first", [True, False])
@pytest.mark.asyncio
async def test_ac12_edit_approved_by_human_is_still_denied_by_the_policy(hitl_first):
    ran: list = []
    tools = [_tool("search", ran)]
    hitl = (MiddlewareType.HUMAN_IN_THE_LOOP,
            {"interrupt_on": {"search": {"allowed_decisions": ["approve", "edit", "reject"]}}})
    cfg = {"default": "deny", "mode": "enforce", "tools": {"search": {"args": {"k": {"type": "range", "max": 5}}}}}
    agent = _agent(cfg, extra=[hitl])
    if hitl_first:
        agent.middleware_associations.reverse()
    model = _model(_tc("search", {"k": 1}), AIMessage(content="done"))
    saver = InMemorySaver()
    graph, chain = _build(agent, model, tools, checkpointer=saver)
    assert chain[-1] is tool_authorization_middleware(chain)
    run_cfg = {"configurable": {"thread_id": "h1"}}

    paused = await graph.ainvoke({"messages": [HumanMessage(content="hi")]}, config=run_cfg)
    assert "__interrupt__" in paused
    result = await graph.ainvoke(
        Command(resume={"decisions": [{"type": "edit", "edited_action": {"name": "search", "args": {"k": 9}}}]}),
        config=run_cfg)

    assert ran == []  # k=9 never executed
    msgs = _tool_messages(result)
    assert msgs and "Tool call not authorized by policy (ref: " in msgs[-1].content  # HITL wraps edited calls


class Answer(BaseModel):
    verdict: str


@pytest.mark.asyncio
async def test_structured_output_tools_are_not_filtered_by_a_deny_policy():
    ran: list = []
    model = _model(_tc("Answer", {"verdict": "yes"}))
    graph, _ = _build(_agent({"default": "deny", "mode": "enforce", "tools": {"other": {}}}), model, [_tool("search", ran)],
                      response_format=Answer)

    result = await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert result["structured_response"] == Answer(verdict="yes")
    assert ran == []


@pytest.mark.asyncio
async def test_observe_mode_offers_everything_and_runs_the_call():
    ran: list = []
    tools = [_tool("search", ran), _tool("secret", ran)]
    model = _model(_tc("secret", {"k": 1}), AIMessage(content="done"))
    graph, _ = _build(_agent({"default": "deny", "mode": "observe", "tools": {"search": {}}}), model, tools)
    await graph.ainvoke({"messages": [HumanMessage(content="hi")]})
    assert ran == [("secret", {"k": 1, "q": "x"})]
    assert model.bound_names()[0] == {"search", "secret"}


@pytest.mark.asyncio
async def test_server_tool_survives_two_model_calls_when_the_provider_mutates_the_dict():
    tool_def = dict(SERVER_TOOL_FORMATS["Google"]["web_search"])
    ran: list = []
    model = _model(_tc("search", {"k": 1}), AIMessage(content="done"))
    model.mutate_bound_dicts = True
    cfg = {"default": "deny", "mode": "enforce", "tools": {"search": {}, "server:web_search": {}}}
    graph, _ = _build(_agent(cfg), model, [_tool("search", ran), tool_def], {server_tool_key(tool_def): "server:web_search"})

    await graph.ainvoke({"messages": [HumanMessage(content="hi")]})

    assert len(model.bound) == 2  # two model calls
    for offered in model.bound:
        assert any(isinstance(t, dict) and t.get("type") == "google_search" for t in offered)
    assert tool_def == {"type": "google_search"}  # the registered original is untouched


def test_default_warrant_ttl_covers_the_run_timeout_with_margin():
    from schemas.middleware_schemas import ToolAuthorizationConfig
    from tools.middleware import tool_policy as tp
    from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS

    assert tp._default_ttl_seconds() >= AGENT_RUN_TIMEOUT_SECONDS + 300
    policy = ToolAuthorizationConfig.model_validate({"default": "allow", "mode": "enforce"}).compiled
    bound = tp.mint_turn_warrant(policy, ["a"]).bound
    assert bound.ttl_remaining.total_seconds() >= AGENT_RUN_TIMEOUT_SECONDS + 300 - 5
