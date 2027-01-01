"""Shared harness of the create_agent unit tests (fake LLM / MCP / graph)."""

import asyncio
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.tools import StructuredTool
from services.internal_chat.resolved_config import McpConnectionSpec, ResolvedChatConfig
from tools import agentTools


class WatchedAgent(SimpleNamespace):
    """Agent stand-in that fails on any attribute assignment after construction."""

    def __init__(self, **kw):
        super().__init__(**kw)
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AssertionError(f"agent mutated: {name}")
        super().__setattr__(name, value)


def _agent(**over):
    attrs = dict(
        agent_id=7,
        app_id=1,
        kind="internal_chat",
        is_internal_chat=True,
        has_memory=True,
        enable_code_interpreter=False,
        system_prompt="AGENT PROMPT",
        output_parser_id=None,
        exposed_chat_filters=[],
        middleware_associations=[],
        tool_associations=[],
        server_tools=["web_search"],
        ai_service=None,
        vision_service_rel=None,
        silo_id=None,
        silo=None,
        skill_associations=[],
        mcp_associations=[],
        skill_router_enabled=False,
        temperature=0.5,
        rag_k=5,
        rag_search_type="similarity",
        rag_score_threshold=None,
        rag_fixed_filters=None,
        rag_max_retrieval_calls=None,
    )
    attrs.update(over)
    return WatchedAgent(**attrs)


def _skill(skill_id, name):
    return SimpleNamespace(
        skill_id=skill_id,
        name=name,
        content=f"content {name}",
        description=f"d {name}",
        is_enabled=True,
        app_id=1,
    )


def _spec(config_id, server, headers=None):
    conn = {
        server: {
            "url": f"https://{server}.example/mcp",
            "transport": "streamable_http",
            "headers": dict(headers or {}),
        }
    }
    return McpConnectionSpec(config_id, server, MappingProxyType(conn), True)


def _config(tag, *, silo=True):
    return ResolvedChatConfig(
        app_id=1,
        ai_service=SimpleNamespace(name=f"svc-{tag}", provider="OpenAI"),
        ai_service_id=1,
        ai_service_name=f"svc-{tag}",
        ai_service_is_system=False,
        ai_service_provider="OpenAI",
        ai_service_model=f"model-{tag}",
        silo=SimpleNamespace(
            silo_id=ord(tag),
            name=f"silo-{tag}",
            metadata_definition=None,
            vector_db_type="PGVECTOR",
        )
        if silo
        else None,
        silo_id=ord(tag) if silo else None,
        silo_name=f"silo-{tag}" if silo else None,
        skills=(_skill(ord(tag), f"skill-{tag}"),),
        skill_ids=(ord(tag),),
        skill_names=(f"skill-{tag}",),
        mcp_connections=(_spec(ord(tag), f"mcp{tag}"),),
        mcp_config_ids=(ord(tag),),
        mcp_config_names=(f"mcp{tag}",),
        system_prompt=f"PROMPT-{tag}",
    )


def _tool(name):
    return StructuredTool.from_function(
        func=lambda q="": name, name=name, description=name
    )


class _Harness:
    def __init__(self):
        self.graph_calls = []
        self.llm_services = []
        self.mcp_connections = []
        self.retriever_silos = []
        self.agent_silos = {}  # agent_id -> [AttachedSilo], what load_agent_silos returns
        self.skill_loader_names = []
        self.middleware_llms = []
        self.mcp_entered = None  # asyncio.Barrier proving turns overlap (set by tests)

    def patches(self):
        h = self

        def fake_llm_from_service(service, temperature=None, is_vision=False):
            h.llm_services.append(service)
            return SimpleNamespace(tag=service.name)

        def fake_graph(**kw):
            h.graph_calls.append(kw)
            return MagicMock()

        class FakeMCP:
            def __init__(self, connections=None, **_):
                h.mcp_connections.append(connections)
                self._c = connections

            async def get_tools(self):
                if h.mcp_entered is not None:
                    await asyncio.wait_for(h.mcp_entered.wait(), timeout=5)
                await asyncio.sleep(0)
                return [_tool("mcp_" + "_".join(self._c))]

        def fake_retriever(silo, *a, **k):
            h.retriever_silos.append(silo)
            return _tool(f"retriever_{silo.name}")

        def fake_loader(snapshots, **kw):
            h.skill_loader_names.append([s.name for s in snapshots])
            return _tool("load_skill")

        def fake_middlewares(agent, llm, *a, **k):
            h.middleware_llms.append(llm)
            return []

        return [
            patch(
                "tools.aiServiceTools.create_llm_from_service",
                side_effect=fake_llm_from_service,
            ),
            patch("tools.agentTools.create_langchain_agent", side_effect=fake_graph),
            patch("tools.agentTools.get_retriever_tool", side_effect=fake_retriever),
            patch("tools.agentTools.load_agent_silos", side_effect=lambda agent_id: h.agent_silos),
            patch("tools.agentTools.MultiServerMCPClient", FakeMCP),
            patch("tools.agentTools.create_skill_loader_tool", side_effect=fake_loader),
            patch("tools.agentTools.create_skill_file_reader_tool", return_value=None),
            patch(
                "services.skill_package_service.build_skill_tool_providers",
                return_value=(None, None, None),
            ),
            patch(
                "tools.middleware.factory.build_agent_middlewares",
                side_effect=fake_middlewares,
            ),
            patch.object(
                agentTools.CheckpointerCacheService,
                "get_async_checkpointer",
                new=AsyncMock(return_value=MagicMock()),
            ),
        ]

    def __enter__(self):
        for p in self.patches():
            p.start()
        return self

    def __exit__(self, *exc):
        patch.stopall()
