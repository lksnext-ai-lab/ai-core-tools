"""Assembly of the A2A tools of one agent (plan.md AD-9, AD-10).

``build_a2a_tools`` turns the usable connection snapshots of an agent into LangChain tools, sharing one
:class:`A2ATurnContext` per turn.

Name order contract (wired by the caller, step_016): ``taken_names`` must already hold every platform tool
name; A2A tools update ``taken_names`` as they claim one. The caller builds A2A tools BEFORE loading external
MCP tools and drops any MCP tool named like an A2A tool, so a remote MCP tool named ``a2a_x`` cannot shadow
the tool of connection ``x``. Every connection is built behind an exception barrier.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from langchain_core.tools import BaseTool
from services.a2a_client.card_policy import accepted_input_modes, usability_of_spec
from services.a2a_client.factory import build_remote_agent_call
from services.a2a_client.remote_call import A2ATurnContext, RemoteAgentCall
from services.a2a_client.tool_naming import (
    build_tool_description,
    dedupe_tool_name,
    tool_name_for,
)
from services.a2a_client.types import A2AConnectionSpec
from tools.a2a_remote_agent_tool import make_tool
from utils.a2a_client_config import A2AClientConfig, get_a2a_client_config
from utils.logger import get_logger

logger = get_logger(__name__)


def _warn_once(turn: A2ATurnContext, connection_id: int, reason: str) -> None:
    key = ("a2a_tool", connection_id)
    if key in turn.warned:
        return
    turn.warned.add(key)
    logger.warning(
        "a2a.client.tools skipped connection_id=%s reason=%s", connection_id, reason
    )


def build_a2a_tools(
    specs: Iterable[A2AConnectionSpec],
    turn: A2ATurnContext,
    taken_names: set[str],
    *,
    call_factory: Callable[[], RemoteAgentCall] | None = None,
    cfg: A2AClientConfig | None = None,
) -> list[BaseTool]:
    """One tool per usable connection; ``taken_names`` is updated with every name claimed.

    * Kill switch off: ``[]`` and one WARNING per (turn, connection).
    * A connection that is not usable (``card_policy.usability_of_spec``: no card, binding, missing credentials, NOT
      verified) or belongs to another App than the turn: skipped, one WARNING per (turn, connection).
    * Name = ``dedupe_tool_name`` against ``taken_names`` (id suffix on collision, stable across refreshes).
    """
    cfg = cfg or get_a2a_client_config()
    specs = list(specs)
    if not cfg.enabled:
        for spec in specs:
            _warn_once(turn, spec.connection_id, "client_disabled")
        return []
    holder: list[RemoteAgentCall] = []
    tools: list[BaseTool] = []
    # The only sort: tool order (and name de-duplication) is deterministic by connection id.
    for spec in sorted(specs, key=lambda sp: sp.connection_id):
        try:
            tool = _build_one(spec, turn, taken_names, cfg, call_factory, holder)
        except Exception as exc:  # noqa: BLE001 - one bad connection must not break the agent's turn
            _warn_once(turn, spec.connection_id, f"build_error_{type(exc).__name__}")
            continue
        if tool is not None:
            tools.append(tool)
    return tools


def _build_one(
    spec: A2AConnectionSpec,
    turn: A2ATurnContext,
    taken_names: set[str],
    cfg: A2AClientConfig,
    call_factory: Callable[[], RemoteAgentCall] | None,
    holder: list[RemoteAgentCall],
) -> BaseTool | None:
    if spec.app_id != turn.app_id:
        _warn_once(turn, spec.connection_id, "foreign_app")
        return None
    usable, reason = usability_of_spec(spec)
    if not usable:
        _warn_once(turn, spec.connection_id, str(reason))
        return None
    description = build_tool_description(
        spec, accepted_input_modes(spec.card_info, spec.selected_skill_ids)
    )
    if not holder:
        holder.append((call_factory or (lambda: build_remote_agent_call(cfg)))())
    name = dedupe_tool_name(
        spec.tool_name or tool_name_for(spec.name), spec.connection_id, taken_names
    )
    taken_names.add(name)
    return make_tool(spec, turn, holder[0], name, description)
