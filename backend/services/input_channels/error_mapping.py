"""Agent failure -> fixed system message and stable code for an input channel turn (AD-12, FR-9).

Only the exception CLASS and well-known codes are read; the text of an exception (it can echo the message, MCP
URLs or provider bodies) is never used, returned or logged.

Verified against the code (step_018):
  * ``AgentExecutionService`` applies ``AGENT_RUN_TIMEOUT_SECONDS`` itself around the graph invocation, and its
    broad ``except Exception`` turns a timeout into ``HTTPException(500)``.
  * Outside the App Chat (no ``turn_config``) step exhaustion is NOT a ``ChatStepLimitError``: the
    ``GraphRecursionError`` becomes ``HTTPException(500)`` raised inside the ``except`` block, so the original is
    kept as ``__context__``. The mapper therefore looks along the cause/context chain.
  * A conversation blocked by a pending approval is ``HTTPException(409)`` with ``detail["code"] ==
    ApprovalPendingError.code``: answered with the busy message and ``CONVERSATION_BUSY``.
  * A paused approval of a non-interactive channel is ``HTTPException(409)`` whose ``detail`` is
    ``ApprovalNotSupportedError.to_dict()`` (``detail["code"]``).
  * An exhausted system-LLM quota is ``HTTPException(429)`` (``TierEnforcementService.check_system_llm_quota``).
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from langgraph.errors import GraphRecursionError
from services.hitl_approval_service import (
    ApprovalNotSupportedError,
    ApprovalPendingError,
)
from services.input_channels import error_codes
from services.input_channels.system_messages import SystemMessageKey
from services.internal_chat.errors import ChatStepLimitError
from utils.service_lifecycle import ServiceRetiredError

_MAX_CHAIN = 8
_QUOTA_STATUS = 429


@dataclass(frozen=True)
class MappedFailure:
    """What a failed agent turn answers: the catalogue key and the code persisted on the event."""

    message_key: SystemMessageKey
    error_code: str


def _chain(exc: BaseException):
    """``exc`` and what it wraps, outermost first: ``__cause__``, else ``__context__`` unless suppressed
    (``raise X from None``). Bounded and cycle-safe."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN:
        seen.add(id(current))
        yield current
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )


def _top_level(exc: BaseException) -> MappedFailure | None:
    """Failures the route raises DIRECTLY (re-raised as is by ``except HTTPException: raise``).

    An ``HTTPException`` found deeper in the chain is only an implicit context (e.g. an unrelated 429 handled
    earlier), so a 429 or an approval code is trusted only on the outermost exception.
    """
    if not isinstance(exc, HTTPException):
        return None
    detail = exc.detail
    code = detail.get("code") if isinstance(detail, dict) else None
    if code == ApprovalNotSupportedError.code:
        return MappedFailure(
            SystemMessageKey.APPROVAL_REQUIRED, error_codes.APPROVAL_REQUIRED
        )
    if code == ApprovalPendingError.code:
        # A conversation blocked by an approval nobody can answer in a channel (a stale DECIDING one).
        return MappedFailure(SystemMessageKey.BUSY, error_codes.CONVERSATION_BUSY)
    if exc.status_code == _QUOTA_STATUS:
        return MappedFailure(
            SystemMessageKey.QUOTA_EXCEEDED, error_codes.QUOTA_EXCEEDED
        )
    return None


def map_agent_failure(exc: BaseException) -> MappedFailure:
    """Map an exception of ``execute_agent_chat_with_file_refs`` (or of the timeout around it).

    The outermost exception decides quota / approval cases; otherwise the INNERMOST known cause wins (the route
    wraps the real error in a generic ``HTTPException(500)``), so a retired service or an exhausted step budget is
    found through the chain.
    """
    direct = _top_level(exc)
    if direct is not None:
        return direct
    found: MappedFailure | None = None
    for item in _chain(
        exc
    ):  # keeps overwriting: the last (innermost) known cause is the result
        if isinstance(item, ServiceRetiredError):
            found = MappedFailure(
                SystemMessageKey.SERVICE_RETIRED, error_codes.SERVICE_RETIRED
            )
        elif isinstance(item, (GraphRecursionError, ChatStepLimitError)):
            found = MappedFailure(
                SystemMessageKey.STEP_LIMIT, error_codes.STEP_LIMIT_REACHED
            )
    return found or MappedFailure(SystemMessageKey.AGENT_ERROR, error_codes.AGENT_ERROR)
