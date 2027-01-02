"""Error types of the A2A client (plan.md AD-2, AD-8, AD-14).

The codes, statuses and messages live in the stdlib-only ``codes`` module and are re-exported here.
"""

from __future__ import annotations

from services.a2a_client.codes import HTTP_STATUS, MESSAGES, A2AErrorCode
from utils.error_handlers import AppError

__all__ = [
    "HTTP_STATUS",
    "MESSAGES",
    "A2AClientAppError",
    "A2AErrorCode",
    "RemoteCallError",
    "safe_message",
]


class A2AClientAppError(AppError):
    """An A2A client failure at the HTTP edge: stable code, fixed message, mapped status."""

    def __init__(self, code: A2AErrorCode, message: str | None = None):
        self.code = code
        super().__init__(
            message or MESSAGES[code], str(code), HTTP_STATUS.get(code, 502)
        )


def safe_message(exc: Exception) -> str | None:
    """The fixed catalogue message of an A2A error, whatever text the raiser attached (None = default)."""
    return MESSAGES[exc.code] if isinstance(exc, A2AClientAppError) else None


class RemoteCallError(Exception):
    """Internal carrier of an :class:`A2AErrorCode` between the SDK guard and the adapter.

    Deliberately has no message: the code (plus the original exception's class name, for logs) is
    the whole payload. Never put an SDK/httpx exception text here.
    """

    def __init__(self, code: A2AErrorCode, exc_type: str = ""):
        self.code = code
        self.exc_type = exc_type
        super().__init__(str(code))
