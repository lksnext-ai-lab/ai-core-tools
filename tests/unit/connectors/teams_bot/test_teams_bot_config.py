"""Unit tests for the Teams bot typed settings."""

import pytest
from connectors.providers.teams_bot.config import (
    TeamsBotChannelSettings,
    parse_teams_bot_settings,
)
from pydantic import SecretStr

APP = "11111111-2222-3333-4444-555555555555"
TENANT = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
OTHER = "99999999-8888-7777-6666-555555555555"
SECRET = "super-secret-value-xyz"
CREDS = {"client_secret": SECRET}


def _single(**extra):
    return {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT, **extra}


def test_valid_single_tenant_normalizes_and_defaults():
    s = parse_teams_bot_settings(_single(), CREDS)
    assert isinstance(s, TeamsBotChannelSettings)
    assert s.public_config.bot_tenant_id == TENANT.lower()
    assert s.public_config.allowed_tenant_ids == (TENANT.lower(),)
    assert s.provider_key == "teams_bot"


def test_multi_tenant_needs_explicit_allowed():
    cfg = {"app_type": "multi_tenant", "bot_app_id": APP}
    with pytest.raises(ValueError, match="Invalid Teams bot configuration"):
        parse_teams_bot_settings(cfg, CREDS)
    s = parse_teams_bot_settings({**cfg, "allowed_tenant_ids": [OTHER.upper()]}, CREDS)
    assert s.public_config.allowed_tenant_ids == (OTHER,)


def test_json_roundtrip_and_fingerprint():
    s = parse_teams_bot_settings(_single(allowed_tenant_ids=[TENANT, OTHER]), CREDS)
    again = parse_teams_bot_settings(s.public_config_json(), s.credentials_json())
    assert again == s and again.fingerprint() == s.fingerprint()
    assert s.credentials_json() == CREDS


@pytest.mark.parametrize("cfg", [
    {"app_type": "single_tenant", "bot_app_id": APP},
    {"app_type": "single_tenant", "bot_app_id": "not-a-guid", "bot_tenant_id": TENANT},
    {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": "zz"},
    {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT, "allowed_tenant_ids": []},
    {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT,
     "allowed_tenant_ids": [OTHER, OTHER.upper()]},
    {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT, "allowed_tenant_ids": ["bad"]},
    {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT, "extra": "x"},
    {"app_type": "other", "bot_app_id": APP},
    {"app_type": "multi_tenant", "bot_app_id": APP,
     "allowed_tenant_ids": [f"00000000-0000-0000-0000-{i:012d}" for i in range(101)]},
    {"app_type": "single_tenant", "bot_app_id": 5, "bot_tenant_id": TENANT},
    {},
])
def test_invalid_config_no_echo(cfg):
    with pytest.raises(ValueError) as exc:
        parse_teams_bot_settings(cfg, CREDS)
    assert str(exc.value) == "Invalid Teams bot configuration"
    assert exc.value.__cause__ is None and exc.value.__suppress_context__
    assert "not-a-guid" not in str(exc.value) and OTHER not in str(exc.value)


@pytest.mark.parametrize("creds", [None, {}])
def test_missing_credentials(creds):
    with pytest.raises(ValueError, match="Teams bot credentials are required"):
        parse_teams_bot_settings(_single(), creds)


@pytest.mark.parametrize("creds", [
    {"client_secret": ""}, {"client_secret": "x" * 513}, {"client_secret": SECRET, "extra": "y"}, {"client_secret": 3},
    {"client_secret": "   \t"},
])
def test_invalid_credentials_no_echo(creds):
    with pytest.raises(ValueError) as exc:
        parse_teams_bot_settings(_single(), creds)
    assert str(exc.value) == "Invalid Teams bot credentials"
    assert SECRET not in str(exc.value)


def test_secret_length_bounds():
    parse_teams_bot_settings(_single(), {"client_secret": "x"})
    parse_teams_bot_settings(_single(), {"client_secret": "x" * 512})


def test_repr_hides_secret():
    s = parse_teams_bot_settings(_single(), CREDS)
    for text in (repr(s), str(s), repr(s.credentials), str(s.credentials)):
        assert SECRET not in text
    assert isinstance(s.credentials.client_secret, SecretStr)


def test_frozen():
    s = parse_teams_bot_settings(_single(), CREDS)
    with pytest.raises(ValueError):
        s.public_config.bot_app_id = OTHER


def test_allowed_tenants_max_100_accepted():
    ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(100)]
    s = parse_teams_bot_settings({"app_type": "multi_tenant", "bot_app_id": APP, "allowed_tenant_ids": ids}, CREDS)
    assert len(s.public_config.allowed_tenant_ids) == 100
