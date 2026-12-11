"""Fixed-message exceptions of the runtime transactions (no SQL text, parameters, ids or message content)."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any, TypeVar

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from utils.db_errors import is_deadlock, is_lock_timeout


class FixedMessageError(RuntimeError):
    """Base of the data-free exceptions of the runtime.

    ``__reduce__`` rebuilds the exception with no arguments: DBOS pickles step exceptions and unpickles them on
    replay, and a no-argument ``__init__`` with ``args=(message,)`` would fail to unpickle (``TypeError``).
    """

    def __reduce__(self):
        return (type(self), ())


class RuntimeBusyError(FixedMessageError):
    """A row lock was not obtained in time (55P03) or a deadlock was resolved against us (40P01): retryable.

    Nothing was written. The webhook answers 503 so the platform retries; a workflow step retries or fails.
    """

    def __init__(self) -> None:
        super().__init__("input channel runtime is busy")


class GuardUnavailableError(FixedMessageError):
    """The conversation guard's connection pool is exhausted: retryable, and not a busy conversation."""

    def __init__(self) -> None:
        super().__init__("input channel conversation guard is unavailable")


class ConversationBindCancelled(FixedMessageError):
    """The channel or its agent no longer exists (deleted while the turn was running): stop, do not reply."""

    def __init__(self) -> None:
        super().__init__("input channel or agent is gone")


class ConversationBindFailed(FixedMessageError):
    """The conversation binding did not converge after the bounded retries (sustained contention)."""

    def __init__(self) -> None:
        super().__init__("conversation binding did not converge")


def raise_if_busy(exc: DBAPIError) -> None:
    """Raise :class:`RuntimeBusyError` for a lock timeout or a deadlock; return for any other database error."""
    if is_lock_timeout(exc) or is_deadlock(exc):
        raise RuntimeBusyError from None


class TurnStorageError(FixedMessageError):
    """A database error in a step function, reduced to a fixed message.

    SQLAlchemy errors print and pickle their SQL parameters (message text); DBOS stores step exceptions in its own
    tables, outside the purge. ``transient`` marks connection-level failures worth a bounded in-step retry.
    """

    def __init__(self, transient: bool = False) -> None:
        super().__init__("input channel turn state could not be stored")
        self.transient = transient

    def __reduce__(self):
        return (type(self), (self.transient,))


def storage_error_for(exc: SQLAlchemyError) -> RuntimeError:
    """The data-free exception that replaces ``exc``: busy (lock timeout / deadlock) or :class:`TurnStorageError`."""
    if isinstance(exc, DBAPIError) and (is_lock_timeout(exc) or is_deadlock(exc)):
        return RuntimeBusyError()
    transient = isinstance(
        exc, (OperationalError, InterfaceError, PoolTimeoutError)
    ) or bool(getattr(exc, "connection_invalidated", False))
    return TurnStorageError(transient)


_F = TypeVar("_F", bound=Callable[..., Any])


def storage_safe(fn: _F) -> _F:
    """Decorator of the synchronous step bodies: any SQLAlchemy error leaves as :func:`storage_error_for` says.

    The replacement is raised OUTSIDE the ``except`` block, so it carries no ``__cause__``/``__context__`` that
    would reach the parameters of the original error.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        error: RuntimeError | None = None
        try:
            return fn(*args, **kwargs)
        except SQLAlchemyError as exc:
            error = storage_error_for(exc)
        raise error

    return wrapper  # type: ignore[return-value]
