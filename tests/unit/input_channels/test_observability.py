"""One structured log line per event (AD-15) (step_017)."""

import logging

import pytest
from services.input_channels import observability
from services.input_channels.observability import OUTCOMES, log_event


@pytest.fixture
def logs():
    """Records of the module logger (it does not propagate, so pytest's own ``logs`` would see nothing)."""

    class Handler(logging.Handler):
        def __init__(self):
            super().__init__(logging.DEBUG)
            self.records = []

        def emit(self, record):
            self.records.append(record)

    handler = Handler()
    handler.at_level = lambda level, logger: _Scope(handler, level)
    yield handler


class _Scope:
    def __init__(self, handler, level):
        self.handler, self.level = handler, level

    def __enter__(self):
        self.saved = observability.logger.level
        observability.logger.addHandler(self.handler)
        observability.logger.setLevel(self.level)

    def __exit__(self, *exc):
        observability.logger.removeHandler(self.handler)
        observability.logger.setLevel(self.saved)


def test_outcome_vocabulary_is_the_closed_one_of_the_plan():
    assert {
        "accepted", "duplicate", "ignored", "rejected_auth", "rejected_access", "rejected_config", "unavailable",
        "enqueue_failed", "rate_limited", "busy", "executed", "recovered_rerun", "replied", "failed", "unknown",
        "discarded", "cancelled",
    } <= OUTCOMES


def test_line_and_extra_carry_the_same_fields(logs):
    with logs.at_level(logging.INFO, observability.logger):
        log_event(
            "accepted", channel_id=5, provider_key="teams_bot", event_hash="abcdef012345",
            correlation_id="c0ffee", duration_ms=12.345, error_code=None,
        )
    (record,) = [r for r in logs.records if r.getMessage().startswith("input_channel.event ")]
    assert record.getMessage() == (
        "input_channel.event outcome=accepted channel_id=5 provider_key=teams_bot event_hash=abcdef012345 "
        "correlation_id=c0ffee duration_ms=12.3 error_code=-"
    )
    assert (record.outcome, record.channel_id, record.event_hash) == ("accepted", 5, "abcdef012345")


def test_unknown_outcome_is_a_programming_error():
    with pytest.raises(ValueError, match="unknown input channel outcome"):
        log_event("exploded", channel_id=1, provider_key="p")


def test_values_cannot_forge_log_lines(logs):
    with logs.at_level(logging.INFO, observability.logger):
        log_event("failed", channel_id=None, provider_key="p k\nx=1", error_code="A B\r\nFAKE outcome=accepted")
    message = logs.records[-1].getMessage()
    assert "\n" not in message and "\r" not in message and " FAKE" not in message
    assert message.count("outcome=") == 1
