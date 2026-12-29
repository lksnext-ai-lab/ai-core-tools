"""``peek_key`` / ``refund_key`` of the keyed rate limiter (used by the input channels' webhook)."""

import time
from types import SimpleNamespace

import pytest
from services import rate_limit_service as module
from services.rate_limit_service import RateLimitService


@pytest.fixture
def clock(monkeypatch):
    """Controllable monotonic clock (minutes) for the module under test."""
    now = [time.monotonic()]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))

    def advance_minute() -> None:
        now[0] += 61

    return advance_minute


def test_peek_never_consumes_or_allocates():
    svc = RateLimitService()
    for _ in range(5):
        assert not svc.peek_key("n:k", 2).exceeded
    assert svc._key_counts == {} and svc._key_ns_tracked == {}
    svc.check_and_consume_key("n:k", 2)
    svc.check_and_consume_key("n:k", 2)
    assert svc.peek_key("n:k", 2).exceeded
    assert svc.peek_key("n:other", 2).exceeded is False
    assert svc._key_counts == {"n:k": 2}


def test_peek_with_no_limit_is_unlimited():
    svc = RateLimitService()
    for _ in range(3):
        svc.check_and_consume_key("n:k", 0)
    assert not svc.peek_key("n:k", 0).exceeded and not svc.peek_key("n:k", -1).exceeded


def test_peek_sees_a_rolled_over_window_as_empty(clock):
    svc = RateLimitService()
    svc.check_and_consume_key("n:k", 1)
    assert svc.peek_key("n:k", 1).exceeded
    clock()
    assert not svc.peek_key("n:k", 1).exceeded


def test_refund_gives_one_back_floors_at_zero_and_allocates_nothing():
    svc = RateLimitService()
    state = svc.check_and_consume_key("n:k", 2)
    svc.refund_key("n:k", state.window)
    assert svc._key_counts["n:k"] == 0
    svc.refund_key("n:k", state.window)
    assert svc._key_counts["n:k"] == 0  # never negative
    svc.refund_key("n:never", state.window)
    assert "n:never" not in svc._key_counts and svc._key_ns_tracked == {"n": 1}


def test_refund_after_the_window_rolled_over_does_not_credit_the_new_window(clock):
    svc = RateLimitService()
    old = svc.check_and_consume_key("n:k", 3)
    clock()
    fresh = svc.check_and_consume_key("n:k", 3)  # the new window counts 1
    assert fresh.window != old.window
    svc.refund_key("n:k", old.window)
    assert svc._key_counts["n:k"] == 1
    svc.refund_key("n:k", fresh.window)
    assert svc._key_counts["n:k"] == 0
