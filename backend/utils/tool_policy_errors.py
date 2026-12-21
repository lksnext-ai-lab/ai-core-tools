"""Domain errors for tool authorization policies (no dependency on the policy engine)."""
from typing import Literal, Optional

from utils.error_handlers import AppError

TOOL_POLICY_INVALID_MESSAGE = (
    "This agent's tool permissions are not valid. An administrator must review its tool permissions middleware."
)


ToolPolicyReason = Literal["invalid_config", "engine_unavailable", "mint_failed", "duplicate_tool_name"]


class ToolPolicyError(AppError):
    """Raised when an agent's stored tool policy cannot be applied (fail-closed).

    ``reason`` (invalid_config | engine_unavailable | mint_failed | duplicate_tool_name) and ``agent_id`` are for logs only and
    never appear in the client-facing message.
    """

    def __init__(self, *, agent_id: Optional[int] = None, reason: ToolPolicyReason = "invalid_config"):
        self.agent_id = agent_id
        self.reason = reason
        super().__init__(TOOL_POLICY_INVALID_MESSAGE, "TOOL_POLICY_INVALID", 409)


class ToolPolicyConfigError(ValueError):
    """A tool policy that failed validation; ``path`` locates the offending field."""

    def __init__(self, path: str, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")
