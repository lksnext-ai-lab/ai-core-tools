"""Fixtures of the tool-authorization channel suite (step_013). See ``_support`` for what is faked.

Covered elsewhere (referenced, not duplicated): AC-1 (administrator creates / editor 403 / viewer lists) and AC-40
(an editor detaches or replaces the attached policy) are in ``tests/integration/routers/internal/test_middlewares.py``
(``TestToolAuthorization``); the import path of policies (step_008) is in
``tests/integration/services/test_middleware_import_tool_policy_integration.py``.
"""
import logging
import sys

import pytest

from tests.integration._eos_enforcement_helpers import SessionProxy
from tests.integration.tool_authorization._support import LogCollector, Rig

pytestmark = pytest.mark.integration


@pytest.fixture
def tool_policy_reset():
    """Forget the translator's cached engine, issuer key and compiled policies around the test."""
    import tenuo.config

    from tools.middleware import tool_policy

    tool_policy.reset_for_tests()
    yield tool_policy
    tool_policy.reset_for_tests()
    tenuo.config.reset_config()


@pytest.fixture
def rig(db, monkeypatch, tool_policy_reset):
    """Scripted LLMs per AI service, counting fake tools for leaf sub-agents and a metrics capture."""
    import tools.agentTools as agent_tools

    from services import agent_metrics_recorder

    rig = Rig()
    rig.real_persist = agent_metrics_recorder.persist_metrics_payload  # the capture patch below hides it
    real_discover = agent_tools.discover_tool

    def fake_llm(ai_service, temperature=0, is_vision=False):
        return rig.models[ai_service.service_id]

    async def discover(agent, *args, **kwargs):
        tool = rig.fake_tools.get(agent.agent_id)
        return tool if tool is not None else await real_discover(agent, *args, **kwargs)

    async def capture_metrics(payload):
        rig.add_payload(payload)

    monkeypatch.setattr("tools.aiServiceTools.create_llm_from_service", fake_llm)
    monkeypatch.setattr("tools.agentTools.discover_tool", discover)
    monkeypatch.setattr("services.agent_metrics_recorder.persist_metrics_payload", capture_metrics)
    return rig


@pytest.fixture
def engine_down(monkeypatch, tool_policy_reset):
    """Tenuo cannot be imported: a VALID policy then fails closed with ``engine_unavailable`` (503)."""
    tool_policy_reset.reset_for_tests()
    monkeypatch.setitem(sys.modules, "tenuo", None)
    yield


@pytest.fixture
def all_logs():
    """Collect every log record of every logger, including the project loggers that do not propagate."""
    # Make sure the loggers of the modules under test exist before the sweep.
    import services.agent_execution_service  # noqa: F401
    import services.agent_streaming_service  # noqa: F401
    import tools.agentTools  # noqa: F401
    import tools.middleware.tool_authorization  # noqa: F401
    import tools.middleware.tool_policy  # noqa: F401

    collector = LogCollector()
    attached = []
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(collector)
    root.setLevel(min(old_level or logging.INFO, logging.INFO))
    attached.append(root)
    for logger in list(logging.root.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger) and not logger.propagate:
            logger.addHandler(collector)
            attached.append(logger)
    yield collector
    for logger in attached:
        logger.removeHandler(collector)
    root.setLevel(old_level)


@pytest.fixture
def proxy_session(db):
    return SessionProxy(db)
