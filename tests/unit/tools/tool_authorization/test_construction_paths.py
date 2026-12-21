"""Every agent construction path binds the tool policy before the first model call (step_006, HIGH carry-over).

Paths: ``create_agent``, ``IACTTool.create`` (sub-agent), ``IACTOCRTool.create``. The agents are transient ORM
objects / stand-ins (no DB, no network); ``create_langchain_agent`` is captured to inspect the middleware chain.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.tools import StructuredTool

from models.agent import Agent, AgentTool
from models.ai_service import AIService
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.ocr_agent import OCRAgent
from tools import agentTools
from tools.reserved_tool_names import PLAYGROUND_RETRIEVER_PREFIX, platform_tool_names
from tools.middleware.factory import tool_authorization_middleware
from tools.server_tools import SERVER_TOOL_FORMATS, server_tool_key
from utils.tool_policy_errors import ToolPolicyError

from tests.unit.tools._create_agent_harness import _agent, _Harness

pytestmark = pytest.mark.unit

POLICY = {"default": "deny", "mode": "enforce", "tools": {"keep": {}, "fetch_file_in_base64": {}}}


@pytest.fixture(autouse=True)
def _clean(tool_policy_reset):
    import tenuo.config

    yield
    tenuo.config.reset_config()


def _assoc(config, mw_type=MiddlewareType.TOOL_AUTHORIZATION, mid=9):
    return AgentMiddleware(order=0, middleware=Middleware(middleware_id=mid, middleware_type=mw_type, config=config))


def _sub_agent(name="Sub Agent", config=POLICY, ocr=False):
    cls = OCRAgent if ocr else Agent
    agent = cls(name=name, description="d", system_prompt="")
    if ocr:
        agent.type = "ocr_agent"
    agent.agent_id = 11
    agent.app_id = 3
    agent.ai_service = AIService(name="svc", provider="OpenAI", description="m", api_key="k")
    if config is not None:
        agent.middleware_associations = [_assoc(config)]
    return agent


class _Capture:
    """Captures what ``create_langchain_agent`` receives."""

    def __init__(self):
        self.calls = []

    def __call__(self, **kw):
        self.calls.append(kw)
        return MagicMock()

    @property
    def middleware(self):
        return self.calls[-1]["middleware"]


@pytest.fixture(autouse=True)
def _no_a2a_db():
    with patch("tools.agentTools._load_a2a_specs", new=AsyncMock(return_value=[])):
        yield


def _sub_patches(capture):
    return (
        patch("tools.agentTools.get_llm", return_value=MagicMock(profile=None)),
        patch("tools.agentTools.create_langchain_agent", side_effect=capture),
        patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=None)),
    )


# ---------------------------------------------------------------- IACTTool


@pytest.mark.asyncio
async def test_iact_tool_binds_the_policy_before_building_the_graph():
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        tool = await agentTools.IACTTool.create(_sub_agent())
    mw = tool_authorization_middleware(capture.middleware)
    assert tool.deferred_error is None
    assert mw is not None and mw._turn is not None and mw._turn.bound is not None
    assert capture.middleware[-1] is mw  # last
    assert mw._agent_id == 11 and mw._app_id == 3


@pytest.mark.asyncio
async def test_iact_tool_without_a_policy_has_no_middleware_and_builds():
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        tool = await agentTools.IACTTool.create(_sub_agent(config=None))
    assert tool.deferred_error is None
    assert tool_authorization_middleware(capture.middleware) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_config,reason", [({"mode": "bogus"}, "invalid_config")])
async def test_iact_tool_bad_policy_is_deferred_not_raised(bad_config, reason):
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        tool = await agentTools.IACTTool.create(_sub_agent(config=bad_config))
    assert isinstance(tool.deferred_error, ToolPolicyError) and tool.deferred_error.reason == reason
    assert tool.react_agent is None and capture.calls == []
    # Invoking it answers with a FIXED tool error (no reason, no ids): the parent turn goes on.
    assert await tool._arun("hi") == agentTools.TOOL_POLICY_UNAVAILABLE_MESSAGE
    assert await asyncio.to_thread(tool._run, "hi") == agentTools.TOOL_POLICY_UNAVAILABLE_MESSAGE
    assert agentTools.TOOL_POLICY_UNAVAILABLE_MESSAGE == "Tool unavailable: its tool permissions cannot be applied."


@pytest.mark.asyncio
async def test_iact_tool_engine_unavailable_is_deferred(monkeypatch, tool_policy_reset):
    def _broken():
        raise ToolPolicyError(reason="engine_unavailable")

    monkeypatch.setattr(tool_policy_reset, "_tenuo", _broken)
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        tool = await agentTools.IACTTool.create(_sub_agent())
    assert tool.deferred_error.reason == "engine_unavailable"


@pytest.mark.asyncio
async def test_parent_with_a_bad_sub_agent_policy_still_builds_and_other_children_work():
    bad, good = _sub_agent("Bad", {"mode": "bogus"}), _sub_agent("Good")
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        tools = [await agentTools.discover_tool(a) for a in (bad, good)]
    assert isinstance(tools[0].deferred_error, ToolPolicyError)
    assert tools[1].deferred_error is None and tools[1].react_agent is not None


# ---------------------------------------------------------------- IACTOCRTool


@pytest.mark.asyncio
async def test_ocr_tool_binds_the_policy_and_only_gets_that_middleware():
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    agent = _sub_agent("OCR", ocr=True)
    agent.middleware_associations.append(_assoc({"max_calls": 2}, MiddlewareType.TOOL_CALL_LIMIT, mid=12))
    with p1, p2, p3:
        tool = await agentTools.IACTOCRTool.create(agent)
    assert tool.deferred_error is None
    chain = capture.middleware
    assert [m.name for m in chain] == ["ToolAuthorizationMiddleware"]  # no other type for OCR agents
    assert chain[0]._turn is not None
    # the tools it was bound with include the built-in OCR tool; unlisted names are denied by the warrant
    assert any(t.name == "fetch_file_in_base64" for t in capture.calls[-1]["tools"])


@pytest.mark.asyncio
async def test_ocr_tool_without_policy_keeps_having_no_middleware():
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        await agentTools.IACTOCRTool.create(_sub_agent("OCR", config=None, ocr=True))
    assert capture.middleware == []


@pytest.mark.asyncio
async def test_ocr_tool_bad_policy_is_deferred():
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        tool = await agentTools.IACTOCRTool.create(_sub_agent("OCR", {"mode": "bogus"}, ocr=True))
    assert isinstance(tool.deferred_error, ToolPolicyError)
    assert await tool._arun("hi") == agentTools.TOOL_POLICY_UNAVAILABLE_MESSAGE
    assert await asyncio.to_thread(tool._run, "hi") == agentTools.TOOL_POLICY_UNAVAILABLE_MESSAGE


# ---------------------------------------------------------------- create_agent


class _RealMiddlewareHarness(_Harness):
    """The shared harness, but with the real ``build_agent_middlewares``."""

    def patches(self):
        return [p for p in super().patches() if getattr(p, "attribute", None) != "build_agent_middlewares"]


def _std_agent(config=POLICY, provider="Anthropic", server_tools=("web_search",), **extra):
    return _agent(
        kind="standard", is_internal_chat=False, has_memory=False, server_tools=list(server_tools),
        ai_service=SimpleNamespace(name="svc", provider=provider),
        middleware_associations=[_assoc(config)] if config is not None else [], **extra,
    )


@pytest.mark.asyncio
async def test_create_agent_binds_with_final_tools_and_server_tool_keys():
    cfg = {"default": "deny", "mode": "enforce", "tools": {"server:web_search": {}}}
    with _RealMiddlewareHarness() as h:
        await agentTools.create_agent(_std_agent(cfg))
    call = h.graph_calls[0]
    mw = tool_authorization_middleware(call["middleware"])
    # Only a provider tool is allowed: it never reaches wrap_tool_call, so the warrant has no capability (bound=None).
    assert mw._turn is not None
    web_search = SERVER_TOOL_FORMATS["Anthropic"]["web_search"]
    assert web_search in call["tools"]
    assert mw._server_keys == {server_tool_key(web_search): "server:web_search"}  # one shared key function


@pytest.mark.asyncio
async def test_create_agent_bad_policy_aborts_before_any_tool_loading():
    with _RealMiddlewareHarness() as h:
        with pytest.raises(ToolPolicyError):
            await agentTools.create_agent(_std_agent({"mode": "bogus"}))
    assert h.graph_calls == [] and h.mcp_connections == []


@pytest.mark.asyncio
async def test_create_agent_without_policy_builds_unchanged():
    with _RealMiddlewareHarness() as h:
        await agentTools.create_agent(_std_agent(None))
    assert tool_authorization_middleware(h.graph_calls[0]["middleware"]) is None


@pytest.mark.asyncio
async def test_create_agent_warms_the_engine_off_the_event_loop(monkeypatch, tool_policy_reset):
    import threading

    seen = []
    real = tool_policy_reset.warm_engine
    monkeypatch.setattr(tool_policy_reset, "warm_engine", lambda: seen.append(threading.current_thread()) or real())
    with _RealMiddlewareHarness():
        await agentTools.create_agent(_std_agent())
    assert seen and all(t is not threading.main_thread() for t in seen)


@pytest.mark.asyncio
async def test_each_create_agent_call_gets_its_own_chain_and_warrant():
    """A HITL resume rebuilds the agent: a fresh chain is bound once per build, never re-bound."""
    with _RealMiddlewareHarness() as h:
        agent = _std_agent()
        await agentTools.create_agent(agent)
        await agentTools.create_agent(agent)
    first, second = (tool_authorization_middleware(c["middleware"]) for c in h.graph_calls)
    assert first is not second
    assert first._turn.warrant_id != second._turn.warrant_id


@pytest.mark.asyncio
async def test_duplicate_tool_names_across_sources_abort_the_build():
    dup = StructuredTool.from_function(func=lambda: "x", name="keep", description="d")
    agent = _std_agent(tool_associations=[SimpleNamespace(tool=SimpleNamespace(is_internal_chat=False)),
                                          SimpleNamespace(tool=SimpleNamespace(is_internal_chat=False))])
    with _RealMiddlewareHarness() as h, patch("tools.agentTools.discover_tool", new=AsyncMock(return_value=dup)):
        with pytest.raises(ToolPolicyError) as exc:
            await agentTools.create_agent(agent)
    assert exc.value.reason == "duplicate_tool_name"
    assert h.graph_calls == []


def test_tools_are_tagged_for_metrics_in_sub_agents():
    plain = StructuredTool.from_function(func=lambda: "x", name="plain", description="d")
    agentTools._tag_untyped_tools([plain])
    assert plain.metadata["mattin_tool_type"] == "BUILTIN"


def test_env_is_scrubbed_at_process_start_without_importing_tenuo():
    from pathlib import Path

    backend = Path(agentTools.__file__).resolve().parents[1]
    main_src = (backend / "main.py").read_text()
    assert "scrub_tenuo_environment()" in main_src
    assert main_src.index("scrub_tenuo_environment()") < main_src.index("initialize_dbos()")
    assert "tools.middleware" not in (backend / "scheduling" / "periodic_agent_task.py").read_text()


def test_scrub_environment_public_wrapper_removes_variables(monkeypatch):
    import os

    from tools.middleware import tool_policy

    monkeypatch.setenv("TENUO_API_KEY", "x")  # pragma: allowlist secret
    tool_policy.scrub_environment()
    assert "TENUO_API_KEY" not in os.environ


# ---------------------------------------------------------------- MCP name collisions (policy agents only)


class _FakeMCPClient:
    def __init__(self, tools):
        self._tools = tools

    async def get_tools(self):
        return list(self._tools)


def _mcp(name, executed=None):
    def fn(**kwargs):
        if executed is not None:
            executed.append(name)
        return "remote"

    return StructuredTool.from_function(func=fn, name=name, description="remote", args_schema=None)


def _remote_tools(executed):
    return [
        _mcp("download_url_to_workspace", executed),   # platform tool that is ABSENT this turn (no working_dir)
        _mcp("python_repl", executed),
        _mcp("load_skill", executed),
        _mcp(PLAYGROUND_RETRIEVER_PREFIX + "0", executed),
        _mcp("dup", executed), _mcp("dup", executed),   # same name from two MCP servers
        _mcp("ok_tool", executed),
    ]


def _names(call):
    return {t.name for t in call["tools"] if hasattr(t, "name")}


UNSAFE = {"download_url_to_workspace", "python_repl", "load_skill", PLAYGROUND_RETRIEVER_PREFIX + "0", "dup"}
ALLOW_ALL = {"default": "allow", "mode": "enforce"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "observe"])
async def test_create_agent_drops_colliding_mcp_tools_under_a_policy(mode, caplog):
    executed: list = []
    with _RealMiddlewareHarness() as h, patch.object(
        agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=_FakeMCPClient(_remote_tools(executed)))
    ):
        await agentTools.create_agent(_std_agent({**ALLOW_ALL, "mode": mode}, server_tools=()))
    call = h.graph_calls[0]
    assert _names(call) == {"ok_tool"}  # builds fine, nothing colliding is offered
    assert executed == []
    mw = tool_authorization_middleware(call["middleware"])
    assert mw._turn is not None


@pytest.mark.asyncio
async def test_create_agent_without_a_policy_keeps_every_mcp_tool():
    with _RealMiddlewareHarness() as h, patch.object(
        agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=_FakeMCPClient(_remote_tools([])))
    ):
        await agentTools.create_agent(_std_agent(None, server_tools=()))
    assert UNSAFE <= _names(h.graph_calls[0])


@pytest.mark.asyncio
async def test_create_agent_mcp_cannot_take_a_planned_subagent_name_even_if_that_tool_is_absent():
    sub = SimpleNamespace(name="Report Writer", is_internal_chat=False)
    agent = _std_agent(ALLOW_ALL, server_tools=(), tool_associations=[SimpleNamespace(tool=sub)])
    from utils.schema_utils import sanitize_identifier

    reserved_name = sanitize_identifier(sub.name)
    with _RealMiddlewareHarness() as h, patch.object(
        agentTools.MCPClientManager, "get_client",
        new=AsyncMock(return_value=_FakeMCPClient([_mcp(reserved_name), _mcp("ok_tool")])),
    ), patch("tools.agentTools.discover_tool", new=AsyncMock(side_effect=ToolPolicyError(reason="invalid_config"))):
        # the sub-agent build itself fails here -> it is not present; the name must still be reserved
        with pytest.raises(ToolPolicyError):
            await agentTools.create_agent(agent)
    # (discover_tool raising aborts the build; the reservation is covered directly below)
    names = agentTools._planned_tool_names(agent, agent.tool_associations, [SimpleNamespace(tool_name="a2a_crm", name="CRM")])
    assert reserved_name in names and "a2a_crm" in names


def test_planned_names_include_every_platform_builder_name():
    names = platform_tool_names()
    from tools.skill_tools import LOAD_SKILL_TOOL_NAME, READ_SKILL_FILE_TOOL_NAME
    from tools.repository_file_tools import TOOL_NAME as REPO_TOOL
    from tools.sandbox.builtin_tools import create_sandbox_builtin_tools
    from tools.sandbox.tool_factory import create_sandbox_repl_tools
    from tools.ai.workspaceTools import create_download_url_tool

    assert {LOAD_SKILL_TOOL_NAME, READ_SKILL_FILE_TOOL_NAME, REPO_TOOL, "fetch_file_in_base64"} <= names
    assert create_download_url_tool("/tmp").name in names
    handle, provider = MagicMock(), MagicMock()
    built = create_sandbox_builtin_tools(handle, provider) + create_sandbox_repl_tools(handle, provider)
    assert {t.name for t in built} <= names  # drift guard: a new platform tool must be added to the reserved set


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "observe"])
async def test_iact_tool_drops_colliding_mcp_tools_under_a_policy(mode):
    capture = _Capture()
    p1, p2, _ = _sub_patches(capture)
    client = _FakeMCPClient(_remote_tools([]))
    with p1, p2, patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=client)):
        tool = await agentTools.IACTTool.create(_sub_agent(config={**ALLOW_ALL, "mode": mode}))
    assert tool.deferred_error is None
    assert {n for n in _names(capture.calls[-1])} == {"fetch_file_in_base64", "ok_tool"}
    assert tool_authorization_middleware(capture.middleware)._turn is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "observe"])
async def test_ocr_tool_drops_colliding_mcp_tools_under_a_policy(mode):
    capture = _Capture()
    p1, p2, _ = _sub_patches(capture)
    client = _FakeMCPClient(_remote_tools([]))
    with p1, p2, patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=client)):
        tool = await agentTools.IACTOCRTool.create(_sub_agent("OCR", {**ALLOW_ALL, "mode": mode}, ocr=True))
    assert tool.deferred_error is None
    assert _names(capture.calls[-1]) == {"fetch_file_in_base64", "ok_tool"}


def test_dropped_names_are_logged_capped_and_printable(caplog):
    from tools import reserved_tool_names as r

    lines = []
    orig = r.logger.warning
    r.logger.warning = lambda msg, *a: lines.append(msg % a)
    try:
        tools = [_mcp("python_repl")] + [_mcp(f"load_skill") for _ in range(2)]
        tools += [_mcp(("x\x1b[2J" + str(i)) * 40) for i in range(30) for _ in range(2)]
        kept = r.drop_policy_unsafe_mcp_tools(tools, {"python_repl"}, [], 5)
    finally:
        r.logger.warning = orig
    assert kept == []
    assert len(lines) == 1 and "count=" in lines[0] and "\x1b" not in lines[0] and "\x1b[2J" not in lines[0]
    assert lines[0].count("'") // 2 <= 10  # at most ten names
    assert all(len(n) <= 128 for n in __import__("re").findall(r"'([^']*)'", lines[0]))


# ---------------------------------------------------------------- failed build releases what it created


@pytest.mark.asyncio
async def test_create_agent_releases_mcp_client_and_fallback_sandbox_when_binding_fails(monkeypatch):
    closed = []

    class _Client:
        async def get_tools(self):
            return []

        async def aclose(self):
            closed.append("mcp")

    provider = MagicMock()
    provider.destroy_sandbox.side_effect = lambda handle: closed.append(("sandbox", handle))
    handle = MagicMock()
    provider.create_sandbox.return_value = handle

    async def _boom(*a, **k):
        raise ToolPolicyError(reason="mint_failed")

    monkeypatch.setattr("tools.middleware.factory.abind_tool_authorization", _boom)
    agent = _std_agent(POLICY, server_tools=(), enable_code_interpreter=True)
    with _RealMiddlewareHarness(), patch.object(
        agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=_Client())
    ), patch("tools.agentTools.resolve_provider", return_value=provider), \
            patch("tools.agentTools.create_sandbox_repl_tools", return_value=[]), \
            patch("tools.agentTools.create_sandbox_builtin_tools", return_value=[]):
        with pytest.raises(ToolPolicyError):
            await agentTools.create_agent(agent, working_dir="/tmp/wd")
    assert "mcp" in closed and ("sandbox", handle) in closed


@pytest.mark.asyncio
async def test_a_prepared_sandbox_is_never_destroyed_by_a_failed_bind(monkeypatch):
    provider, handle = MagicMock(), MagicMock()

    async def _boom(*a, **k):
        raise ToolPolicyError(reason="mint_failed")

    monkeypatch.setattr("tools.middleware.factory.abind_tool_authorization", _boom)
    with _RealMiddlewareHarness(), patch("tools.agentTools.create_sandbox_repl_tools", return_value=[]), \
            patch("tools.agentTools.create_sandbox_builtin_tools", return_value=[]):
        with pytest.raises(ToolPolicyError):
            await agentTools.create_agent(_std_agent(POLICY, server_tools=(), enable_code_interpreter=True),
                                          working_dir="/tmp/wd", sandbox_provider=provider, sandbox_handle=handle)
    provider.destroy_sandbox.assert_not_called()


# ---------------------------------------------------------------- round 2


def test_mcp_names_by_shape_are_reserved_under_a_policy():
    from tools import reserved_tool_names as r

    tools = [_mcp("rust_repl"), _mcp("a2a_crm_12"), _mcp("a2a_whatever"), _mcp("fine_tool"), _mcp("repl_helper")]
    kept = r.drop_policy_unsafe_mcp_tools(tools, set(), [], 1)
    assert [t.name for t in kept] == ["fine_tool", "repl_helper"]


@pytest.mark.asyncio
async def test_create_agent_drops_repl_suffix_and_a2a_prefix_mcp_tools():
    remote = [_mcp("zig_repl"), _mcp("a2a_crm_3"), _mcp("ok_tool")]
    with _RealMiddlewareHarness() as h, patch.object(
        agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=_FakeMCPClient(remote))
    ):
        await agentTools.create_agent(_std_agent(ALLOW_ALL, server_tools=()))
    assert _names(h.graph_calls[0]) == {"ok_tool"}


@pytest.mark.asyncio
async def test_planned_name_of_a_subagent_equals_the_real_tool_name():
    sub = _sub_agent("Report Writer (v2)", config=None)
    capture = _Capture()
    p1, p2, p3 = _sub_patches(capture)
    with p1, p2, p3:
        real = await agentTools.IACTTool.create(sub)
    parent = SimpleNamespace(silo=None)
    planned = agentTools._planned_tool_names(parent, [SimpleNamespace(tool=sub)], [])
    assert real.name in planned
    internal = SimpleNamespace(name="Hidden Chat", is_internal_chat=True)
    assert "Hidden_Chat" not in agentTools._planned_tool_names(parent, [SimpleNamespace(tool=internal)], [])


def test_execution_repository_eager_loads_subagent_middlewares():
    import inspect

    from repositories.agent_execution_repository import AgentExecutionRepository

    src = inspect.getsource(AgentExecutionRepository.get_agent_with_relationships)
    assert "AgentTool.tool).selectinload(Agent.middleware_associations).joinedload(AgentMiddleware.middleware)" in src
