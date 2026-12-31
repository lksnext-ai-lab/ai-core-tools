"""Helpers to classify PostgreSQL driver errors wrapped by SQLAlchemy (psycopg2 and psycopg3)."""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError, PendingRollbackError

FOREIGN_KEY_VIOLATION = "23503"
UNIQUE_VIOLATION = "23505"
LOCK_NOT_AVAILABLE = "55P03"
DEADLOCK_DETECTED = "40P01"
STATEMENT_COMPLETION_UNKNOWN = "40003"
DUPLICATE_TABLE = "42P07"
UNDEFINED_TABLE = "42P01"


def sqlstate(exc: DBAPIError) -> str | None:
    """The SQLSTATE of the wrapped driver error (``pgcode`` on psycopg2, ``sqlstate`` on psycopg3)."""
    orig = getattr(exc, "orig", None)
    return getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)


def constraint_name(exc: DBAPIError) -> str | None:
    """The violated constraint's name when the driver reports it."""
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    return getattr(diag, "constraint_name", None)


def is_foreign_key_violation(exc: DBAPIError) -> bool:
    return sqlstate(exc) == FOREIGN_KEY_VIOLATION


def is_unique_violation(
    exc: DBAPIError, constraint: str | tuple[str, ...] | None = None
) -> bool:
    """True for a unique/PK violation, optionally only of the named constraint(s)."""
    if sqlstate(exc) != UNIQUE_VIOLATION:
        return False
    if constraint is None:
        return True
    names = (constraint,) if isinstance(constraint, str) else constraint
    return constraint_name(exc) in names


def is_lock_timeout(exc: DBAPIError) -> bool:
    return sqlstate(exc) == LOCK_NOT_AVAILABLE


def is_deadlock(exc: DBAPIError) -> bool:
    return sqlstate(exc) == DEADLOCK_DETECTED


def commit_was_refused(exc: BaseException) -> bool:
    """True only if the server certainly rolled the transaction back when ``commit()`` raised ``exc``.

    Otherwise the outcome is unknown, and the transaction may be committed: a dropped connection, a driver
    error without SQLSTATE, class 08 (connection), 57P (server shutdown) or 40003 (completion unknown).
    A ``PendingRollbackError`` is a refusal too: the session sent no commit.
    """
    if isinstance(exc, PendingRollbackError):
        return True
    if not isinstance(exc, DBAPIError) or exc.connection_invalidated:
        return False
    state = sqlstate(exc)
    return bool(state) and not state.startswith(("08", "57P")) and state != STATEMENT_COMPLETION_UNKNOWN
