"""The event state machine table (AD-9): every transition not listed is rejected."""

from __future__ import annotations

import itertools

import pytest
from models.input_channel_runtime import EVENT_STATUSES
from services.input_channels import event_states as es

LISTED = {
    ("queued", "running"),
    ("queued", "replying"),  # notices only
    ("queued", "cancelled"),
    ("queued", "failed"),
    ("running", "running"),
    ("running", "replying"),
    ("running", "failed"),
    ("running", "unknown"),
    ("running", "cancelled"),
    ("replying", "replying"),
    ("replying", "replied"),
    ("replying", "failed"),
    ("replying", "unknown"),
    ("replying", "cancelled"),
    ("replying", "discarded"),  # notices only (BUSY is discarded after being sent)
}


def test_terminal_and_non_terminal_sets_are_exact_and_partition_the_statuses():
    assert es.TERMINAL == {"replied", "failed", "unknown", "discarded", "cancelled"}
    assert es.NON_TERMINAL == {"queued", "running", "replying"}
    assert es.TERMINAL | es.NON_TERMINAL == set(EVENT_STATUSES)
    assert not es.TERMINAL & es.NON_TERMINAL


@pytest.mark.parametrize(
    ("old", "new"), list(itertools.product(EVENT_STATUSES, EVENT_STATUSES))
)
def test_only_listed_transitions_are_allowed(old, new):
    if (old, new) in LISTED:
        es.assert_transition(old, new)
    else:
        with pytest.raises(es.InvalidTransitionError):
            es.assert_transition(old, new)


def test_terminal_states_have_no_exit():
    for status in es.TERMINAL:
        assert es.ALLOWED[status] == frozenset()


def test_recovery_self_transitions_are_listed():
    assert "running" in es.ALLOWED["running"] and "replying" in es.ALLOWED["replying"]


def test_action_specific_edges():
    assert not es.is_allowed("queued", "replying", es.ACTION_RUN_AGENT)
    assert not es.is_allowed("replying", "discarded", es.ACTION_RUN_AGENT)
    assert es.is_allowed("queued", "replying", es.ACTION_NOTICE)
    assert es.is_allowed("replying", "discarded", es.ACTION_NOTICE)
    assert not es.is_allowed("queued", "running", es.ACTION_NOTICE)
    assert es.is_allowed("queued", "running", es.ACTION_RUN_AGENT)


def test_sources_for_a_terminal_status_are_the_states_that_may_reach_it():
    assert es.sources_for("replied") == {"replying"}
    assert es.sources_for("cancelled") == es.NON_TERMINAL
    assert es.sources_for("failed") == es.NON_TERMINAL
    assert es.sources_for("unknown") == {"running", "replying"}
    assert es.sources_for("discarded") == {"replying"}
