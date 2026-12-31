"""``commit_was_refused``: files are removed only when the transaction certainly was not committed."""

import pytest
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    OperationalError,
    PendingRollbackError,
    TimeoutError,
)
from utils.db_errors import commit_was_refused


def _driver_error(sqlstate, **options):
    orig = Exception("driver error")
    if sqlstate:
        orig.pgcode = sqlstate
    return DBAPIError("COMMIT", {}, orig, **options)


@pytest.mark.parametrize(
    "error",
    [
        IntegrityError("COMMIT", {}, _driver_error("23505").orig),
        _driver_error("23503"),
        _driver_error("40001"),
        _driver_error("40P01"),
        _driver_error("57014"),  # the statement was cancelled, not the server shut down
        # The session refused to commit: nothing was sent to the server.
        PendingRollbackError("This Session's transaction has been rolled back"),
    ],
    ids=["unique", "foreign key", "serialization", "deadlock", "cancelled", "pending rollback"],
)
def test_refused(error):
    assert commit_was_refused(error) is True


@pytest.mark.parametrize(
    "error",
    [
        _driver_error(None),
        OperationalError("COMMIT", {}, Exception("server closed the connection unexpectedly")),
        _driver_error("23505", connection_invalidated=True),
        _driver_error("08006"),
        _driver_error("08007"),
        _driver_error("57P01"),
        _driver_error("40003"),
        RuntimeError("something else"),
        TimeoutError("QueuePool limit reached"),
    ],
    ids=[
        "no sqlstate", "lost connection", "invalidated", "connection failure", "resolution unknown",
        "server shutdown", "completion unknown", "not a database error", "pool timeout",
    ],
)
def test_unknown_outcome(error):
    assert commit_was_refused(error) is False
