"""Fixed-message exceptions of the runtime transactions (no SQL text, parameters, ids or message content)."""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError
from utils.db_errors import is_deadlock, is_lock_timeout


class RuntimeBusyError(RuntimeError):
    """A row lock was not obtained in time (55P03) or a deadlock was resolved against us (40P01): retryable.

    Nothing was written. The webhook answers 503 so the platform retries; a workflow step retries or fails.
    """

    def __init__(self) -> None:
        super().__init__("input channel runtime is busy")


class GuardUnavailableError(RuntimeError):
    """The conversation guard's connection pool is exhausted: retryable, and not a busy conversation."""

    def __init__(self) -> None:
        super().__init__("input channel conversation guard is unavailable")


class ConversationBindCancelled(RuntimeError):
    """The channel or its agent no longer exists (deleted while the turn was running): stop, do not reply."""

    def __init__(self) -> None:
        super().__init__("input channel or agent is gone")


class ConversationBindFailed(RuntimeError):
    """The conversation binding did not converge after the bounded retries (sustained contention)."""

    def __init__(self) -> None:
        super().__init__("conversation binding did not converge")


def raise_if_busy(exc: DBAPIError) -> None:
    """Raise :class:`RuntimeBusyError` for a lock timeout or a deadlock; return for any other database error."""
    if is_lock_timeout(exc) or is_deadlock(exc):
        raise RuntimeBusyError from None
