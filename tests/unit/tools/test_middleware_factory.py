"""Unit tests for the agent middleware chain: summarization defaults and agents used as tools."""
from types import SimpleNamespace

from langchain.agents.middleware import HumanInTheLoopMiddleware, SummarizationMiddleware
from langchain_core.language_models.fake_chat_models import FakeListChatModel

import pytest

from models.middleware import MiddlewareType
from utils.tool_policy_errors import ToolPolicyError
from tools.middleware.factory import (
    SUMMARY_PROMPT_OVERHEAD_TOKENS,
    build_agent_middlewares,
    default_trigger_tokens,
    tools_needing_approval,
)
from tools.middleware.factory import tool_authorization_middleware  # noqa: E402


def _llm(max_input_tokens=None):
    profile = {"max_input_tokens": max_input_tokens} if max_input_tokens else None
    return FakeListChatModel(responses=["ok"], profile=profile)


def _agent(has_memory=True, summarization_config=None, approval_config=None):
    associations = []
    if summarization_config is not None:
        middleware = SimpleNamespace(
            middleware_id=1, middleware_type=MiddlewareType.SUMMARIZATION, config=summarization_config,
        )
        associations.append(SimpleNamespace(middleware=middleware))
    if approval_config is not None:
        middleware = SimpleNamespace(
            middleware_id=2, middleware_type=MiddlewareType.HUMAN_IN_THE_LOOP, config=approval_config,
        )
        associations.append(SimpleNamespace(middleware=middleware))
    return SimpleNamespace(agent_id=1, has_memory=has_memory, middleware_associations=associations, app=None)


def _summarization(chain):
    return next((m for m in chain if isinstance(m, SummarizationMiddleware)), None)


class TestDefaultTriggerTokens:
    def test_uses_85_percent_of_the_model_window(self):
        assert default_trigger_tokens(_llm(128_000)) == 108_800

    def test_caps_long_context_models(self):
        assert default_trigger_tokens(_llm(1_047_576)) == 150_000

    def test_falls_back_without_a_model_profile(self):
        assert default_trigger_tokens(_llm()) == 32_000


class TestDefaultSummarization:
    def test_agent_with_memory_gets_the_defaults(self):
        middleware = _summarization(build_agent_middlewares(_agent(), _llm(128_000)))

        assert middleware.trigger == ("tokens", 108_800)
        assert middleware.keep == ("messages", 20)
        # Bounded by the summary model's WINDOW minus the prompt overhead (never by the trigger).
        assert middleware.trim_tokens_to_summarize == 128_000 - SUMMARY_PROMPT_OVERHEAD_TOKENS

    def test_agent_without_memory_gets_none(self):
        assert build_agent_middlewares(_agent(has_memory=False), _llm(128_000)) == []


class TestAttachedSummarization:
    def test_explicit_values_are_used(self):
        config = {"trigger_tokens": 8000, "keep_messages": 6, "trim_tokens": 4000}
        middleware = _summarization(build_agent_middlewares(_agent(summarization_config=config), _llm(128_000)))

        assert middleware.trigger == ("tokens", 8000)
        assert middleware.keep == ("messages", 6)
        assert middleware.trim_tokens_to_summarize == 4000

    def test_empty_trigger_and_trim_use_the_defaults(self):
        config = {"trigger_tokens": None, "keep_messages": 10, "trim_tokens": None}
        middleware = _summarization(build_agent_middlewares(_agent(summarization_config=config), _llm(200_000)))

        assert middleware.trigger == ("tokens", 150_000)
        assert middleware.trim_tokens_to_summarize == 200_000 - SUMMARY_PROMPT_OVERHEAD_TOKENS


class TestAgentUsedAsTool:
    APPROVAL = {"interrupt_on": {"delete_file": {"allowed_decisions": ["approve", "reject"]}}}

    def test_human_approval_is_left_out_when_the_run_cannot_pause(self):
        agent = _agent(approval_config=self.APPROVAL)

        with_approval = build_agent_middlewares(agent, _llm(128_000))
        without_approval = build_agent_middlewares(agent, _llm(128_000), include_human_approval=False)

        assert any(isinstance(m, HumanInTheLoopMiddleware) for m in with_approval)
        assert not any(isinstance(m, HumanInTheLoopMiddleware) for m in without_approval)

    def test_tools_needing_approval(self):
        assert tools_needing_approval(_agent(approval_config=self.APPROVAL)) == {"delete_file"}
        assert tools_needing_approval(_agent()) == set()


@pytest.fixture
def tool_policy_reset():
    from tools.middleware import tool_policy

    tool_policy.reset_for_tests()
    yield tool_policy
    tool_policy.reset_for_tests()


@pytest.fixture
def logtext():
    """Text of everything the factory and the tool_policy loggers emit (the app loggers do not propagate)."""
    import logging

    from tools.middleware import factory, tool_authorization

    class _H(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.lines = []

        def emit(self, record):
            self.lines.append(record.getMessage())

    handler = _H()
    loggers = [factory.logger, tool_authorization.logger]
    for lg in loggers:
        lg.addHandler(handler)
    try:
        yield lambda: "\n".join(handler.lines)
    finally:
        for lg in loggers:
            lg.removeHandler(handler)


def _ta_agent(config, *, extra=(), app_id=7):
    """Agent with a tool_authorization row (order 0 in the list) plus ``extra`` (type, config) rows."""
    rows = [SimpleNamespace(middleware=SimpleNamespace(
        middleware_id=9, middleware_type=MiddlewareType.TOOL_AUTHORIZATION, config=config))]
    for i, (mw_type, cfg) in enumerate(extra):
        rows.append(SimpleNamespace(middleware=SimpleNamespace(middleware_id=20 + i, middleware_type=mw_type, config=cfg)))
    return SimpleNamespace(agent_id=1, app_id=app_id, has_memory=False, middleware_associations=rows, app=None)


class TestToolAuthorizationBuilder:
    ALLOW = {"default": "allow", "mode": "enforce"}
    APPROVAL = {"interrupt_on": {"delete_file": {"allowed_decisions": ["approve", "reject"]}}}

    def test_is_the_last_middleware_whatever_the_order(self, tool_policy_reset):
        from tools.middleware.factory import tool_authorization_middleware
        from tools.middleware.tool_authorization import ToolAuthorizationMiddleware

        extra = [(MiddlewareType.HUMAN_IN_THE_LOOP, self.APPROVAL), (MiddlewareType.TOOL_CALL_LIMIT, {"max_calls": 3})]
        chain = build_agent_middlewares(_ta_agent(self.ALLOW, extra=extra), _llm())
        assert isinstance(chain[-1], ToolAuthorizationMiddleware)
        assert any(isinstance(m, HumanInTheLoopMiddleware) for m in chain[:-1])
        assert tool_authorization_middleware(chain) is chain[-1]
        # ... also when the tool_authorization association is listed after the other ones
        agent = _ta_agent(self.ALLOW, extra=extra)
        agent.middleware_associations.reverse()
        chain = build_agent_middlewares(agent, _llm())
        assert isinstance(chain[-1], ToolAuthorizationMiddleware)

    def test_carries_agent_and_app_ids_and_the_compiled_policy(self, tool_policy_reset):
        mw = build_agent_middlewares(_ta_agent(self.ALLOW, app_id=7), _llm())[-1]
        assert (mw._agent_id, mw._app_id) == (1, 7)
        assert mw._policy.mode == "enforce" and mw._policy.default == "allow"

    def test_observe_is_built_not_skipped(self, tool_policy_reset):
        chain = build_agent_middlewares(_ta_agent({"default": "allow", "mode": "observe"}), _llm())
        assert chain[-1]._policy.mode == "observe"

    def test_ignored_agent_middlewares_never_build_it(self, tool_policy_reset):
        chain = build_agent_middlewares(_ta_agent(self.ALLOW), _llm(), ignore_agent_middlewares=True)
        assert not any(m.name == "ToolAuthorizationMiddleware" for m in chain)

    def test_chat_turn_with_a_policy_fails_closed_instead_of_dropping_it(self, tool_policy_reset):
        with pytest.raises(ToolPolicyError) as exc:
            build_agent_middlewares(_ta_agent(self.ALLOW), _llm(), chat_turn=True)
        assert exc.value.reason == "invalid_config"
        # a chat turn of an agent without a policy is unaffected
        assert build_agent_middlewares(_agent(), _llm(), chat_turn=True)

    @pytest.mark.parametrize("mode", ["enforce", "observe"])
    def test_unparseable_config_fails_closed_even_in_observe(self, mode, logtext, tool_policy_reset):
        config = {"default": "allow", "mode": mode, "tools": {"t": {"args": {"a": {"type": "bogus", "secret": "S3CRET"}}}}}
        with pytest.raises(ToolPolicyError) as exc:
            build_agent_middlewares(_ta_agent(config), _llm())
        assert exc.value.reason == "invalid_config" and exc.value.status_code == 409
        text = logtext()
        assert "tool_policy.invalid_config agent_id=1 middleware_id=9 loc=" in text
        assert "S3CRET" not in text

    def test_other_invalid_configs_are_still_skipped(self, tool_policy_reset):
        extra = [(MiddlewareType.PII, {"pii_types": ["not-a-type"]})]
        chain = build_agent_middlewares(_ta_agent(self.ALLOW, extra=extra), _llm())
        assert [m.name for m in chain] == ["ToolAuthorizationMiddleware"]

    def test_engine_not_importable_fails_closed_only_for_agents_with_a_policy(self, monkeypatch, tool_policy_reset):
        def _broken():
            raise ToolPolicyError(reason="engine_unavailable")

        monkeypatch.setattr(tool_policy_reset, "_tenuo", _broken)
        with pytest.raises(ToolPolicyError) as exc:
            build_agent_middlewares(_ta_agent(self.ALLOW), _llm())
        assert exc.value.reason == "engine_unavailable"
        # An agent without the middleware builds its normal chain.
        plain = build_agent_middlewares(_agent(approval_config=self.APPROVAL), _llm())
        assert any(isinstance(m, HumanInTheLoopMiddleware) for m in plain)

    def test_the_config_is_parsed_once_per_build(self, monkeypatch, tool_policy_reset):
        from tools.middleware import factory

        calls = []
        real = factory.parse_middleware_config
        monkeypatch.setattr(factory, "parse_middleware_config",
                            lambda t, c: calls.append(t) or real(t, c))
        build_agent_middlewares(_ta_agent(self.ALLOW), _llm())
        assert calls.count(MiddlewareType.TOOL_AUTHORIZATION) == 1

    def test_ocr_helper_returns_only_that_middleware_and_fails_closed(self, tool_policy_reset):
        from tools.middleware.factory import build_tool_authorization_middlewares

        assert build_tool_authorization_middlewares(_agent()) == []
        built = build_tool_authorization_middlewares(_ta_agent(self.ALLOW))
        assert [m.name for m in built] == ["ToolAuthorizationMiddleware"]
        with pytest.raises(ToolPolicyError):
            build_tool_authorization_middlewares(_ta_agent({"mode": "bogus"}))

    def test_config_helper_returns_none_when_absent_or_invalid(self, tool_policy_reset):
        from tools.middleware.factory import tool_authorization_config

        assert tool_authorization_config(_agent()) is None
        assert tool_authorization_config(_ta_agent({"mode": "bogus"})) is None
        assert tool_authorization_config(_ta_agent(self.ALLOW)).mode == "enforce"

    def test_config_helper_returns_none_when_the_engine_cannot_load(self, monkeypatch, tool_policy_reset):
        from tools.middleware.factory import tool_authorization_config

        def _broken():
            raise ToolPolicyError(reason="engine_unavailable")

        monkeypatch.setattr(tool_policy_reset, "_tenuo", _broken)
        assert tool_authorization_config(_ta_agent(self.ALLOW)) is None

    @pytest.mark.asyncio
    async def test_async_entry_builds_and_warms_or_builds_ocr_only(self, tool_policy_reset):
        from tools.middleware.factory import abuild_agent_middlewares

        chain = await abuild_agent_middlewares(_ta_agent(self.ALLOW), _llm())
        assert chain[-1].name == "ToolAuthorizationMiddleware"
        ocr = await abuild_agent_middlewares(_ta_agent(self.ALLOW), _llm(), ocr_only=True)
        assert [m.name for m in ocr] == ["ToolAuthorizationMiddleware"]
        assert await abuild_agent_middlewares(_agent(), _llm(), ocr_only=True) == []
        with pytest.raises(ToolPolicyError):
            await abuild_agent_middlewares(_ta_agent({"mode": "bogus"}), _llm())

    def test_bind_helper_includes_tools_of_other_middlewares(self, tool_policy_reset):
        from langchain_core.tools import StructuredTool

        from tools.middleware.factory import _bind_tool_authorization

        def _t(name):
            return StructuredTool.from_function(lambda: "x", name=name, description="d")

        class _WithTools(HumanInTheLoopMiddleware):
            tools = [_t("from_middleware")]

        chain = build_agent_middlewares(_ta_agent({"default": "deny", "mode": "enforce", "tools": {
            "from_middleware": {}, "own": {}}}), _llm())
        chain.insert(0, _WithTools(interrupt_on={}))
        mw = chain[-1]
        _bind_tool_authorization(chain, [_t("own")])
        assert mw._turn is not None and mw._turn.bound is not None
        # No-op without the middleware
        _bind_tool_authorization([], [_t("own")])

    def test_duplicate_tool_names_fail_closed(self, logtext, tool_policy_reset):
        from langchain_core.tools import StructuredTool

        from tools.middleware.factory import _bind_tool_authorization

        def _t(name):
            return StructuredTool.from_function(lambda: "x", name=name, description="d")

        chain = build_agent_middlewares(_ta_agent(self.ALLOW), _llm())
        with pytest.raises(ToolPolicyError) as exc:
            _bind_tool_authorization(chain, [_t("search\x1b[2J"), _t("other"), _t("search\x1b[2J")])
        assert exc.value.reason == "duplicate_tool_name"
        assert "count=1 tools=['search?[2J']" in logtext()  # capped, non-printables replaced  # %r: control characters cannot forge log lines
        assert chain[-1]._turn is None

    def test_bind_is_single_shot(self, tool_policy_reset):
        from tools.middleware.factory import _bind_tool_authorization

        chain = build_agent_middlewares(_ta_agent(self.ALLOW), _llm())
        _bind_tool_authorization(chain, [])
        with pytest.raises(RuntimeError):
            _bind_tool_authorization(chain, [])

    @pytest.mark.asyncio
    async def test_prepare_warms_the_engine_in_a_thread(self, monkeypatch, tool_policy_reset):
        import threading

        from tools.middleware.factory import abind_tool_authorization, _prepare_tool_authorization

        seen = []
        real = tool_policy_reset.warm_engine
        monkeypatch.setattr(tool_policy_reset, "warm_engine",
                            lambda: seen.append(threading.current_thread()) or real())
        await _prepare_tool_authorization(_ta_agent(self.ALLOW))
        assert seen and seen[0] is not threading.main_thread()
        seen.clear()
        await _prepare_tool_authorization(_agent())  # no policy: nothing to warm
        assert not seen
        chain = build_agent_middlewares(_ta_agent(self.ALLOW), _llm())
        await abind_tool_authorization(chain, [])
        assert chain[-1]._turn is not None

    @pytest.mark.asyncio
    async def test_prepare_propagates_engine_unavailable(self, monkeypatch, tool_policy_reset):
        from tools.middleware.factory import _prepare_tool_authorization

        def _broken():
            raise ToolPolicyError(reason="engine_unavailable")

        monkeypatch.setattr(tool_policy_reset, "_tenuo", _broken)
        with pytest.raises(ToolPolicyError):
            await _prepare_tool_authorization(_ta_agent(self.ALLOW))

    @pytest.mark.asyncio
    async def test_prepare_ignores_an_unparseable_config(self, tool_policy_reset):
        from tools.middleware.factory import _prepare_tool_authorization

        await _prepare_tool_authorization(_ta_agent({"mode": "bogus"}))  # the sync build reports it
