"""``DBOS_APPLICATION_VERSION`` overrides the DBOS application version; unset keeps the ``APP_VERSION`` behaviour."""

import pytest
from scheduling.periodic_agent_task import _dbos_application_version


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("DBOS_APPLICATION_VERSION", raising=False)
    monkeypatch.delenv("APP_VERSION", raising=False)


def test_unset_gives_exactly_the_previous_behaviour(monkeypatch):
    assert _dbos_application_version() == "0.2.37"  # the old default of APP_VERSION
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    assert _dbos_application_version() == "9.9.9"


def test_the_override_wins_over_app_version(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    monkeypatch.setenv("DBOS_APPLICATION_VERSION", "pinned-1")
    assert _dbos_application_version() == "pinned-1"


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_override_counts_as_unset(monkeypatch, blank):
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    monkeypatch.setenv("DBOS_APPLICATION_VERSION", blank)
    assert _dbos_application_version() == "9.9.9"
