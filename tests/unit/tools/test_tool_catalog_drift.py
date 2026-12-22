"""Drift guard: the names ``effective_tools`` plans are the names the real builders (``create_agent``, ``IACTTool``,
``IACTOCRTool``) build, with fake LLM / sandbox and no DB or network. Server (provider) tools are read from what the
builder really produced, not added by hand."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from models.agent import Agent, AgentTool
from models.ai_service import AIService
from models.ocr_agent import OCRAgent
from models.silo import Silo
from services.a2a_client.types import A2AConnectionSpec, AgentCardInfo
from services.tool_catalog_service import compute_effective_tools
from tools import agentTools
from tools.reserved_tool_names import platform_tool_names
from tools.retriever_tool_builder import build_retriever_tool_name
from tools.sandbox.builtin_tools import SANDBOX_BUILTIN_TOOL_NAMES, create_sandbox_builtin_tools
from tools.sandbox.tool_factory import KNOWN_REPL_LANGUAGES, create_sandbox_repl_tools, repl_tool_name
from tools.server_tools import SERVER_TOOL_FORMATS, server_tool_key, server_tool_policy_name
from utils.a2a_client_config import get_a2a_client_config

from tests.unit.tools._create_agent_harness import _agent, _Harness, _skill, _tool

pytestmark = pytest.mark.unit


# ------------------------------------------------------------------ builders' own constants


def _provider(languages):
    provider = MagicMock()
    provider.get_supported_languages.return_value = list(languages)
    return provider


def test_sandbox_builtin_names_match_the_created_tools():
    built = create_sandbox_builtin_tools(MagicMock(), _provider(["python", "bash"]))
    assert tuple(t.name for t in built) == SANDBOX_BUILTIN_TOOL_NAMES


def test_repl_namer_matches_the_created_tools_and_platform_names():
    provider = _provider(KNOWN_REPL_LANGUAGES)
    built = create_sandbox_repl_tools(MagicMock(), provider)
    assert [t.name for t in built] == [repl_tool_name(lang) for lang in KNOWN_REPL_LANGUAGES]
    assert {t.name for t in built} <= platform_tool_names()
    assert all(repl_tool_name(lang) == agentTools._tool_name_for_language(lang) for lang in KNOWN_REPL_LANGUAGES)


# ------------------------------------------------------------------ helpers


def _real_names(tools, provider):
    by_key = {server_tool_key(d): server_tool_policy_name(n) for n, d in SERVER_TOOL_FORMATS.get(provider, {}).items()}
    return {by_key[server_tool_key(t)] if isinstance(t, dict) else t.name for t in tools}


def _orm_sub_agent(name="Sub Agent", ocr=False, **over):
    sub = (OCRAgent if ocr else Agent)(name=name, description="d", system_prompt="")
    if ocr:
        sub.type = "ocr_agent"
    sub.agent_id = over.pop("agent_id", 11)
    sub.app_id = 1
    sub.kind = "standard"
    sub.ai_service = AIService(name="svc", provider="OpenAI", description="m", api_key="k")  # pragma: allowlist secret
    for key, value in over.items():
        setattr(sub, key, value)
    return sub


def _spec(connection_id, name="Remote", tool_name="a2a_remote"):
    return A2AConnectionSpec(
        connection_id=connection_id, app_id=1, name=name, tool_name=tool_name,
        card_info=AgentCardInfo(name=name, description="d"), rpc_url="https://agent.example.com/rpc",
        rpc_binding="JSONRPC", verified=True)


def _root(specs=(), **over):
    over.setdefault("a2a_associations", [
        NS(connection=NS(id=sp.connection_id, app_id=1, name=sp.name, tool_name=sp.tool_name)) for sp in specs])
    over.setdefault("kind", "standard")
    over.setdefault("is_internal_chat", False)
    over.setdefault("type", "agent")
    over.setdefault("has_memory", False)
    over.setdefault("ai_service", NS(name="svc", provider="OpenAI"))
    return _agent(**over)


async def _build_root(agent, tmp_path, *, specs=(), a2a_enabled=True, sandbox=False):  # agent built with the same specs
    """Run the real ``create_agent``; returns (names it built, names ``effective_tools`` plans for the root)."""
    captured = {}
    cfg = replace(get_a2a_client_config(), enabled=a2a_enabled)
    provider = _provider([*KNOWN_REPL_LANGUAGES]) if sandbox else None
    if sandbox:
        provider.create_sandbox.return_value = MagicMock()
    with _Harness(), \
            patch("tools.agentTools.create_langchain_agent", side_effect=lambda **kw: captured.update(kw) or MagicMock()), \
            patch("tools.agentTools.get_retriever_tool", side_effect=lambda s, *a, **k: _tool(build_retriever_tool_name(s))), \
            patch("tools.agentTools.create_skill_file_reader_tool", return_value=_tool("read_skill_file")), \
            patch("tools.agentTools.get_llm", return_value=MagicMock(profile=None)), \
            patch("tools.agentTools.load_specs_for_agent", return_value=list(specs)), \
            patch("tools.agentTools.get_a2a_client_config", return_value=cfg), \
            patch("services.a2a_client.tool_factory.get_a2a_client_config", return_value=cfg), \
            patch("services.a2a_client.runtime_specs.usability_of_row", return_value=(True, None)), \
            patch("utils.a2a_client_config.get_a2a_client_config", return_value=cfg), \
            patch("tools.agentTools.resolve_provider", return_value=provider):
        await agentTools.create_agent(agent, working_dir=str(tmp_path), conversation_id=5)
        planned = {t.name for t in compute_effective_tools(agent).tools if "root" in t.contexts}
    return _real_names(captured["tools"], agent.ai_service.provider), planned


def _silo(repo=True):
    return NS(silo_id=3, name="My Docs", metadata_definition=None, vector_db_type="PGVECTOR",
              repository=[NS(repository_id=21)] if repo else [])


# ------------------------------------------------------------------ create_agent


@pytest.mark.asyncio
async def test_full_agent_with_sub_agent_silo_repository_skills_and_server_tool(tmp_path):
    agent = _root(server_tools=["web_search"], silo_id=3, silo=_silo(),
                  tool_associations=[AgentTool(tool=_orm_sub_agent())],
                  skill_associations=[NS(skill=_skill(1, "alpha"))])
    real, planned = await _build_root(agent, tmp_path)
    assert "server:web_search" in real and "get_repository_file" in real and "Sub_Agent" in real
    assert planned == real


@pytest.mark.asyncio
async def test_unsupported_server_tool_is_not_planned(tmp_path):
    agent = _root(ai_service=NS(name="svc", provider="Anthropic"), server_tools=["web_search", "image_generation"])
    real, planned = await _build_root(agent, tmp_path)
    assert real >= {"server:web_search"} and "server:image_generation" not in real
    assert planned == real


@pytest.mark.asyncio
async def test_internal_chat_sub_agent_is_skipped(tmp_path):
    hidden = NS(name="Hidden", is_internal_chat=True, agent_id=99)
    real, planned = await _build_root(_root(tool_associations=[NS(tool=hidden)]), tmp_path)
    assert "Hidden" not in real and planned == real


@pytest.mark.asyncio
async def test_silo_without_repository_and_no_skills(tmp_path):
    real, planned = await _build_root(_root(silo_id=3, silo=_silo(repo=False)), tmp_path)
    assert "get_repository_file" not in real and "load_skill" not in real and planned == real


@pytest.mark.asyncio
async def test_a2a_name_collision_gets_the_id_suffix(tmp_path):
    specs = [_spec(1, "X", "a2a_x"), _spec(2, "X", "a2a_x")]
    real, planned = await _build_root(_root(specs), tmp_path, specs=specs)
    assert {"a2a_x", "a2a_x_2"} <= real and planned == real


@pytest.mark.asyncio
async def test_a2a_tool_colliding_with_a_skill_tool_name(tmp_path):
    specs = [_spec(1, "Skill", "load_skill")]
    agent = _root(specs, skill_associations=[NS(skill=_skill(1, "alpha"))])
    real, planned = await _build_root(agent, tmp_path, specs=specs)
    assert "load_skill_1" in real and planned == real


@pytest.mark.asyncio
async def test_a2a_kill_switch_off(tmp_path):
    specs = [_spec(1)]
    real, planned = await _build_root(_root(specs), tmp_path, specs=specs, a2a_enabled=False)
    assert "a2a_remote" not in real and planned == real


@pytest.mark.asyncio
async def test_code_interpreter_with_a_fake_sandbox_provider(tmp_path):
    agent = _root(enable_code_interpreter=True)
    real, planned = await _build_root(agent, tmp_path, sandbox=True)
    assert set(SANDBOX_BUILTIN_TOOL_NAMES) | {repl_tool_name(lang) for lang in KNOWN_REPL_LANGUAGES} <= real
    assert planned == real


# ------------------------------------------------------------------ sub-agent and OCR paths


def _graph_capture():
    captured = {}
    return captured, patch("tools.agentTools.create_langchain_agent",
                           side_effect=lambda **kw: captured.update(kw) or MagicMock())


@pytest.mark.asyncio
async def test_sub_agent_context_matches_iact_tool():
    nested = _orm_sub_agent("Nested", agent_id=12)
    sub = _orm_sub_agent("Worker", is_tool=True, silo_id=3, silo=Silo(silo_id=3, name="My Docs"),
                         tool_associations=[AgentTool(tool=nested)], enable_code_interpreter=False)
    sub.a2a_associations = []
    captured, graph = _graph_capture()
    with graph, patch("tools.agentTools.get_llm", return_value=MagicMock(profile=None)), \
            patch("tools.agentTools.get_retriever_tool", side_effect=lambda s, *a, **k: _tool(build_retriever_tool_name(s))), \
            patch("tools.agentTools._load_a2a_specs", new=AsyncMock(return_value=[])), \
            patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=None)):
        await agentTools.IACTTool.create(sub)
    real = {t.name for t in captured["tools"]}
    planned = {t.name for t in compute_effective_tools(sub).tools if "sub_agent" in t.contexts}
    assert {"fetch_file_in_base64", "Nested", "search_my_docs_3"} <= real
    assert planned == real


@pytest.mark.asyncio
async def test_ocr_agent_with_a_sub_agent_matches_iact_ocr_tool():
    ocr = _orm_sub_agent("OCR", ocr=True, agent_id=13, tool_associations=[AgentTool(tool=_orm_sub_agent("Nested", agent_id=12))])
    ocr.a2a_associations = []
    captured, graph = _graph_capture()
    with graph, patch("tools.agentTools.get_llm", return_value=MagicMock(profile=None)), \
            patch("tools.agentTools._load_a2a_specs", new=AsyncMock(return_value=[])), \
            patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=None)):
        await agentTools.IACTOCRTool.create(ocr)
    real = {t.name for t in captured["tools"]}
    assert real == {"fetch_file_in_base64", "Nested"}
    assert {t.name for t in compute_effective_tools(ocr).tools} == real
