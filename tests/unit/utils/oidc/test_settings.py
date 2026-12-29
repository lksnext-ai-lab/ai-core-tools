"""Tests for utils.oidc.settings (spec: generic-oidc-login)."""

import pytest

from utils import provider as provider_module
from utils.oidc.errors import OIDCConfigurationError
from utils.oidc.settings import (
    ProviderKind,
    load_login_settings,
    require_secure_url,
    startup_warnings,
)

TENANT = "00000000-0000-0000-0000-000000000002"
ENTRA_ISSUER = f"https://login.microsoftonline.com/{TENANT}/v2.0"
GENERIC = {"OIDC_ISSUER": "https://idp.example.com/realms/mattin", "OIDC_CLIENT_ID": "mattin-web"}
ENTRA = {"ENTRA_TENANT_ID": TENANT, "ENTRA_CLIENT_ID": "client-id"}


def _warnings(env):
    return startup_warnings(env, load_login_settings(env))


def _error(env):
    with pytest.raises(OIDCConfigurationError) as error:
        load_login_settings(env)
    return str(error.value)


def test_generic_settings_from_oidc_variables():
    settings = load_login_settings(GENERIC)

    assert settings.kind is ProviderKind.GENERIC
    assert settings.issuer == GENERIC["OIDC_ISSUER"]
    assert settings.accepted_issuers == {GENERIC["OIDC_ISSUER"]}
    assert settings.client_id == "mattin-web"
    assert settings.discovery_url == GENERIC["OIDC_ISSUER"] + "/.well-known/openid-configuration"
    assert settings.leeway_seconds == 60
    assert settings.require_verified_email is True
    assert settings.allow_insecure_http is False
    assert startup_warnings(GENERIC, settings) == []

    # The issuer keeps its trailing slash; the discovery URL does not double it.
    custom = load_login_settings({
        "OIDC_ISSUER": " https://idp.example.com/ ",
        "OIDC_CLIENT_ID": " mattin-web ",
        "OIDC_LEEWAY_SECONDS": "0",
        "OIDC_REQUIRE_VERIFIED_EMAIL": "FALSE",
        "OIDC_DISCOVERY_URL": "https://internal.example.com/discovery",
    })
    assert custom.issuer == "https://idp.example.com/"
    assert custom.accepted_issuers == {"https://idp.example.com/"}
    assert custom.client_id == "mattin-web"
    assert custom.discovery_url == "https://internal.example.com/discovery"
    assert custom.leeway_seconds == 0
    assert custom.require_verified_email is False
    slashed = load_login_settings({**GENERIC, "OIDC_ISSUER": "https://idp.example.com/"})
    assert slashed.discovery_url == "https://idp.example.com/.well-known/openid-configuration"


def test_both_providers_configured_fails_naming_variables():
    message = _error({**GENERIC, **ENTRA})

    assert "OIDC_ISSUER" in message
    assert "ENTRA_TENANT_ID" in message

    # OIDC_CLIENT_ID also feeds the client configuration, so it is not a conflict.
    assert load_login_settings({**ENTRA, "OIDC_CLIENT_ID": "client-id"}).kind is ProviderKind.ENTRA


@pytest.mark.parametrize(
    ("env", "named"),
    [
        ({"OIDC_ISSUER": GENERIC["OIDC_ISSUER"]}, ["OIDC_CLIENT_ID"]),
        ({"OIDC_ISSUER": GENERIC["OIDC_ISSUER"], "OIDC_CLIENT_ID": "  "}, ["OIDC_CLIENT_ID"]),
        ({"ENTRA_TENANT_ID": TENANT}, ["ENTRA_CLIENT_ID"]),
        ({"ENTRA_CLIENT_ID": "client-id"}, ["ENTRA_TENANT_ID"]),
        ({}, ["OIDC_ISSUER", "OIDC_CLIENT_ID", "ENTRA_TENANT_ID", "ENTRA_CLIENT_ID"]),
        ({"OIDC_CLIENT_ID": "mattin-web"}, ["OIDC_ISSUER", "ENTRA_TENANT_ID"]),
        ({**GENERIC, "OIDC_LEEWAY_SECONDS": "301"}, ["OIDC_LEEWAY_SECONDS"]),
        ({**GENERIC, "OIDC_LEEWAY_SECONDS": "-1"}, ["OIDC_LEEWAY_SECONDS"]),
        ({**ENTRA, "ENTRA_LEEWAY": "1.5"}, ["ENTRA_LEEWAY"]),
        ({**ENTRA, "ENTRA_LEEWAY": "301"}, ["ENTRA_LEEWAY"]),
        ({**ENTRA, "ENTRA_LEEWAY": "1_0"}, ["ENTRA_LEEWAY"]),
        ({**GENERIC, "OIDC_ISSUER": "https://idp.example.com/a?b=c"}, ["OIDC_ISSUER"]),
        ({**GENERIC, "OIDC_ISSUER": "https://idp.example.com/a#b"}, ["OIDC_ISSUER"]),
        ({**GENERIC, "OIDC_ISSUER": "https://idp.example.com/a b"}, ["OIDC_ISSUER"]),
        ({**GENERIC, "OIDC_ISSUER": "https://user:pass@idp.example.com/a"}, ["OIDC_ISSUER"]),
        ({**GENERIC, "OIDC_REQUIRE_VERIFIED_EMAIL": "0"}, ["OIDC_REQUIRE_VERIFIED_EMAIL"]),
        ({**ENTRA, "OIDC_ALLOW_INSECURE_HTTP": "yes"}, ["OIDC_ALLOW_INSECURE_HTTP"]),
    ],
)
def test_missing_setting_fails_naming_variable(env, named):
    """Also covers settings that are present but invalid."""
    message = _error(env)

    for variable in named:
        assert variable in message


def test_http_issuer_is_refused_unless_loopback_or_allowed():
    for url in (
        "https://idp.example.com",
        "http://localhost:8180/realms/mattin",
        "http://127.0.0.1:8180",
        "http://127.10.20.30",
        "http://[::1]:8180",
    ):
        require_secure_url(url, "OIDC_ISSUER", allow_insecure_http=False)

    for url in (
        "http://idp.example.com",
        "http://localhost.example.com",
        "http://127.0.0.1.example.com",
        "http://localhost@idp.example.com",
        "http://10.0.0.1",
        "idp.example.com/realms/mattin",
        "//idp.example.com",
        "https://",
        "https://idp.example.com:port",
        "https://[::1",
        "ftp://localhost",
    ):
        with pytest.raises(OIDCConfigurationError, match="OIDC_ISSUER"):
            require_secure_url(url, "OIDC_ISSUER", allow_insecure_http=False)

    insecure = {**GENERIC, "OIDC_ISSUER": "http://keycloak:8080/realms/mattin"}
    assert "OIDC_ISSUER" in _error(insecure)
    allowed = {**insecure, "OIDC_ALLOW_INSECURE_HTTP": "true"}
    assert load_login_settings(allowed).allow_insecure_http is True
    assert any("OIDC_ALLOW_INSECURE_HTTP" in warning for warning in _warnings(allowed))
    # Allowing HTTP does not allow other schemes or relative URLs.
    assert "OIDC_ISSUER" in _error({**allowed, "OIDC_ISSUER": "keycloak:8080"})

    override = {**GENERIC, "OIDC_DISCOVERY_URL": "http://user:s3cret@idp.example.com/discovery"}
    message = _error(override)
    assert "OIDC_DISCOVERY_URL" in message
    assert "s3cret" not in message


def test_entra_preset_from_current_variables():
    env = {
        "ENTRA_TENANT_ID": f" {TENANT} ",
        "ENTRA_CLIENT_ID": " client-id ",
        "ENTRA_CLIENT_SECRET": "",
    }
    settings = load_login_settings(env)

    assert settings.kind is ProviderKind.ENTRA
    assert settings.issuer == ENTRA_ISSUER
    assert settings.accepted_issuers == {ENTRA_ISSUER, f"https://sts.windows.net/{TENANT}/"}
    assert settings.client_id == "client-id"
    assert settings.discovery_url == ENTRA_ISSUER + "/.well-known/openid-configuration"
    assert settings.leeway_seconds == 300
    assert settings.require_verified_email is False
    assert settings.allow_insecure_http is False
    assert startup_warnings(env, settings) == []

    assert load_login_settings({**ENTRA, "ENTRA_LEEWAY": "30"}).leeway_seconds == 30
    assert load_login_settings({**ENTRA, "ENTRA_LEEWAY": " "}).leeway_seconds == 300


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("ENTRA_VALIDATE_ISSUER", "false"),
        ("ENTRA_VALIDATE_ISSUER", "no"),
        ("ENTRA_VALIDATE_AUDIENCE", "False"),
        ("ENTRA_TOKEN_TYPE", "access_token"),
        ("ENTRA_API_VERSION", "v1.0"),
        ("OIDC_LEEWAY_SECONDS", "not-a-number"),
        ("OIDC_REQUIRE_VERIFIED_EMAIL", "true"),
    ],
)
def test_ignored_entra_settings_are_logged(variable, value):
    [warning] = _warnings({**ENTRA, variable: value})

    assert variable in warning


@pytest.mark.parametrize("tenant", ["contoso.onmicrosoft.com", "common", "0" * 32, f"{{{TENANT}}}", f"{TENANT}/x"])
def test_entra_tenant_that_is_not_a_guid_fails(tenant):
    assert "ENTRA_TENANT_ID" in _error({**ENTRA, "ENTRA_TENANT_ID": tenant})

    # Any UUID version is valid. The issuer uses lower case, as Entra does.
    upper = "ABCDEF00-0000-0000-0000-00000000000F"
    settings = load_login_settings({**ENTRA, "ENTRA_TENANT_ID": upper})
    assert settings.issuer == f"https://login.microsoftonline.com/{upper.lower()}/v2.0"


def test_disabled_email_verification_logs_warning():
    [warning] = _warnings({**GENERIC, "OIDC_REQUIRE_VERIFIED_EMAIL": "false"})

    assert "OIDC_REQUIRE_VERIFIED_EMAIL" in warning
    assert _warnings({**GENERIC, "OIDC_REQUIRE_VERIFIED_EMAIL": "true"}) == []
    # The preset never requires it, which is not worth a warning.
    assert _warnings(ENTRA) == []


def test_discovery_override_with_entra_logs_warning():
    url = f"http://localhost:4577/{TENANT}/v2.0/.well-known/openid-configuration"
    env = {**ENTRA, "OIDC_DISCOVERY_URL": url}
    settings = load_login_settings(env)

    assert settings.discovery_url == url
    assert settings.issuer == ENTRA_ISSUER
    assert settings.accepted_issuers == {ENTRA_ISSUER, f"https://sts.windows.net/{TENANT}/"}
    [warning] = startup_warnings(env, settings)
    assert "OIDC_DISCOVERY_URL" in warning


def test_blank_oidc_issuer_selects_entra():
    for blank in ("", "   "):
        env = {**ENTRA, "OIDC_ISSUER": blank, "OIDC_DISCOVERY_URL": blank, "ENTRA_VALIDATE_ISSUER": blank}
        settings = load_login_settings(env)

        assert settings.kind is ProviderKind.ENTRA
        assert startup_warnings(env, settings) == []


def test_local_mode_ignores_oidc_settings(monkeypatch):
    def unexpected(_env):
        raise AssertionError("LOCAL mode must not read the OIDC settings")

    monkeypatch.setattr(provider_module, "load_login_settings", unexpected)
    # In conflict and invalid: any check of them would fail.
    for name, value in {**GENERIC, **ENTRA, "OIDC_LEEWAY_SECONDS": "never"}.items():
        monkeypatch.setenv(name, value)

    for mode in ("LOCAL", "local"):
        monkeypatch.setenv("AICT_LOGIN", mode)
        assert provider_module.load_provider_settings() is None


def test_oidc_mode_reads_the_environment_and_logs_the_warnings(monkeypatch):
    logged = []
    monkeypatch.setattr(provider_module.logger, "warning", logged.append)
    monkeypatch.setattr(provider_module.os, "environ", {**GENERIC, "OIDC_REQUIRE_VERIFIED_EMAIL": "false"})
    monkeypatch.setattr(provider_module.os, "getenv", lambda _name, _default=None: "OIDC")

    settings = provider_module.load_provider_settings()

    assert settings.kind is ProviderKind.GENERIC
    [warning] = logged
    assert "OIDC_REQUIRE_VERIFIED_EMAIL" in warning


@pytest.mark.parametrize("env", [GENERIC, ENTRA])
def test_example_administrator_logs_warning(env):
    assert any("AICT_OMNIADMINS" in text for text in _warnings({**env, "AICT_OMNIADMINS": "a@x.test,Admin@example.com"}))
    assert not any("AICT_OMNIADMINS" in text for text in _warnings({**env, "AICT_OMNIADMINS": "superadmin@example.com"}))
