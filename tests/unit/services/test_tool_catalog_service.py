"""ToolCatalogService: platform catalog and effective tools (DB and repositories mocked)."""
from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import pytest

from models.middleware import MiddlewareType
from services.tool_catalog_service import ToolCatalogService, compute_effective_tools
from tools.sandbox.builtin_tools import SANDBOX_BUILTIN_TOOL_NAMES
from utils.error_handlers import NotFoundError
from utils.tool_policy_errors import ToolPolicyError

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean():
    import tenuo.config
    from tools.middleware import tool_policy

    tool_policy.reset_for_tests()
    yield
    tool_policy.reset_for_tests()
    tenuo.config.reset_config()


def _mw(config, mw_type=MiddlewareType.TOOL_AUTHORIZATION, mid=9, name="Policy"):
    return NS(middleware=NS(middleware_id=mid, name=name, middleware_type=mw_type, config=config))


def _agent(**over):
    attrs = dict(
        agent_id=5, app_id=1, type="agent", kind="standard", is_internal_chat=False,
        ai_service=NS(provider="OpenAI"), server_tools=[], tool_associations=[], silo_id=None, silo=None,
        skill_associations=[], mcp_associations=[], a2a_associations=[], middleware_associations=[],
        enable_code_interpreter=False,
    )
    attrs.update(over)
    return NS(**attrs)


def _sub(name):
    return NS(tool=NS(name=name, is_internal_chat=False))


def _by_name(resp):
    return {t.name: t for t in resp.tools}


class TestStatuses:
    def test_allowed_restricted_denied_and_hitl(self):
        policy = {"default": "deny", "mode": "enforce", "tools": {
            "Helper": {}, "download_url_to_workspace": {"args": {"url": {"type": "pattern", "pattern": "^https://"}}},
        }}
        hitl = {"interrupt_on": {"Helper": {"allowed_decisions": ["approve", "reject"]}}}
        agent = _agent(
            tool_associations=[_sub("Helper"), _sub("Other")],
            middleware_associations=[_mw(policy), _mw(hitl, MiddlewareType.HUMAN_IN_THE_LOOP, mid=10)],
        )
        r = compute_effective_tools(agent)
        tools = _by_name(r)
        assert r.policy_status == "valid"
        assert (r.policy.middleware_id, r.policy.mode, r.policy.default) == (9, "enforce", "deny")
        assert tools["Helper"].status == "allowed" and tools["Helper"].hitl is True and tools["Helper"].group == "agent"
        assert tools["download_url_to_workspace"].status == "restricted"
        assert tools["Other"].status == "denied" and tools["Other"].hitl is False

    def test_denied_tool_can_still_need_approval(self):
        policy = {"default": "deny", "mode": "enforce", "tools": {"Helper": {}}}
        hitl = {"interrupt_on": {"Other": {"allowed_decisions": ["approve", "reject"]}}}
        agent = _agent(tool_associations=[_sub("Helper"), _sub("Other")],
                       middleware_associations=[_mw(policy), _mw(hitl, MiddlewareType.HUMAN_IN_THE_LOOP, mid=10)])
        other = _by_name(compute_effective_tools(agent))["Other"]
        assert (other.status, other.hitl) == ("denied", True)

    def test_default_allow_offers_everything(self):
        agent = _agent(tool_associations=[_sub("Helper")],
                       middleware_associations=[_mw({"default": "allow", "mode": "observe", "tools": {}})])
        assert {t.status for t in compute_effective_tools(agent).tools} == {"allowed"}

    def test_no_policy_has_no_status(self):
        r = compute_effective_tools(_agent(tool_associations=[_sub("Helper")]))
        assert r.policy is None and r.policy_status == "none"
        assert all(t.status is None for t in r.tools)

    def test_invalid_policy(self):
        r = compute_effective_tools(_agent(middleware_associations=[_mw({"mode": "bogus"})]))
        assert r.policy_status == "invalid" and r.policy.middleware_id == 9 and r.policy.mode is None
        assert all(t.status is None for t in r.tools) and r.orphan_rules == []

    def test_engine_unavailable_is_not_reported_as_invalid(self):
        with patch("tools.middleware.factory.parse_middleware_config",
                   side_effect=ToolPolicyError(reason="engine_unavailable")):
            r = compute_effective_tools(_agent(middleware_associations=[_mw({"default": "allow"})]))
        assert r.policy_status == "unavailable" and r.policy.mode is None


class TestObserveMode:
    def test_statuses_are_computed_and_mode_says_nothing_is_blocked(self):
        policy = {"default": "deny", "mode": "observe", "tools": {"Helper": {}}}
        agent = _agent(tool_associations=[_sub("Helper"), _sub("Other")], middleware_associations=[_mw(policy)])
        r = compute_effective_tools(agent)
        assert r.policy.mode == "observe"
        assert _by_name(r)["Other"].status == "denied" and _by_name(r)["Helper"].status == "allowed"


class TestRules:
    POLICY = {"default": "deny", "mode": "observe", "tools": {
        "Helper": {}, "ghost": {}, "Bash": {}, "server:web_search": {}, "server:nope": {}}}

    def test_orphan_rules_without_mcp(self):
        agent = _agent(tool_associations=[_sub("Helper")], server_tools=["web_search"],
                       middleware_associations=[_mw(self.POLICY)])
        r = compute_effective_tools(agent)
        assert r.orphan_rules == ["Bash", "ghost", "server:nope"] and r.unverified_rules == []
        assert _by_name(r)["server:web_search"].status == "allowed"

    def test_unverified_rules_with_mcp(self):
        mcp = [NS(mcp=NS(config_id=4, name="Docs", url="https://secret", headers={"a": "b"}))]
        agent = _agent(tool_associations=[_sub("Helper")], server_tools=["web_search"], mcp_associations=mcp,
                       middleware_associations=[_mw(self.POLICY)])
        r = compute_effective_tools(agent)
        # MCP tools cannot take platform (Bash) or server: names: those stay orphan.
        assert r.unverified_rules == ["ghost"]
        assert r.orphan_rules == ["Bash", "server:nope"]
        assert r.reserved_rule_names == ["Bash", "server:nope"]  # only rules that match no tool of the agent
        assert [m.model_dump() for m in r.mcp_configs] == [{"config_id": 4, "name": "Docs"}]
        assert "secret" not in r.model_dump_json()


class TestPlannedNames:
    def test_server_tools_per_provider(self):
        for provider, expected in [("OpenAI", {"server:web_search", "server:code_interpreter"}),
                                   ("Anthropic", {"server:web_search"}), ("MistralAI", set())]:
            agent = _agent(ai_service=NS(provider=provider), server_tools=["web_search", "code_interpreter"])
            if provider == "Anthropic":
                agent.server_tools = ["web_search", "image_generation"]
            names = {t.name for t in compute_effective_tools(agent).tools if t.group == "server"}
            assert names == expected

    def test_code_interpreter_lists_sandbox_and_repl_tools(self):
        names = {t.name for t in compute_effective_tools(_agent(enable_code_interpreter=True)).tools}
        assert set(SANDBOX_BUILTIN_TOOL_NAMES) <= names and {"python_repl", "bash_repl"} <= names

    def test_silo_repository_and_skills(self):
        silo = NS(silo_id=8, name="Docs Silo", repository=[NS(repository_id=3)])
        skill = NS(skill_id=1, app_id=1, name="s", is_enabled=True)
        agent = _agent(silo_id=8, silo=silo, skill_associations=[NS(skill=skill)])
        names = [t.name for t in compute_effective_tools(agent).tools]
        assert {"search_docs_silo_8", "get_repository_file", "load_skill", "read_skill_file"} <= set(names)

    def test_silo_without_repository_has_no_file_tool(self):
        agent = _agent(silo_id=8, silo=NS(silo_id=8, name="x", repository=[]))
        assert "get_repository_file" not in {t.name for t in compute_effective_tools(agent).tools}

    def test_internal_chat_sub_agent_is_skipped_and_duplicates_listed_once(self):
        agent = _agent(tool_associations=[
            _sub("Helper"), _sub("Helper"), NS(tool=NS(name="Hidden", is_internal_chat=True))])
        names = [t.name for t in compute_effective_tools(agent).tools]
        assert names.count("Helper") == 1 and "Hidden" not in names

    def test_ocr_agent_has_the_file_tool_and_its_sub_agents_only(self):
        agent = _agent(type="ocr_agent", server_tools=["web_search"], enable_code_interpreter=True,
                       tool_associations=[_sub("Helper"), NS(tool=NS(name="Hidden", is_internal_chat=True))])
        assert [(t.name, t.group) for t in compute_effective_tools(agent).tools] == [
            ("fetch_file_in_base64", "platform"), ("Helper", "agent")]

    def test_sub_agent_context_adds_its_own_tool_set(self):
        silo = NS(silo_id=8, name="Docs", repository=[NS(repository_id=3)])
        agent = _agent(is_tool=True, silo_id=8, silo=silo, enable_code_interpreter=True, server_tools=["web_search"])
        tools = _by_name(compute_effective_tools(agent))
        assert tools["fetch_file_in_base64"].contexts == ["sub_agent"]  # not built for the root agent
        assert tools["download_url_to_workspace"].contexts == ["root"]
        assert tools["search_docs_8"].contexts == ["root", "sub_agent"]
        assert tools["python_repl"].contexts == ["root", "sub_agent"]
        assert tools["Bash"].contexts == ["root"] and tools["server:web_search"].contexts == ["root"]

    def test_not_a_tool_has_only_the_root_context(self):
        assert {tuple(t.contexts) for t in compute_effective_tools(_agent()).tools} == {("root",)}

    def test_rule_on_a_sub_agent_context_tool_is_not_orphan(self):
        agent = _agent(is_tool=True, middleware_associations=[
            _mw({"default": "deny", "mode": "observe", "tools": {"fetch_file_in_base64": {}}})])
        assert compute_effective_tools(agent).orphan_rules == []

    def test_a2a_tools_use_usable_connections_only(self):
        def conn(i, name, usable=True):
            return NS(connection=NS(id=i, app_id=1, name=name, tool_name=f"a2a_{name}", usable=usable))

        agent = _agent(a2a_associations=[conn(2, "b"), conn(1, "a"), conn(3, "c", usable=False)])
        with patch("services.a2a_client.runtime_specs.usability_of_row", side_effect=lambda c: (c.usable, None)), \
                patch("utils.a2a_client_config.get_a2a_client_config", return_value=NS(enabled=True)):
            names = [t.name for t in compute_effective_tools(agent).tools if t.group == "a2a"]
        assert names == ["a2a_a", "a2a_b"]

    def test_a2a_rule_with_kill_switch_off_is_orphan_and_reserved_not_unverified(self):
        agent = _agent(
            a2a_associations=[NS(connection=NS(id=1, app_id=1, name="a", tool_name="a2a_a"))],
            mcp_associations=[NS(mcp=NS(config_id=4, name="Docs"))],
            middleware_associations=[_mw({"default": "deny", "mode": "observe", "tools": {"a2a_a": {}}})])
        with patch("utils.a2a_client_config.get_a2a_client_config", return_value=NS(enabled=False)):
            r = compute_effective_tools(agent)
        assert r.orphan_rules == ["a2a_a"] and r.reserved_rule_names == ["a2a_a"] and r.unverified_rules == []

    def test_a2a_name_collision_gets_the_id_suffix(self):
        def conn(i):
            return NS(connection=NS(id=i, app_id=1, name="x", tool_name="a2a_x"))

        agent = _agent(a2a_associations=[conn(2), conn(1)])
        with patch("services.a2a_client.runtime_specs.usability_of_row", return_value=(True, None)), \
                patch("utils.a2a_client_config.get_a2a_client_config", return_value=NS(enabled=True)):
            names = [t.name for t in compute_effective_tools(agent).tools if t.group == "a2a"]
        assert names == ["a2a_x", "a2a_x_2"]

    def test_a2a_disabled_kill_switch(self):
        agent = _agent(a2a_associations=[NS(connection=NS(id=1, app_id=1, name="a", tool_name="a2a_a"))])
        with patch("utils.a2a_client_config.get_a2a_client_config", return_value=NS(enabled=False)):
            assert [t for t in compute_effective_tools(agent).tools if t.group == "a2a"] == []


class TestService:
    def test_missing_other_app_or_internal_chat_agent_is_404(self):
        with patch("services.tool_catalog_service.AgentExecutionRepository.get_agent_for_tool_catalog",
                   return_value=None) as get:
            with pytest.raises(NotFoundError) as exc:
                ToolCatalogService.effective_tools(MagicMock(), 1, 99)
        get.assert_called_once()
        assert exc.value.status_code == 404

    def test_effective_tools_uses_the_scoped_loader(self):
        db = MagicMock()
        with patch("services.tool_catalog_service.AgentExecutionRepository.get_agent_for_tool_catalog",
                   return_value=_agent()) as get:
            r = ToolCatalogService.effective_tools(db, 1, 5)
        get.assert_called_once_with(db, 1, 5)
        assert r.agent_id == 5

    def test_catalog_contents_and_one_silo_query(self):
        db = MagicMock()
        silos = [NS(silo_id=3, name="Docs"), NS(silo_id=4, name="")]
        with patch("services.tool_catalog_service.SiloRepository.get_visible_id_names", return_value=silos) as q:
            r = ToolCatalogService.platform_catalog(db, 7)
        q.assert_called_once_with(7, db)  # visible_clause inside: temp silos never reach the catalog
        tools = _by_name(r)
        assert {"search_docs_3", "search_silo_4", "get_repository_file", "load_skill", "read_skill_file",
                "download_url_to_workspace", "playground_content_retriever_0", "fetch_file_in_base64",
                "python_repl", *SANDBOX_BUILTIN_TOOL_NAMES} <= set(tools)
        assert tools["server:web_search"].group == "server" and "server:code_interpreter" in tools
        assert tools["search_docs_3"].args_schema is None
        assert [t.name for t in r.tools if t.group == "platform"].count("playground_content_retriever_0") == 1

    def test_every_static_catalog_tool_with_an_input_model_has_a_schema(self):
        from tools.sandbox.builtin_tools import SANDBOX_BUILTIN_TOOL_NAMES

        with patch("services.tool_catalog_service.SiloRepository.get_visible_id_names", return_value=[]):
            tools = _by_name(ToolCatalogService.platform_catalog(MagicMock(), 1))
        for name in (*SANDBOX_BUILTIN_TOOL_NAMES, "get_repository_file", "fetch_file_in_base64",
                     "download_url_to_workspace"):
            assert tools[name].args_schema is not None, name
        for name in ("load_skill", "read_skill_file", "python_repl", "playground_content_retriever_0"):
            assert tools[name].args_schema is None

    def test_schema_failures_are_not_cached(self):
        from services import tool_catalog_service as svc

        svc._STATIC_SCHEMA_CACHE.clear()
        with patch.object(svc, "_args_schema", return_value=None):
            assert svc._static_args_schemas()["Bash"] is None
        assert "Bash" not in svc._STATIC_SCHEMA_CACHE
        assert svc._static_args_schemas()["Bash"] is not None

    def test_catalog_argument_names_are_python_field_names(self):
        with patch("services.tool_catalog_service.SiloRepository.get_visible_id_names", return_value=[]):
            tools = _by_name(ToolCatalogService.platform_catalog(MagicMock(), 1))
        grep = tools["Grep"].args_schema
        assert "case_insensitive" in grep["properties"] and "-i" not in grep["properties"]
        assert "pattern" in grep["required"]
        assert tools["fetch_file_in_base64"].args_schema["properties"] == {"file_path": {"type": "string"}}
        assert set(tools["download_url_to_workspace"].args_schema["properties"]) == {"url", "filename"}
        assert "file" in tools["get_repository_file"].args_schema["properties"]
