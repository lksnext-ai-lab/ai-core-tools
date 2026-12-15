"""Unit tests for utils.a2a_client_config and utils.a2a_hops (step_003)."""

import ipaddress
import logging
import os
from collections.abc import Mapping

import pytest

from utils import a2a_client_config
from utils.a2a_client_config import (
    A2AClientConfigError,
    get_a2a_client_config,
    log_effective_a2a_client_config,
    parse_private_allowlist,
)
from utils.a2a_hops import A2A_HOP_CONTEXT_KEY, A2A_HOP_MALFORMED, A2A_HOP_METADATA_KEY, read_hop

_ALLOWLIST = "A2A_CLIENT_ALLOWED_PRIVATE_HOSTS"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in [n for n in os.environ if n.startswith("A2A_CLIENT_")]:
        monkeypatch.delenv(name)
    get_a2a_client_config.cache_clear()
    yield
    get_a2a_client_config.cache_clear()


def test_defaults():
    cfg = get_a2a_client_config()
    assert cfg.enabled is True
    assert cfg.allowed_private_hosts == frozenset()
    assert cfg.allowed_private_networks == ()
    assert cfg.max_hops == 5
    assert cfg.connect_timeout_s == 5
    assert cfg.card_timeout_s == 10
    assert cfg.card_max_bytes == 256 * 1024
    assert cfg.call_timeout_s == 120
    assert cfg.cancel_timeout_s == 10
    assert cfg.max_response_bytes == 140 * 1024 * 1024
    assert cfg.max_result_chars == 20000
    assert cfg.max_concurrent_calls == 16
    assert cfg.admin_rate_limit_per_minute == 10
    assert (cfg.send_max_files, cfg.send_max_file_bytes, cfg.send_max_total_bytes) == (
        5, 10 * 1024 * 1024, 20 * 1024 * 1024,
    )
    assert (cfg.receive_max_files, cfg.receive_max_file_bytes, cfg.receive_max_total_bytes) == (
        10, 50 * 1024 * 1024, 100 * 1024 * 1024,
    )
    assert cfg.receive_time_budget_s == 30
    assert cfg.ssrf_policy.allowed_schemes == ("https", "http")
    assert cfg.ssrf_policy.plain_http_only_for_allowlisted is True


def test_get_is_cached():
    assert get_a2a_client_config() is get_a2a_client_config()


@pytest.mark.parametrize(
    "entry", ["*.corp", "http://x", "10.0.0.1/8", "host:443", "a..b", "-x.com", "x-.com", "a/b", "999.1.1.1", "a" * 64,
        "10.0.0.0x1", "1.2.3", "10", "fe80::1%eth0", "10.0.0.0%1/8"]
)
def test_malformed_entry_raises_naming_entry(entry):
    with pytest.raises(A2AClientConfigError) as exc:
        parse_private_allowlist(f"ok.corp, {entry}")
    assert repr(entry) in str(exc.value)


def test_malformed_entry_fails_get_config(monkeypatch):
    monkeypatch.setenv(_ALLOWLIST, "good.corp,*.bad")
    with pytest.raises(A2AClientConfigError, match=r"\*\.bad"):
        get_a2a_client_config()


def test_valid_mixed_list():
    hosts, networks = parse_private_allowlist(" Agents.Corp , ,10.0.0.0/8,192.168.1.5, fd00::1,fd00::/8,localhost,")
    assert hosts == frozenset({"agents.corp", "localhost"})
    assert set(networks) == {
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("192.168.1.5/32"),
        ipaddress.ip_network("fd00::1/128"),
        ipaddress.ip_network("fd00::/8"),
    }


def test_empty_list():
    assert parse_private_allowlist("") == (frozenset(), ())
    assert parse_private_allowlist(" , ") == (frozenset(), ())


def test_policy_built_from_allowlist(monkeypatch):
    monkeypatch.setenv(_ALLOWLIST, "agents.corp,10.0.0.0/8")
    policy = get_a2a_client_config().ssrf_policy
    assert policy.allowed_private_hosts == frozenset({"agents.corp"})
    assert policy.check_url("http://agents.corp/x") is None
    assert policy.check_url("http://example.com/x") is not None
    assert policy.check_url("https://example.com/x") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("true", True), ("1", True), ("YES", True), ("false", False), ("0", False), ("off", False), ("maybe", True)],
)
def test_kill_switch_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("A2A_CLIENT_ENABLED", raw)
    assert get_a2a_client_config().enabled is expected


def test_malformed_numbers_fall_back(monkeypatch):
    monkeypatch.setenv("A2A_CLIENT_MAX_HOPS", "abc")
    monkeypatch.setenv("A2A_CLIENT_CALL_TIMEOUT_S", "-3")
    monkeypatch.setenv("A2A_CLIENT_CARD_MAX_KB", "0")
    monkeypatch.setenv("A2A_CLIENT_MAX_CONCURRENT_CALLS", "0")
    cfg = get_a2a_client_config()
    assert cfg.max_hops == 5
    assert cfg.call_timeout_s == 120
    assert cfg.card_max_bytes == 256 * 1024
    assert cfg.max_concurrent_calls == 0


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


@pytest.fixture
def a2a_caplog(caplog):
    # The project logger does not propagate by default; attach caplog's handler directly.
    a2a_client_config.logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger=a2a_client_config.logger.name)
    yield caplog
    a2a_client_config.logger.removeHandler(caplog.handler)


def _log_for(monkeypatch, allowlist):
    monkeypatch.setenv(_ALLOWLIST, allowlist)
    log_effective_a2a_client_config(get_a2a_client_config())


def test_hard_blocked_network_warns(monkeypatch, a2a_caplog):
    _log_for(monkeypatch, "127.0.0.0/8,169.254.169.254,10.0.0.0/8,secret.corp")
    messages = _warnings(a2a_caplog)
    assert len(messages) == 2
    assert any("127.0.0.0/8" in m and "no effect" in m for m in messages)
    assert any("169.254.169.254/32" in m and "no effect" in m for m in messages)
    infos = [r for r in a2a_caplog.records if r.levelno == logging.INFO and "A2A client" in r.getMessage()]
    assert len(infos) == 1


@pytest.mark.parametrize("entry", ["0.0.0.0/0", "::/0", "0.0.0.0/1", "8.0.0.0/8", "fc00::/6"])
def test_over_broad_networks_warn_not_no_effect(monkeypatch, a2a_caplog, entry):
    _log_for(monkeypatch, entry)
    messages = _warnings(a2a_caplog)
    assert len(messages) == 1
    assert "over-broad" in messages[0]
    assert "no effect" not in messages[0]


def test_partially_blocked_network_is_not_no_effect(monkeypatch, a2a_caplog):
    # 169.254.0.0/15 reaches 169.255.x.x, which is not hard-blocked.
    _log_for(monkeypatch, "169.254.0.0/15")
    messages = _warnings(a2a_caplog)
    assert len(messages) == 1
    assert "no effect" not in messages[0]


@pytest.mark.parametrize("entry", ["10.0.0.0/8", "192.168.1.0/24", "fd00::/48", "100.64.0.0/10"])
def test_normal_private_networks_do_not_warn(monkeypatch, a2a_caplog, entry):
    _log_for(monkeypatch, entry)
    assert _warnings(a2a_caplog) == []


def test_no_warning_for_default_config(a2a_caplog):
    log_effective_a2a_client_config(get_a2a_client_config())
    assert _warnings(a2a_caplog) == []


def test_protection_off_warnings(monkeypatch, a2a_caplog):
    monkeypatch.setenv("A2A_CLIENT_MAX_CONCURRENT_CALLS", "0")
    monkeypatch.setenv("A2A_CLIENT_ADMIN_RATE_LIMIT_PER_MINUTE", "0")
    log_effective_a2a_client_config(get_a2a_client_config())
    messages = _warnings(a2a_caplog)
    assert any("MAX_CONCURRENT_CALLS=0" in m for m in messages)
    assert any("ADMIN_RATE_LIMIT_PER_MINUTE=0" in m for m in messages)


def test_inconsistent_file_caps_warn(monkeypatch, a2a_caplog):
    monkeypatch.setenv("A2A_CLIENT_SEND_MAX_FILE_BYTES", "30000000")
    monkeypatch.setenv("A2A_CLIENT_RECEIVE_MAX_FILE_BYTES", "200000000")
    monkeypatch.setenv("A2A_CLIENT_RECEIVE_MAX_TOTAL_BYTES", "150000000")
    monkeypatch.setenv("A2A_CLIENT_MAX_RESPONSE_MB", "10")
    log_effective_a2a_client_config(get_a2a_client_config())
    messages = " ".join(_warnings(a2a_caplog))
    assert "SEND_MAX_FILE_BYTES exceeds" in messages
    assert "RECEIVE_MAX_FILE_BYTES exceeds" in messages
    assert "x4/3" in messages


def test_negative_admin_rate_limit_falls_back(monkeypatch):
    monkeypatch.setenv("A2A_CLIENT_ADMIN_RATE_LIMIT_PER_MINUTE", "-1")
    assert get_a2a_client_config().admin_rate_limit_per_minute == 10


@pytest.mark.parametrize("raw", ["inf", "nan", "0", "-1", "abc"])
def test_bad_float_seconds_fall_back(monkeypatch, raw):
    monkeypatch.setenv("A2A_CLIENT_CALL_TIMEOUT_S", raw)
    monkeypatch.setenv("A2A_CLIENT_CARD_TIMEOUT_S", raw)
    cfg = get_a2a_client_config()
    assert cfg.call_timeout_s == 120
    assert cfg.card_timeout_s == 10


def test_timeouts_are_clamped(monkeypatch):
    monkeypatch.setenv("A2A_CLIENT_CALL_TIMEOUT_S", "5000")
    monkeypatch.setenv("A2A_CLIENT_CONNECT_TIMEOUT_S", "500")
    monkeypatch.setenv("A2A_CLIENT_CARD_TIMEOUT_S", "500")
    monkeypatch.setenv("A2A_CLIENT_CANCEL_TIMEOUT_S", "500")
    monkeypatch.setenv("A2A_CLIENT_RECEIVE_TIME_BUDGET_S", "5000")
    cfg = get_a2a_client_config()
    assert cfg.call_timeout_s == 900
    assert cfg.connect_timeout_s == 60
    assert cfg.card_timeout_s == 60
    assert cfg.cancel_timeout_s == 60
    assert cfg.receive_time_budget_s == 300


def test_connect_and_card_clamped_to_call_timeout(monkeypatch):
    monkeypatch.setenv("A2A_CLIENT_CALL_TIMEOUT_S", "3")
    cfg = get_a2a_client_config()
    assert cfg.connect_timeout_s == 3
    assert cfg.card_timeout_s == 3


def test_max_hops_bounds(monkeypatch):
    monkeypatch.setenv("A2A_CLIENT_MAX_HOPS", "0")
    assert get_a2a_client_config().max_hops == 0
    get_a2a_client_config.cache_clear()
    monkeypatch.setenv("A2A_CLIENT_MAX_HOPS", "5000")
    assert get_a2a_client_config().max_hops == 5


def test_hostname_over_rejection_guard():
    hosts, _ = parse_private_allowlist("my-host1.corp,a1,x.1y")
    assert hosts == frozenset({"my-host1.corp", "a1", "x.1y"})


@pytest.mark.asyncio
async def test_lifespan_fails_on_bad_allowlist(monkeypatch):
    import main

    monkeypatch.setenv(_ALLOWLIST, "*.bad")
    monkeypatch.setattr(main, "validate_secret_key", lambda: None)
    with pytest.raises(A2AClientConfigError, match=r"\*\.bad"):
        async with main.lifespan(main.app):
            pass  # pragma: no cover


def test_hop_constants():
    assert A2A_HOP_METADATA_KEY == "mattin.ai/hop"
    assert A2A_HOP_CONTEXT_KEY == "a2a_hop"


BAD = A2A_HOP_MALFORMED


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (None, 0),
        ({}, 0),
        ("x", 0),
        ({"other": 3}, 0),
        ({A2A_HOP_METADATA_KEY: 3}, 3),
        ({A2A_HOP_METADATA_KEY: 0}, 0),
        ({A2A_HOP_METADATA_KEY: 2.0}, 2),
        ({A2A_HOP_METADATA_KEY: 1000}, 1000),
        ({A2A_HOP_METADATA_KEY: 5000}, 1000),
        ({A2A_HOP_METADATA_KEY: 1e300}, 1000),
        ({A2A_HOP_METADATA_KEY: -1}, BAD),
        ({A2A_HOP_METADATA_KEY: -1.0}, BAD),
        ({A2A_HOP_METADATA_KEY: 2.5}, BAD),
        ({A2A_HOP_METADATA_KEY: float("nan")}, BAD),
        ({A2A_HOP_METADATA_KEY: float("inf")}, BAD),
        ({A2A_HOP_METADATA_KEY: "3"}, BAD),
        ({A2A_HOP_METADATA_KEY: True}, BAD),
        ({A2A_HOP_METADATA_KEY: None}, BAD),
        ({A2A_HOP_METADATA_KEY: [1]}, BAD),
    ],
)
def test_read_hop(metadata, expected):
    assert read_hop(metadata) == expected


def test_malformed_hop_exceeds_any_configurable_max(monkeypatch):
    monkeypatch.setenv("A2A_CLIENT_MAX_HOPS", "100")
    assert A2A_HOP_MALFORMED > get_a2a_client_config().max_hops
    assert read_hop({A2A_HOP_METADATA_KEY: 5000}) > get_a2a_client_config().max_hops


def test_read_hop_round_trips_through_sdk_struct():
    from a2a.types import Message
    from google.protobuf.json_format import MessageToDict

    msg = Message()
    msg.metadata.update({A2A_HOP_METADATA_KEY: 3})
    assert read_hop(MessageToDict(msg.metadata)) == 3
    # Contract with the exact-pinned SDK: the Struct behaves as a Mapping, so the
    # server can pass it straight in. A protobuf bump that breaks this must fail
    # here, because a silent 0 would defeat the hop-limit loop guard.
    assert isinstance(msg.metadata, Mapping)
    assert read_hop(msg.metadata) == 3
