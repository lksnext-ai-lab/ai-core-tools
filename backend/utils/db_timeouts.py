"""Transaction-scoped PostgreSQL timeouts shared by repositories and services."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session


def set_local_timeouts(
    db: Session, lock_timeout_ms: int, statement_timeout_ms: int
) -> None:
    """Bound lock waits and statement time of the CURRENT TRANSACTION (``SET LOCAL`` semantics).

    ``set_config(name, value, true)`` is the parameterized form of ``SET LOCAL``: the values last until the
    transaction ends (commit or rollback; inside a SAVEPOINT they survive its release but are undone if it
    is rolled back), so they never leak to later transactions of the same session.
    """
    db.execute(select(func.set_config("lock_timeout", str(int(lock_timeout_ms)), True)))
    db.execute(
        select(
            func.set_config("statement_timeout", str(int(statement_timeout_ms)), True)
        )
    )
