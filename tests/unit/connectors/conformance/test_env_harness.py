"""The hermetic environment itself: log capture reaches every logger and the DNS tripwire records attempts."""

import logging
import socket

import pytest

from .checks import check_kit_available
from .dummy_provider import DummyEchoProvider
from .env import make_env
from .inbound_kits import KITS, DummyEchoKit


def test_capture_logs_reaches_isolated_loggers_and_forces_debug(monkeypatch):
    env = make_env(monkeypatch)
    isolated = logging.getLogger("conformance.isolated")
    isolated.propagate = False
    isolated.setLevel(logging.ERROR)
    root_level = logging.getLogger().level
    try:
        with env.capture_logs() as lines:
            isolated.info("isolated-marker")
            logging.getLogger("conformance.plain").debug("plain-marker")
            logging.disable(logging.CRITICAL)  # a hostile global switch is lifted during the capture
            logging.disable(logging.NOTSET)
        assert any("isolated-marker" in line for line in lines)
        assert any("plain-marker" in line for line in lines)
        assert isolated.level == logging.ERROR and logging.getLogger().level == root_level
        assert not isolated.handlers
    finally:
        isolated.propagate = True
        isolated.setLevel(logging.NOTSET)


def test_capture_logs_lifts_a_global_disable(monkeypatch):
    env = make_env(monkeypatch)
    logging.disable(logging.CRITICAL)
    try:
        with env.capture_logs() as lines:
            logging.getLogger("conformance.disabled").warning("disabled-marker")
        assert any("disabled-marker" in line for line in lines)
        assert logging.root.manager.disable == logging.CRITICAL
    finally:
        logging.disable(logging.NOTSET)


def test_dns_attempts_are_recorded_even_when_the_error_is_swallowed(monkeypatch):
    env = make_env(monkeypatch)
    try:
        socket.getaddrinfo("example.com", 443)
    except AssertionError:
        pass  # what fail-closed provider code does with the tripwire's exception
    with pytest.raises(AssertionError, match="real DNS lookup attempted during the check"):
        env.assert_no_dns_attempts()


def test_kit_without_flags_is_rejected(monkeypatch):
    class NoFlagsKit(DummyEchoKit):
        aux_rejectable = None  # type: ignore[assignment]

    monkeypatch.setitem(KITS, "dummy_echo", NoFlagsKit)
    dummy = DummyEchoProvider()
    with pytest.raises(AssertionError, match="lacks the aux_rejectable flag"):
        check_kit_available(dummy, make_env(monkeypatch, dummy))


def test_capture_logs_covers_disabled_loggers_and_loggers_created_during_the_capture(monkeypatch):
    env = make_env(monkeypatch)
    disabled = logging.getLogger("conformance.disabled_logger")
    disabled.disabled = True
    try:
        with env.capture_logs() as lines:
            disabled.warning("disabled-logger-marker")
            fresh = logging.getLogger("conformance.created.during.capture")
            fresh.propagate = False
            fresh.warning("fresh-logger-marker")
        assert any("disabled-logger-marker" in line for line in lines)
        assert any("fresh-logger-marker" in line for line in lines)
        assert disabled.disabled is True
    finally:
        disabled.disabled = False


def test_fake_resolvers_record_the_hosts_they_are_asked_for(monkeypatch):
    import asyncio

    from utils import ssrf_guard

    env = make_env(monkeypatch)
    env.async_dns_answers("20.1.2.3")
    asyncio.run(ssrf_guard.resolve_host_async("one.example.com"))
    assert env.resolutions == ["one.example.com"]
