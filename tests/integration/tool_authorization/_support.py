"""Shared builders of the tool-authorization channel suite (step_013).

Everything runs for real (routers, execution/streaming services, middleware factory, ``create_agent``, the
Tenuo engine, PostgreSQL) except what must not leave the process:

* the LLM: ``tools.aiServiceTools.create_llm_from_service`` returns a scripted model per ``ai_service_id``;
* the tool that must (not) run: ``tools.agentTools.discover_tool`` answers a *leaf* sub-agent with a counting fake
  tool (a real sub-agent is still built by the real ``discover_tool``);
* the metrics write: ``services.agent_metrics_recorder.persist_metrics_payload`` captures the payload.

The Tenuo engine is in-process: no ``TENUO_*`` variable is needed (they are scrubbed on first import).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


from models.agent import AgentTool
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from tests.integration._eos_enforcement_helpers import ai_service, make_agent
from tests.support.tool_authorization import (  # noqa: F401 - re-exported for the suite's modules
    DENIED_PREFIX,
    ENFORCE_POLICY,
    FAKE_TOOL,
    INVALID_POLICY,
    OBSERVE_POLICY,
    LogCollector,
    QueryArgs,
    Rig,
    ScriptedModel,
    SearchArgs,
    scripted,
    tool_call,
)


@dataclass
class Built:
    agent_id: int
    app_id: int
    service_id: int
    model: ScriptedModel
    leaf_id: Optional[int]


def attach_policy(db, app, agent, config, *, name="Policy", order=0, mw_type=MiddlewareType.TOOL_AUTHORIZATION):
    """Insert a middleware row (NOT through the validator) and attach it to the agent."""
    mw = Middleware(name=name, middleware_type=mw_type, config=config, app_id=app.app_id)
    db.add(mw)
    db.flush()
    db.add(AgentMiddleware(agent_id=agent.agent_id, middleware_id=mw.middleware_id, order=order))
    db.flush()
    return mw


def build_agent(db, rig: Rig, app, *, script, policy=None, name=None, is_tool=False, has_memory=False,
                with_tool=True, tool_name=FAKE_TOOL, tool_schema=SearchArgs, extra_middlewares=()) -> Built:
    """An agent with its own AI service (scripted model) and, optionally, a counting fake tool.

    The fake tool is offered through a *leaf* sub-agent association (``discover_tool`` is patched to answer it).
    ``extra_middlewares`` are ``(MiddlewareType, config)`` pairs attached after the policy.
    """
    svc = ai_service(db, app)
    kwargs = {"is_tool": is_tool, "has_memory": has_memory}
    if name:
        kwargs["name"] = name
    agent = make_agent(db, app, svc, **kwargs)
    model = scripted(*script)
    rig.models[svc.service_id] = model
    leaf_id = None
    if with_tool:
        leaf = make_agent(db, app, None)
        db.add(AgentTool(agent_id=agent.agent_id, tool_id=leaf.agent_id))
        rig.fake_tools[leaf.agent_id] = rig.make_tool(tool_name, tool_schema)
        leaf_id = leaf.agent_id
    order = 0
    if policy is not None:
        attach_policy(db, app, agent, policy, order=order)
        order += 1
    for i, (mw_type, config) in enumerate(extra_middlewares):
        attach_policy(db, app, agent, config, name=f"Extra {i}", order=order + i, mw_type=mw_type)
    db.flush()
    db.refresh(agent)
    return Built(agent.agent_id, app.app_id, svc.service_id, model, leaf_id)


def mcp_server_exposing(db, app, agent_id: int, tool_name: str = "policy_tool"):
    from models.mcp_server import MCPServer, MCPServerAgent

    server = MCPServer(name="tauth-mcp", slug="tauth-mcp", app_id=app.app_id)
    db.add(server)
    db.flush()
    db.add(MCPServerAgent(server_id=server.server_id, agent_id=agent_id, tool_name_override=tool_name))
    db.flush()
    db.refresh(server)
    return server
