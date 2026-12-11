"""Per-minute limiters of the webhook (step_017)."""

import pytest
from services.input_channels import rate_limits
from services.rate_limit_service import rate_limit_service


@pytest.fixture(autouse=True)
def _reset():
    rate_limit_service.reset_for_tests()
    yield
    rate_limit_service.reset_for_tests()


def allow(channel=1, sender="s", channel_limit=100, sender_limit=100):
    return not rate_limits.charge_message(
        channel, sender, channel_limit_per_minute=channel_limit, sender_limit_per_minute=sender_limit
    ).limited


def test_sender_budget_is_per_sender_and_per_channel():
    assert [allow(sender="a", sender_limit=2) for _ in range(3)] == [True, True, False]
    assert allow(sender="b", sender_limit=2)  # another sender
    assert allow(channel=2, sender="a", sender_limit=2)  # the same sender in another channel


def test_channel_budget_is_shared_by_all_senders():
    assert [allow(sender=f"s{i}", channel_limit=2) for i in range(3)] == [True, True, False]


def test_a_limited_sender_does_not_spend_the_channel_budget():
    results = [allow(sender="noisy", sender_limit=1, channel_limit=2) for _ in range(5)]
    assert results == [True, False, False, False, False]
    assert allow(sender="quiet", sender_limit=1, channel_limit=2)  # channel budget: 1 of 2 spent so far


def test_zero_means_unlimited():
    assert all(allow(channel_limit=0, sender_limit=0) for _ in range(50))


def test_sender_key_hides_the_external_id_and_is_stable():
    key = rate_limits.sender_key(7, "29:external-user-id")
    assert key == rate_limits.sender_key(7, "29:external-user-id")
    assert "external-user-id" not in key and key.startswith("ic_sender:7:")
    assert key != rate_limits.sender_key(7, "29:external-user-ie")


def test_error_writes_are_allowed_once_per_channel_and_code():
    assert rate_limits.allow_error_write(1, "AUTH_REJECTED")
    assert not rate_limits.allow_error_write(1, "AUTH_REJECTED")
    assert rate_limits.allow_error_write(1, "ACCESS_DENIED")
    assert rate_limits.allow_error_write(2, "AUTH_REJECTED")


# ---- pre-authentication IP budgets and refunds ----------------------------------------------------------------
PUBLIC = "11111111-2222-4333-8444-555555555555"


def tracked(namespace):
    return rate_limit_service._key_ns_tracked.get(namespace, 0)


def test_preflight_only_peeks_and_never_allocates():
    assert rate_limits.preflight("1.2.3.4", 5) is None
    assert tracked("ic_ceil") == 0 and rate_limit_service._key_counts == {}


def test_preflight_reports_a_spent_ceiling_with_a_retry_after():
    ceiling = 5 * rate_limits.IP_CEILING_MULTIPLIER
    for _ in range(ceiling):
        rate_limit_service.check_and_consume_key("ic_ceil:1.2.3.4", ceiling)
    retry = rate_limits.preflight("1.2.3.4", 5)
    assert retry is not None and 1 <= retry <= 60
    assert rate_limits.preflight("9.9.9.9", 5) is None


def test_unresolved_requests_share_one_key_per_ip_and_are_capped_at_the_limit():
    assert [rate_limits.charge_unresolved("1.2.3.4", 2) for _ in range(3)][:2] == [None, None]
    assert rate_limits.charge_unresolved("1.2.3.4", 2) is not None
    assert tracked("ic_unres") == 1 and tracked("ic_ipch") == 0


def test_a_channel_over_its_budget_does_not_charge_the_ceiling():
    assert rate_limits.charge_resolved("ip", PUBLIC, 1) is None
    assert rate_limits.charge_resolved("ip", PUBLIC, 1) is not None
    assert rate_limit_service._key_counts["ic_ceil:ip"] == 1


def test_refund_gives_back_exactly_what_was_spent():
    charge = rate_limits.charge_message(1, "s", channel_limit_per_minute=5, sender_limit_per_minute=5)
    assert (charge.limited, charge.sender_spent, charge.channel_spent) == (False, True, True)
    rate_limits.refund_message(charge)
    assert rate_limit_service._key_counts[rate_limits.sender_key(1, "s")] == 0
    assert rate_limit_service._key_counts[rate_limits.channel_key(1)] == 0
    limited = rate_limits.charge_message(2, "s", channel_limit_per_minute=5, sender_limit_per_minute=1)
    over = rate_limits.charge_message(2, "s", channel_limit_per_minute=5, sender_limit_per_minute=1)
    assert over.limited and not over.sender_spent and not over.channel_spent
    rate_limits.refund_message(over)  # nothing was spent: nothing is given back
    assert rate_limit_service._key_counts[rate_limits.sender_key(2, "s")] == 1
    del limited


def test_a_denied_unresolved_flood_still_charges_the_ceiling_so_preflight_trips():
    limit = 2
    ceiling = limit * rate_limits.IP_CEILING_MULTIPLIER
    for _ in range(ceiling):
        rate_limits.charge_unresolved("1.2.3.4", limit)
    assert rate_limits.preflight("1.2.3.4", limit) is not None
    assert rate_limits.preflight("5.6.7.8", limit) is None  # another IP is untouched
    assert tracked("ic_unres") == 1


def test_preflight_peeks_an_over_budget_channel_without_spending_the_ceiling():
    assert rate_limits.charge_resolved("ip", PUBLIC, 1) is None
    assert rate_limits.charge_resolved("ip", PUBLIC, 1) is not None
    assert rate_limits.preflight("ip", 1, PUBLIC) is not None
    other = "99999999-2222-4333-8444-555555555555"
    assert rate_limits.preflight("ip", 1, other) is None  # another channel on the same IP still passes
    assert rate_limit_service._key_counts["ic_ceil:ip"] == 1
    assert tracked("ic_ipch") == 1  # peeking another id allocated nothing


def test_refund_after_a_window_rollover_is_a_noop(monkeypatch):
    import time
    from types import SimpleNamespace

    from services import rate_limit_service as module

    now = [time.monotonic()]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    charge = rate_limits.charge_message(3, "s", channel_limit_per_minute=5, sender_limit_per_minute=5)
    now[0] += 61
    rate_limit_service.check_and_consume_key(rate_limits.sender_key(3, "s"), 5)  # new window: 1
    rate_limits.refund_message(charge)
    assert rate_limit_service._key_counts[rate_limits.sender_key(3, "s")] == 1
