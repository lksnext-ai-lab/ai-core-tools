"""The client configuration that ``/api/internal/client-config`` returns (FR-3)."""

import pytest

from config import load_client_config

ISSUER = "https://idp.example.com/realms/mattin"


@pytest.fixture(autouse=True)
def oidc_env(monkeypatch):
    monkeypatch.setenv("AICT_LOGIN", "OIDC")
    for name in ("OIDC_AUTHORITY", "OIDC_CLIENT_ID", "OIDC_ISSUER"):
        monkeypatch.setenv(name, "")


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_values_count_as_not_set(monkeypatch, blank):
    monkeypatch.setenv("OIDC_AUTHORITY", blank)
    monkeypatch.setenv("OIDC_CLIENT_ID", blank)

    config = load_client_config()

    assert config.oidc_authority is None
    assert config.oidc_client_id is None


def test_authority_defaults_to_the_issuer(monkeypatch):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    assert load_client_config().oidc_authority == ISSUER

    monkeypatch.setenv("OIDC_AUTHORITY", "https://browser.example.com")
    assert load_client_config().oidc_authority == "https://browser.example.com"


def test_local_mode_takes_no_authority_from_the_issuer(monkeypatch):
    monkeypatch.setenv("AICT_LOGIN", "LOCAL")
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)

    assert load_client_config().oidc_authority is None
