"""Agents an input channel may be bound to, with the kinds of tools each one uses (selector + FR-14 notice)."""

from __future__ import annotations

from models.agent import Agent
from repositories.input_channel_repository import InputChannelRepository
from schemas.input_channel_schemas import AgentOptionRead
from sqlalchemy.orm import Session


def tool_kinds(agent: Agent) -> list[str]:
    """Kinds of tools the agent can use: ``rag``, ``mcp``, ``a2a``, ``code_interpreter``, ``agent_tools``."""
    kinds = []
    if agent.silo_id is not None:
        kinds.append("rag")
    if agent.mcp_associations:
        kinds.append("mcp")
    if agent.a2a_associations:
        kinds.append("a2a")
    if agent.enable_code_interpreter:
        kinds.append("code_interpreter")
    if agent.tool_associations:
        kinds.append("agent_tools")
    return kinds


def list_agent_options(db: Session, app_id: int) -> list[AgentOptionRead]:
    """Eligible agents of the App: not the hidden App Chat agent and not OCR agents."""
    return [
        AgentOptionRead(
            id=agent.agent_id, name=agent.name or "", tool_kinds=tool_kinds(agent)
        )
        for agent in InputChannelRepository.list_eligible_agents(db, app_id)
    ]
