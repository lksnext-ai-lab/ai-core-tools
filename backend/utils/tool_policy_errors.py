"""Domain errors for tool authorization policies (no dependency on the policy engine)."""
from typing import Literal, Optional

from utils.error_handlers import AppError

TOOL_POLICY_INVALID_MESSAGE = (
    "This agent's tool permissions are not valid. An administrator must review its tool permissions middleware."
)
TOOL_POLICY_UNAVAILABLE_MESSAGE = (
    "This agent's tool permissions cannot be applied right now. Try again later or contact an administrator."
)
TOOL_POLICY_INVALID_CODE = "TOOL_POLICY_INVALID"
TOOL_POLICY_UNAVAILABLE_CODE = "TOOL_POLICY_UNAVAILABLE"
TOOL_POLICY_ERROR_CODES = frozenset({TOOL_POLICY_INVALID_CODE, TOOL_POLICY_UNAVAILABLE_CODE})
# Seconds a client should wait on 503, also how long a failed engine import is not retried (tool_policy._tenuo).
TOOL_POLICY_RETRY_AFTER_S = 30
# Reasons caused by the server-side engine, not by the administrator's configuration.
_UNAVAILABLE_REASONS = frozenset({"engine_unavailable", "mint_failed"})

ToolPolicyReason = Literal["invalid_config", "engine_unavailable", "mint_failed", "duplicate_tool_name"]


class ToolPolicyError(AppError):
    """Raised when an agent's stored tool policy cannot be applied (fail-closed).

    ``reason`` (invalid_config | engine_unavailable | mint_failed | duplicate_tool_name) and ``agent_id`` are for logs only and
    never appear in the client-facing message.
    ``invalid_config`` / ``duplicate_tool_name`` -> 409 ``TOOL_POLICY_INVALID``; ``engine_unavailable`` /
    ``mint_failed`` -> 503 ``TOOL_POLICY_UNAVAILABLE``.
    """

    def __init__(self, *, agent_id: Optional[int] = None, reason: ToolPolicyReason = "invalid_config"):
        self.agent_id = agent_id
        self.reason = reason
        if reason in _UNAVAILABLE_REASONS:
            # Server-side engine problem, not the administrator's configuration.
            super().__init__(TOOL_POLICY_UNAVAILABLE_MESSAGE, TOOL_POLICY_UNAVAILABLE_CODE, 503)
        else:
            super().__init__(TOOL_POLICY_INVALID_MESSAGE, TOOL_POLICY_INVALID_CODE, 409)

    @property
    def error_kind(self) -> str:
        """Stable lowercase vocabulary for SSE / A2A (``tool_policy_invalid`` | ``tool_policy_unavailable``)."""
        return "tool_policy_unavailable" if self.error_code == TOOL_POLICY_UNAVAILABLE_CODE else "tool_policy_invalid"


class ToolPolicyConfigError(ValueError):
    """A tool policy that failed validation; ``path`` locates the offending field."""

    def __init__(self, path: str, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")
