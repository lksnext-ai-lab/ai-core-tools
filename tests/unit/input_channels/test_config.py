"""Input channels configuration (AD-14): defaults, strict validation, public base URL."""

import pytest
from utils.input_channels_config import (
    InputChannelsConfig,
    InputChannelsConfigError,
    get_input_channels_config,
)

_PREFIX = "INPUT_CHANNELS_"
_SECRET_VALUE = "super-secret-value-xyz"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    import os

    for name in [n for n in os.environ if n.startswith(_PREFIX)]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("A2A_PUBLIC_BASE_URL", raising=False)
    get_input_channels_config.cache_clear()
    yield
    get_input_channels_config.cache_clear()


def test_defaults():
    cfg = get_input_channels_config()
    assert cfg == InputChannelsConfig(
        enabled=True,
        public_base_url=None,
        max_body_bytes=262144,
        ip_rate_limit_per_minute=600,
        channel_rate_limit_per_minute=60,
        sender_rate_limit_per_minute=10,
        max_queued_per_conversation=5,
        max_reply_messages=3,
        max_input_chars=16000,
        event_retention_days=7,
        stuck_event_hours=24,
        max_concurrent_turns=4,
        reply_max_attempts=3,
        reply_max_retry_delay_seconds=30,
        test_rate_limit_per_minute=10,
        max_channels_per_app=20,
    )


def test_config_is_frozen_and_cached():
    cfg = get_input_channels_config()
    assert get_input_channels_config() is cfg
    with pytest.raises(AttributeError):
        cfg.enabled = False  # type: ignore[misc]


def test_overrides(monkeypatch):
    monkeypatch.setenv("INPUT_CHANNELS_ENABLED", "false")
    monkeypatch.setenv("INPUT_CHANNELS_MAX_CONCURRENT_TURNS", " 8 ")
    monkeypatch.setenv("INPUT_CHANNELS_IP_RATE_LIMIT_PER_MINUTE", "0")
    cfg = get_input_channels_config()
    assert (
        cfg.enabled is False
        and cfg.max_concurrent_turns == 8
        and cfg.ip_rate_limit_per_minute == 0
    )


@pytest.mark.parametrize(
    "var,value",
    [
        ("ENABLED", "maybe"),
        ("MAX_BODY_BYTES", "1023"),
        ("MAX_BODY_BYTES", str(10 * 1024 * 1024 + 1)),
        ("MAX_BODY_BYTES", "abc"),
        ("MAX_CONCURRENT_TURNS", "0"),
        ("MAX_CONCURRENT_TURNS", "17"),
        ("REPLY_MAX_ATTEMPTS", "0"),
        ("REPLY_MAX_ATTEMPTS", "11"),
        ("STUCK_EVENT_HOURS", "0"),
        ("EVENT_RETENTION_DAYS", "0"),
        ("CHANNEL_RATE_LIMIT_PER_MINUTE", "-1"),
        ("MAX_QUEUED_PER_CONVERSATION", "-1"),
        ("MAX_REPLY_MESSAGES", "0"),
        ("MAX_REPLY_MESSAGES", "11"),
        ("MAX_INPUT_CHARS", "0"),
        ("MAX_INPUT_CHARS", "65537"),
        ("REPLY_MAX_RETRY_DELAY_SECONDS", "-5"),
        ("REPLY_MAX_RETRY_DELAY_SECONDS", "301"),
        ("TEST_RATE_LIMIT_PER_MINUTE", "1.5"),
        ("MAX_PER_APP", "0"),
        ("MAX_PER_APP", "-3"),
        ("MAX_PER_APP", "many"),
    ],
)
def test_invalid_value_raises_naming_variable_not_value(monkeypatch, var, value):
    monkeypatch.setenv(f"{_PREFIX}{var}", value)
    with pytest.raises(InputChannelsConfigError) as caught:
        get_input_channels_config()
    assert f"{_PREFIX}{var}" in str(caught.value)
    assert isinstance(caught.value, ValueError)


def test_max_channels_per_app_default_and_minimum(monkeypatch):
    assert get_input_channels_config().max_channels_per_app == 20
    get_input_channels_config.cache_clear()
    monkeypatch.setenv("INPUT_CHANNELS_MAX_PER_APP", "1")
    assert get_input_channels_config().max_channels_per_app == 1


def test_error_never_contains_the_raw_value(monkeypatch):
    monkeypatch.setenv("INPUT_CHANNELS_MAX_BODY_BYTES", _SECRET_VALUE)
    with pytest.raises(ValueError) as caught:
        get_input_channels_config()
    assert _SECRET_VALUE not in str(caught.value)


def test_bounds_are_inclusive(monkeypatch):
    monkeypatch.setenv("INPUT_CHANNELS_MAX_BODY_BYTES", "1024")
    monkeypatch.setenv("INPUT_CHANNELS_REPLY_MAX_ATTEMPTS", "10")
    cfg = get_input_channels_config()
    assert cfg.max_body_bytes == 1024 and cfg.reply_max_attempts == 10
    get_input_channels_config.cache_clear()
    monkeypatch.setenv("INPUT_CHANNELS_MAX_BODY_BYTES", str(10 * 1024 * 1024))
    assert get_input_channels_config().max_body_bytes == 10 * 1024 * 1024
    get_input_channels_config.cache_clear()
    monkeypatch.setenv("INPUT_CHANNELS_MAX_INPUT_CHARS", "65536")
    assert get_input_channels_config().max_input_chars == 65536


def test_public_base_url_normalised(monkeypatch):
    monkeypatch.setenv(
        "INPUT_CHANNELS_PUBLIC_BASE_URL", "https://bots.example.com/base/"
    )
    assert (
        get_input_channels_config().public_base_url == "https://bots.example.com/base"
    )


@pytest.mark.parametrize(
    "raw",
    ["ftp://x.example.com", "https://x.example.com/?q=1", "not a url", "https:///path"],
)
def test_malformed_public_base_url_is_ignored(monkeypatch, raw):
    monkeypatch.setenv("INPUT_CHANNELS_PUBLIC_BASE_URL", raw)
    assert get_input_channels_config().public_base_url is None


def test_public_base_url_is_independent_of_a2a(monkeypatch):
    monkeypatch.setenv("A2A_PUBLIC_BASE_URL", "https://a2a.example.com")
    assert get_input_channels_config().public_base_url is None


def test_public_base_url_rejects_credentials_without_logging_the_value(
    monkeypatch, caplog
):
    secret = "hunter2-secret"
    monkeypatch.setenv(
        "INPUT_CHANNELS_PUBLIC_BASE_URL", f"https://user:{secret}@bots.example.com"
    )
    from utils import public_base_url as module

    messages = []
    monkeypatch.setattr(
        module.logger, "warning", lambda msg, *args, **kw: messages.append(msg % args)
    )
    assert get_input_channels_config().public_base_url is None
    text = " ".join(messages)
    assert "INPUT_CHANNELS_PUBLIC_BASE_URL" in text
    assert secret not in text and "bots.example.com" not in text


@pytest.mark.parametrize(
    "raw",
    [
        "https://user@bots.example.com",
        "https://:pw@bots.example.com",
        "https://h:99999",
    ],
)
def test_public_base_url_rejects_userinfo_and_bad_port(monkeypatch, raw):
    monkeypatch.setenv("INPUT_CHANNELS_PUBLIC_BASE_URL", raw)
    assert get_input_channels_config().public_base_url is None


def test_resolve_public_base_url_fallback_chain(monkeypatch):
    from utils.public_base_url import resolve_public_base_url

    monkeypatch.delenv("FRONTEND_URL", raising=False)
    assert (
        resolve_public_base_url("INPUT_CHANNELS_PUBLIC_BASE_URL", "http://req.example/")
        == "http://req.example"
    )
    monkeypatch.setenv("FRONTEND_URL", "https://front.example/")
    assert (
        resolve_public_base_url("INPUT_CHANNELS_PUBLIC_BASE_URL", "http://req.example")
        == "https://front.example"
    )
    monkeypatch.setenv("INPUT_CHANNELS_PUBLIC_BASE_URL", "https://bots.example.com/")
    assert (
        resolve_public_base_url("INPUT_CHANNELS_PUBLIC_BASE_URL", "http://req.example")
        == "https://bots.example.com"
    )
    monkeypatch.delenv("INPUT_CHANNELS_PUBLIC_BASE_URL")
    monkeypatch.delenv("FRONTEND_URL")
    assert resolve_public_base_url(None, None) is None


def test_reply_bounds_accept_their_maximum(monkeypatch):
    monkeypatch.setenv("INPUT_CHANNELS_MAX_REPLY_MESSAGES", "10")
    monkeypatch.setenv("INPUT_CHANNELS_REPLY_MAX_RETRY_DELAY_SECONDS", "300")
    cfg = get_input_channels_config()
    assert (cfg.max_reply_messages, cfg.reply_max_retry_delay_seconds) == (10, 300)
