"""The status constants of the model module match the partial-index predicate and the transition table."""

from __future__ import annotations

import re

from models.input_channel_runtime import (
    EVENT_OPEN_STATUSES,
    EVENT_STATUSES,
    EVENT_TERMINAL_STATUSES,
    EVENT_TRANSITIONS,
    InputChannelEvent,
)
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import event_states
from sqlalchemy.dialects import postgresql


def _index_predicate(name: str) -> str:
    index = next(i for i in InputChannelEvent.__table__.indexes if i.name == name)
    return str(index.dialect_options["postgresql"]["where"])


def test_open_statuses_equal_the_predicate_of_the_open_events_partial_index():
    predicate = _index_predicate("ix_input_channel_event_open_received")
    assert re.fullmatch(r"status IN \((?:'\w+',?)+\)", predicate), predicate
    assert set(re.findall(r"'(\w+)'", predicate)) == set(EVENT_OPEN_STATUSES)


def test_statuses_partition_into_open_and_terminal_and_the_table_covers_all():
    assert set(EVENT_OPEN_STATUSES) | set(EVENT_TERMINAL_STATUSES) == set(
        EVENT_STATUSES
    )
    assert not set(EVENT_OPEN_STATUSES) & set(EVENT_TERMINAL_STATUSES)
    assert set(EVENT_TRANSITIONS) == set(EVENT_STATUSES)
    assert event_states.ALLOWED is EVENT_TRANSITIONS


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


def test_open_event_queries_filter_with_in_open_not_not_in_terminal():
    import inspect

    source = inspect.getsource(Repo)
    assert "not_in(TERMINAL)" not in source
    assert source.count("status.in_(OPEN)") >= 2


def test_transition_rejects_a_cas_whose_expected_states_cannot_reach_the_target():
    import pytest

    with pytest.raises(ValueError):
        Repo.transition(
            None, 1, frozenset({"queued"}), "replied"
        )  # queued cannot jump to replied
    with pytest.raises(ValueError):
        Repo.transition(None, 1, frozenset(), "failed")
    with pytest.raises(ValueError):
        Repo.transition(
            None, 1, frozenset({"replied"}), "failed"
        )  # a terminal state has no exit
