"""Per-namespace tracked-key cap and overflow bucket of the keyed rate limiter."""

from services.rate_limit_service import RateLimitService


def test_flood_in_one_namespace_never_exhausts_another_namespace():
    svc = RateLimitService(
        key_namespace_max_tracked_keys=3, key_namespace_overflow_multiplier=1
    )
    for i in range(50):  # anonymous IP keys fill and overflow their own namespace
        svc.check_and_consume_key(f"a2a_discovery:10.0.0.{i}", 1)
    state = svc.check_and_consume_key("a2a_client_admin:1:7", 5)
    assert not state.exceeded
    assert state.limit == 5  # its own tracked slot, not the overflow bucket


def test_each_namespace_has_its_own_overflow_bucket():
    svc = RateLimitService(
        key_namespace_max_tracked_keys=1, key_namespace_overflow_multiplier=1
    )
    for ns in ("x", "y"):
        svc.check_and_consume_key(f"{ns}:first", 2)
        assert not svc.check_and_consume_key(f"{ns}:o1", 2).exceeded
        assert not svc.check_and_consume_key(f"{ns}:o2", 2).exceeded
        assert svc.check_and_consume_key(f"{ns}:o3", 2).exceeded


def test_reset_for_tests_clears_keyed_counters():
    svc = RateLimitService()
    svc.check_and_consume_key("n:k", 1)
    assert svc.check_and_consume_key("n:k", 1).exceeded
    svc.reset_for_tests()
    assert not svc.check_and_consume_key("n:k", 1).exceeded
