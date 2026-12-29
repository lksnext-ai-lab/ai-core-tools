"""Tests for utils.oidc.claims (spec: generic-oidc-login)."""

import json
import time
from pathlib import Path

import pytest
from lks_idprovider.types.enums import TokenType

from tests.oidc_fake_idp import FakeIdP
from utils.oidc.claims import resolve_email
from utils.oidc.errors import EmailNotVerifiedError, RejectionReason, TokenRejectedError
from utils.oidc.keys import SigningKeyStore
from utils.oidc.provider import OIDCProvider
from utils.oidc.settings import entra_settings, generic_settings

TENANT_ID = "11111111-1111-1111-1111-111111111111"
CLIENT_ID = "22222222-2222-2222-2222-222222222222"
ENTRA_ENV = {"ENTRA_TENANT_ID": TENANT_ID, "ENTRA_CLIENT_ID": CLIENT_ID}
GENERIC_ENV = {"OIDC_ISSUER": "https://idp.test/realms/mattin", "OIDC_CLIENT_ID": "mattin-web"}

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "entra_auth_context.json"
CASES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.fixture
async def entra():
    """An Entra provider and the fake IdP behind it."""
    settings = entra_settings(ENTRA_ENV)
    idp = FakeIdP(settings.issuer)
    provider = OIDCProvider(settings, SigningKeyStore(settings, transport=idp.transport))
    yield provider, idp
    await provider.aclose()


def _user_data(context) -> dict:
    identity = context.identity
    return {
        "identity": {
            "id": identity.id,
            "username": identity.username,
            "email": identity.email,
            "name": identity.name,
            "first_name": identity.first_name,
            "last_name": identity.last_name,
        },
        "provider": context.provider,
        "scopes": list(context.scopes),
        "roles": [{"name": role.name, "description": role.description} for role in context.roles],
    }


def _reason(claims: dict, env: dict) -> RejectionReason:
    settings = entra_settings(env) if "ENTRA_TENANT_ID" in env else generic_settings(env)
    with pytest.raises(TokenRejectedError) as error:
        resolve_email(claims, settings)
    return error.value.reason


@pytest.mark.parametrize(
    ("claims", "email"),
    [
        ({"email": "mail@x.test", "upn": "upn@x.test", "unique_name": "unique@x.test"}, "mail@x.test"),
        ({"upn": "upn@x.test", "unique_name": "unique@x.test"}, "upn@x.test"),
        ({"unique_name": "unique@x.test"}, "unique@x.test"),
        ({"email": "", "upn": "upn@x.test"}, "upn@x.test"),
        ({"email": "  ", "upn": ["upn@x.test"], "unique_name": "unique@x.test"}, "unique@x.test"),
        ({"email": 7, "upn": "upn@x.test"}, "upn@x.test"),
        # Used as it is: no trimming, no change of case, and email_verified is not looked at.
        ({"email": " Ada@X.test ", "email_verified": False}, " Ada@X.test "),
    ],
)
def test_entra_email_fallback_order(claims, email):
    assert resolve_email(claims, entra_settings(ENTRA_ENV)) == email


@pytest.mark.parametrize("claims", [{}, {"email": ""}, {"email": " "}, {"email": None, "upn": ["a@x.test"]}])
def test_entra_without_any_email_is_refused(claims):
    assert _reason(claims, ENTRA_ENV) is RejectionReason.EMAIL_MISSING


@pytest.mark.parametrize("verified", [False, "true", "True", 1, None, ["true"]])
def test_generic_email_must_be_verified(verified):
    settings = generic_settings(GENERIC_ENV)

    for claims in ({"email": "ada@x.test", "email_verified": verified}, {"email": "ada@x.test"}):
        with pytest.raises(EmailNotVerifiedError):
            resolve_email(claims, settings)
    assert resolve_email({"email": "ada@x.test", "email_verified": True}, settings) == "ada@x.test"


def test_generic_uses_the_email_claim_only():
    claims = {"upn": "ada@x.test", "unique_name": "ada@x.test", "email_verified": True}

    assert _reason(claims, GENERIC_ENV) is RejectionReason.EMAIL_MISSING
    # A missing email is reported as such, not as unverified.
    assert _reason({"email": " ", "email_verified": False}, GENERIC_ENV) is RejectionReason.EMAIL_MISSING


@pytest.mark.parametrize("email", [" ada@x.test", "ada@x.test\n", "ada\x00@x.test", "ada@x.test\udcff", "ada"])
def test_generic_email_that_could_pass_for_another_is_refused(email):
    assert _reason({"email": email, "email_verified": True}, GENERIC_ENV) is RejectionReason.MALFORMED


def test_unverified_email_error_has_the_agreed_values():
    assert EmailNotVerifiedError.status_code == 403
    assert EmailNotVerifiedError.error_code == "EMAIL_NOT_VERIFIED"


@pytest.mark.parametrize("verified", [{}, {"email_verified": False}, {"email_verified": "true"}])
def test_unverified_email_accepted_when_check_disabled(verified):
    settings = generic_settings({**GENERIC_ENV, "OIDC_REQUIRE_VERIFIED_EMAIL": "false"})

    assert resolve_email({"email": "ada@x.test", **verified}, settings) == "ada@x.test"
    with pytest.raises(TokenRejectedError):
        resolve_email(verified, settings)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
async def test_entra_auth_context_matches_current_provider(entra, case):
    provider, idp = entra
    now = int(time.time())
    token = idp.sign({**case["claims"], "iat": now, "nbf": now, "exp": now + 3600})

    if case["expected"]["identity"]["email"] is None:
        with pytest.raises(TokenRejectedError) as error:
            await provider.get_auth_context(token)
        assert error.value.reason is RejectionReason.EMAIL_MISSING
    else:
        assert _user_data(await provider.get_auth_context(token)) == case["expected"]


async def test_auth_context_carries_the_token_data(entra):
    provider, idp = entra
    now = int(time.time())
    claims = {
        "iss": provider.settings.issuer,
        "aud": [CLIENT_ID, "other-api"],
        "azp": CLIENT_ID,
        "sub": "subject-1",
        "oid": "",
        "email": "ada@x.test",
        "roles": ["Admin"],
        "iat": now,
        "exp": now + 3600,
    }
    token = idp.sign(claims)

    context = await provider.get_auth_context(token)

    assert context.identity.id == "subject-1"
    assert context.token_expires_at.timestamp() == now + 3600
    assert context.token_info.token == token
    assert context.token_info.issued_at.timestamp() == now
    assert context.token_info.issuer == provider.settings.issuer
    assert context.token_info.audience == CLIENT_ID
    assert context.token_info.subject == "subject-1"
    assert context.token_info.expires_at.timestamp() == now + 3600
    # The old provider said ACCESS_TOKEN here, but nothing reads it.
    assert context.token_info.token_type is TokenType.ID_TOKEN
    assert list(context.token_info.scopes) == ["Admin"]


async def test_generic_auth_context():
    settings = generic_settings(GENERIC_ENV)
    idp = FakeIdP(settings.issuer)
    provider = OIDCProvider(settings, SigningKeyStore(settings, transport=idp.transport))
    now = int(time.time())
    claims = {
        "iss": settings.issuer,
        "aud": "mattin-web",
        "sub": "subject-1",
        "oid": "not-used",
        "email": "ada@x.test",
        "email_verified": True,
        "upn": "not-used@x.test",
        "given_name": "Ada",
        "roles": ["Admin"],
        "iat": now,
        "exp": now + 3600,
    }
    try:
        without_username = await provider.get_auth_context(idp.sign(claims))
        with_username = await provider.get_auth_context(
            idp.sign({**claims, "preferred_username": "ada", "name": "Ada Example"})
        )
    finally:
        await provider.aclose()

    assert _user_data(without_username) == {
        "identity": {
            "id": "subject-1",
            "username": "ada@x.test",
            "email": "ada@x.test",
            "name": "ada@x.test",
            "first_name": "Ada",
            "last_name": None,
        },
        "provider": "oidc",
        "scopes": [],
        "roles": [],
    }
    assert (with_username.identity.username, with_username.identity.name) == ("ada", "Ada Example")
