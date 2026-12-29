"""The purge bounds its wait for row locks and reports a timeout as a retryable, text-free error (step_015)."""

from unittest.mock import MagicMock

import pytest
from services.input_channels import purge
from services.input_channels.purge import ChannelPurgeBusyError
from sqlalchemy.exc import DBAPIError, OperationalError

LEAK = "SUPER-LEAK-DRIVER-TEXT"


class _Orig(Exception):
    def __init__(self, pgcode: str):
        super().__init__(LEAK)
        self.pgcode = pgcode


class _Db:
    """Records the statements; raises ``error`` on the n-th one."""

    def __init__(self, error: DBAPIError | None = None, fail_on: int = 3):
        self.statements: list[str] = []
        self.rollbacks = 0
        self.error, self.fail_on = error, fail_on

    def execute(self, statement, *args, **kwargs):
        self.statements.append(str(statement))
        if self.error is not None and len(self.statements) == self.fail_on:
            raise self.error
        return MagicMock()

    def rollback(self):
        self.rollbacks += 1

    def commit(self):  # pragma: no cover - never reached
        raise AssertionError("commit")


def test_lock_timeout_is_set_locally_before_the_for_update():
    assert purge.LOCK_TIMEOUT == "5s"
    db = _Db(OperationalError("SELECT", {}, _Orig("55P03")), fail_on=3)
    with pytest.raises(ChannelPurgeBusyError):
        purge._purge_rows(db)
    assert "current_setting" in db.statements[0]
    assert (
        "set_config" in db.statements[1]
    )  # SET LOCAL without raw SQL (is_local = true)
    assert "FOR UPDATE" in db.statements[2].upper()
    assert db.rollbacks == 1


def test_lock_not_available_becomes_busy_without_text_or_cause():
    db = _Db(OperationalError("SELECT secret", {"p": LEAK}, _Orig("55P03")))
    with pytest.raises(ChannelPurgeBusyError) as caught:
        purge._purge_rows(db)
    assert LEAK not in str(caught.value) and LEAK not in repr(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert isinstance(caught.value, RuntimeError)


def test_other_database_errors_are_not_reported_as_busy():
    db = _Db(
        OperationalError("SELECT", {}, _Orig("40P01"))
    )  # deadlock: not a lock timeout
    with pytest.raises(OperationalError):
        purge._purge_rows(db)
    assert db.rollbacks == 1


@pytest.mark.parametrize("entry", ["purge_for_agent", "purge_for_app"])
def test_agent_and_app_purges_fail_closed_on_a_busy_channel(monkeypatch, entry):
    def busy(db, *criteria):
        raise ChannelPurgeBusyError

    monkeypatch.setattr(purge, "_purge_rows", busy)
    with pytest.raises(ChannelPurgeBusyError):
        getattr(purge, entry)(object(), 1)
