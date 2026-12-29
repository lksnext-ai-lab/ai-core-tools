"""Tests for utils.oidc.provider (spec: generic-oidc-login)."""

import asyncio
import base64
import hashlib
import hmac
import json
import time
import traceback

import pytest
from joserfc import jws, jwt
from joserfc.jwk import ECKey, RSAKey

from tests.oidc_fake_idp import FakeIdP
from tests.log_capture import capture_all_logs
from utils.oidc import keys as keys_module
from utils.oidc.errors import EmailNotVerifiedError, ProviderUnavailableError, RejectionReason, TokenRejectedError
from utils.oidc.keys import SigningKeyStore
from utils.oidc.provider import OIDCProvider
from utils.oidc.settings import entra_settings, generic_settings

CLIENT_ID = "mattin-web"
TENANT_ID = "11111111-1111-1111-1111-111111111111"
ENTRA_ENV = {"ENTRA_TENANT_ID": TENANT_ID, "ENTRA_CLIENT_ID": CLIENT_ID}
ENTRA_V2 = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"
ENTRA_V1 = f"https://sts.windows.net/{TENANT_ID}/"
LEEWAY = 60  # default of the generic provider
_REMOVE = object()


@pytest.fixture
def idp():
    return FakeIdP()


@pytest.fixture
async def make_provider():
    """Build providers and close them at the end."""
    providers = []

    def make(idp, env=None, **store_options):
        if env is None:
            env = {"OIDC_ISSUER": idp.issuer, "OIDC_CLIENT_ID": CLIENT_ID}
        settings = entra_settings(env) if "ENTRA_TENANT_ID" in env else generic_settings(env)
        store = SigningKeyStore(settings, transport=idp.transport, **store_options)
        providers.append(OIDCProvider(settings, store))
        return providers[-1]

    yield make
    for provider in providers:
        await provider.aclose()


def _claims(issuer, **changes):
    """Claims of a valid ID token. ``_REMOVE`` as a value drops the claim."""
    now = int(time.time())
    claims = {
        "iss": issuer,
        "aud": CLIENT_ID,
        "sub": "subject-1",
        "exp": now + 3600,
        "iat": now,
        "email": "ada@example.com",
        "email_verified": True,
        **changes,
    }
    return {name: value for name, value in claims.items() if value is not _REMOVE}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned(header, payload, signature=b"") -> str:
    """A token built by hand, for shapes that joserfc does not produce."""
    return ".".join([_b64(json.dumps(header).encode()), _b64(json.dumps(payload).encode()), _b64(signature)])


def _signed_bytes(idp, payload: bytes, header=None) -> str:
    """A correctly signed token with any bytes as payload."""
    header = {"alg": "RS256", "kid": "rsa-1", **(header or {})}
    return jws.serialize_compact(header, payload, idp.keys["rsa-1"], algorithms=["RS256"])


def _hs256_with_public_key(idp) -> str:
    signing_input = ".".join(
        _b64(json.dumps(part).encode()) for part in ({"alg": "HS256", "kid": "rsa-1"}, _claims(idp.issuer))
    )
    secret = idp.keys["rsa-1"].as_pem(private=False)
    signature = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def _tampered(idp) -> str:
    header, _, signature = idp.sign(_claims(idp.issuer)).split(".")
    return f"{header}.{_b64(json.dumps(_claims(idp.issuer, sub='someone-else')).encode())}.{signature}"


def _with_claims(**changes):
    return lambda idp: idp.sign(_claims(idp.issuer, **changes))


def _from_now(**offsets):
    return lambda idp: idp.sign(_claims(idp.issuer, **{name: int(time.time()) + off for name, off in offsets.items()}))


async def _assert_refused(call, reason):
    with pytest.raises(TokenRejectedError) as error:
        await call
    assert error.value.reason is reason
    # Nothing else travels with the error: library errors can repeat claims.
    assert str(error.value) == reason.value
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


async def test_both_entra_issuers_are_accepted(make_provider):
    idp = FakeIdP(ENTRA_V2)
    provider = make_provider(idp, ENTRA_ENV)

    for issuer in (ENTRA_V2, ENTRA_V1):
        context = await provider.get_auth_context(idp.sign(_claims(issuer)))
        assert context.token_info.issuer == issuer
    other_tenant = ENTRA_V2.replace("1111", "9999")
    await _assert_refused(provider.get_auth_context(idp.sign(_claims(other_tenant))), RejectionReason.ISSUER)


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        pytest.param(_with_claims(iss="https://other.test"), RejectionReason.ISSUER, id="wrong-issuer"),
        pytest.param(_with_claims(aud="other-app"), RejectionReason.AUDIENCE, id="wrong-audience"),
        pytest.param(_with_claims(aud=[]), RejectionReason.AUDIENCE, id="empty-audience-list"),
        pytest.param(_from_now(exp=-LEEWAY - 30), RejectionReason.EXPIRED, id="expired"),
        pytest.param(_from_now(nbf=LEEWAY + 30), RejectionReason.NOT_YET_VALID, id="nbf-in-the-future"),
        pytest.param(_from_now(iat=LEEWAY + 30), RejectionReason.NOT_YET_VALID, id="iat-in-the-future"),
        pytest.param(_tampered, RejectionReason.SIGNATURE, id="wrong-signature"),
        pytest.param(
            lambda idp: _unsigned({"alg": "none", "kid": "rsa-1"}, _claims(idp.issuer)),
            RejectionReason.ALGORITHM,
            id="alg-none",
        ),
        pytest.param(_hs256_with_public_key, RejectionReason.ALGORITHM, id="hs256-with-public-key"),
        pytest.param(_with_claims(sub=_REMOVE), RejectionReason.MISSING_CLAIM, id="no-sub"),
        pytest.param(_with_claims(sub=""), RejectionReason.MISSING_CLAIM, id="empty-sub"),
        pytest.param(_with_claims(exp=_REMOVE), RejectionReason.MISSING_CLAIM, id="no-exp"),
        pytest.param(_with_claims(iat=_REMOVE), RejectionReason.MISSING_CLAIM, id="no-iat"),
        pytest.param(_with_claims(iss=_REMOVE), RejectionReason.MISSING_CLAIM, id="no-iss"),
        pytest.param(_with_claims(aud=_REMOVE), RejectionReason.MISSING_CLAIM, id="no-aud"),
        pytest.param(
            _with_claims(aud=[CLIENT_ID, "api"], azp="api"), RejectionReason.AUTHORIZED_PARTY, id="wrong-azp"
        ),
        pytest.param(
            _with_claims(aud=[CLIENT_ID, "api"], azp=""), RejectionReason.AUTHORIZED_PARTY, id="empty-azp"
        ),
        pytest.param(_with_claims(aud=[CLIENT_ID, "api"]), RejectionReason.AUTHORIZED_PARTY, id="no-azp"),
        pytest.param(_with_claims(azp="other-app"), RejectionReason.AUTHORIZED_PARTY, id="wrong-azp-one-audience"),
        pytest.param(_with_claims(azp=""), RejectionReason.AUTHORIZED_PARTY, id="empty-azp-one-audience"),
        pytest.param(_with_claims(azp=None), RejectionReason.AUTHORIZED_PARTY, id="null-azp"),
        pytest.param(lambda idp: _signed_bytes(idp, b'["a list"]'), RejectionReason.MALFORMED, id="payload-list"),
        pytest.param(lambda idp: _signed_bytes(idp, b'"text"'), RejectionReason.MALFORMED, id="payload-string"),
        pytest.param(lambda idp: _signed_bytes(idp, b"not json"), RejectionReason.MALFORMED, id="payload-not-json"),
        pytest.param(lambda idp: "", RejectionReason.MALFORMED, id="empty"),
        pytest.param(lambda idp: "not-a-token", RejectionReason.MALFORMED, id="not-a-jwt"),
        pytest.param(lambda idp: "a.b.c.d.e", RejectionReason.MALFORMED, id="encrypted-shape"),
        pytest.param(lambda idp: "\udcff.\udcff.\udcff", RejectionReason.MALFORMED, id="not-utf8"),
        pytest.param(lambda idp: _unsigned(["alg"], {}), RejectionReason.MALFORMED, id="header-list"),
        pytest.param(lambda idp: _unsigned("alg", {}), RejectionReason.MALFORMED, id="header-string"),
        pytest.param(lambda idp: _unsigned({"kid": "rsa-1"}, {}), RejectionReason.MALFORMED, id="no-alg"),
        pytest.param(lambda idp: _unsigned({"alg": ["RS256"]}, {}), RejectionReason.MALFORMED, id="alg-list"),
        pytest.param(lambda idp: _unsigned({"alg": "RS256", "kid": 1}, {}), RejectionReason.MALFORMED, id="kid-number"),
        pytest.param(
            lambda idp: _unsigned({"alg": "RS256", "kid": None}, {}), RejectionReason.MALFORMED, id="kid-null"
        ),
        pytest.param(
            lambda idp: _unsigned({"alg": "RS256", "crit": 5}, {}), RejectionReason.MALFORMED, id="crit-number"
        ),
        pytest.param(
            lambda idp: _signed_bytes(idp, json.dumps(_claims(idp.issuer)).encode(), {"crit": ["b64"], "b64": False}),
            RejectionReason.MALFORMED,
            id="unencoded-payload",
        ),
    ],
)
async def test_invalid_tokens_are_refused(make_provider, idp, token, reason):
    await _assert_refused(make_provider(idp).get_auth_context(token(idp)), reason)


@pytest.mark.parametrize(
    "token",
    [
        lambda idp: _unsigned({"alg": "none"}, _claims(idp.issuer)),
        _hs256_with_public_key,
        lambda idp: _unsigned({"alg": "RS257", "kid": "new"}, _claims(idp.issuer)),
        lambda idp: _unsigned({"alg": "RS256", "kid": ["new"]}, _claims(idp.issuer)),
    ],
    ids=["none", "hs256", "unknown-alg", "kid-list"],
)
async def test_bad_header_causes_no_key_lookup(make_provider, idp, token):
    provider = make_provider(idp)

    with pytest.raises(TokenRejectedError):
        await provider.get_auth_context(token(idp))
    assert idp.discovery_requests == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"sub": ["subject-1"]},
        {"sub": 1},
        {"sub": []},
        {"exp": "9999999999"},
        {"exp": True},
        {"iat": True},
        {"iat": "0"},
        {"nbf": None},
        {"nbf": float("nan")},
        {"exp": float("nan")},
        {"exp": float("inf")},
        {"exp": 1e308},
        {"exp": 10**400},
        {"iat": -(10**400)},
        {"iat": -1},
        {"aud": 1},
        {"aud": {CLIENT_ID: True}},
        {"aud": [CLIENT_ID, 1]},
        {"iss": ["https://idp.test/realms/mattin"]},
        {"auth_time": "yesterday"},
        {"amr": "pwd"},
        {"name": {"first": "Ada"}},
        {"preferred_username": 7},
        {"given_name": ["Ada"]},
        {"family_name": False},
    ],
    ids=repr,
)
async def test_claims_of_unexpected_type_are_refused(make_provider, idp, changes):
    token = idp.sign(_claims(idp.issuer, **changes))

    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.MALFORMED)


@pytest.mark.parametrize(
    "changes", [{"oid": 7}, {"upn": 7, "preferred_username": ""}, {"roles": 1}, {"roles": {"a": 1}}, {"roles": [1]}]
)
async def test_entra_claims_of_unexpected_type_are_refused(make_provider, changes):
    idp = FakeIdP(ENTRA_V2)
    token = idp.sign(_claims(ENTRA_V2, **changes))

    await _assert_refused(make_provider(idp, ENTRA_ENV).get_auth_context(token), RejectionReason.MALFORMED)


@pytest.mark.parametrize(
    "payload",
    [b'{"exp": 1' + b"0" * 5000 + b"}", b'{"a": ' + b"[" * 40000 + b"]" * 40000 + b"}"],
    ids=["number-too-long", "nested-too-deep"],
)
async def test_hostile_json_is_refused(make_provider, idp, payload):
    token = _signed_bytes(idp, payload)

    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.MALFORMED)


async def test_oversized_token_is_refused(make_provider, idp):
    token = idp.sign(_claims(idp.issuer, padding="x" * 200_000))

    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.MALFORMED)


async def test_times_within_the_leeway_are_accepted(make_provider, idp):
    provider = make_provider(idp)

    for offsets in ({"exp": -LEEWAY + 30}, {"nbf": LEEWAY - 30}, {"iat": LEEWAY - 30}):
        assert await provider.get_auth_context(_from_now(**offsets)(idp))
    assert await provider.get_auth_context(idp.sign(_claims(idp.issuer, exp=time.time() + 60.5)))


async def test_several_audiences_with_our_azp_are_accepted(make_provider, idp):
    token = idp.sign(_claims(idp.issuer, aud=[CLIENT_ID, "api"], azp=CLIENT_ID))

    assert await make_provider(idp).get_auth_context(token)


async def test_unverified_email_is_refused(make_provider, idp):
    provider = make_provider(idp)

    with pytest.raises(EmailNotVerifiedError):
        await provider.get_auth_context(idp.sign(_claims(idp.issuer, email_verified=False)))


@pytest.mark.parametrize(
    ("alg", "curve"),
    [("RS384", None), ("RS512", None), ("PS256", None), ("PS384", None), ("PS512", None)]
    + [("ES256", "P-256"), ("ES384", "P-384"), ("ES512", "P-521")],
)
async def test_every_allowed_algorithm_is_accepted(make_provider, idp, alg, curve):
    if curve:
        key = ECKey.generate_key(curve, {"kid": "other", "use": "sig"})
    else:
        key = RSAKey.generate_key(2048, {"kid": "other", "use": "sig"})
    idp.extra_jwks.append(key.as_dict(private=False))
    token = jwt.encode({"alg": alg, "kid": "other"}, _claims(idp.issuer), key, algorithms=[alg])

    assert await make_provider(idp).get_auth_context(token)


@pytest.mark.parametrize(
    ("alg", "header_kid", "signing_kid"),
    [("ES256", "rsa-1", "ec-1"), ("RS256", "ec-1", "rsa-1"), ("PS256", "ec-1", "rsa-1")],
)
async def test_key_that_does_not_fit_the_algorithm_is_refused(make_provider, idp, alg, header_kid, signing_kid):
    token = jwt.encode({"alg": alg, "kid": header_kid}, _claims(idp.issuer), idp.keys[signing_kid], algorithms=[alg])

    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.ALGORITHM)


async def test_curve_that_does_not_fit_the_algorithm_is_refused(make_provider, idp):
    key = ECKey.generate_key("P-384", {"kid": "p384"})
    token = jwt.encode({"alg": "ES384", "kid": "ec-1"}, _claims(idp.issuer), key, algorithms=["ES384"])

    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.ALGORITHM)


@pytest.mark.parametrize("declared", [{"alg": "PS256"}, {"key_ops": ["sign"]}], ids=["alg", "key_ops"])
async def test_limits_declared_by_the_key_are_respected(make_provider, idp, declared):
    key = RSAKey.generate_key(2048, {"kid": "limited"})
    idp.extra_jwks.append({**key.as_dict(private=False), **declared})
    token = jwt.encode({"alg": "RS256", "kid": "limited"}, _claims(idp.issuer), key, algorithms=["RS256"])

    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.ALGORITHM)


async def test_token_without_key_id_needs_a_single_key(make_provider, idp):
    token = idp.sign(_claims(idp.issuer), header={"kid": None})
    await _assert_refused(make_provider(idp).get_auth_context(token), RejectionReason.UNKNOWN_KEY)

    idp.rotate("rsa-1")
    assert await make_provider(idp).get_auth_context(token)


@pytest.mark.parametrize("with_key_id", [True, False])
async def test_key_replaced_without_a_new_key_id_is_accepted(make_provider, idp, with_key_id):
    idp.rotate("rsa-1")  # one key only, so that tokens without a key ID work
    header = {} if with_key_id else {"kid": None}
    provider = make_provider(idp)
    old = idp.sign(_claims(idp.issuer), header=header)
    assert await provider.get_auth_context(old)

    idp.keys["rsa-1"] = RSAKey.generate_key(2048, {"kid": "rsa-1", "use": "sig"})
    provider._keys._last_request_refresh = None  # as if a minute had passed

    assert await provider.get_auth_context(idp.sign(_claims(idp.issuer), header=header))
    await _assert_refused(provider.get_auth_context(old), RejectionReason.SIGNATURE)


async def test_key_replaced_by_another_type_under_the_same_id_is_accepted(make_provider, idp):
    provider = make_provider(idp)
    await provider.get_auth_context(idp.sign(_claims(idp.issuer)))

    idp.keys["rsa-1"] = ECKey.generate_key("P-256", {"kid": "rsa-1", "use": "sig"})
    provider._keys._last_request_refresh = None  # as if a minute had passed

    assert await provider.get_auth_context(idp.sign(_claims(idp.issuer), alg="ES256"))


async def test_wrong_signatures_refresh_once_per_minute(make_provider, idp):
    provider = make_provider(idp)
    await provider.start()

    for _ in range(20):
        await _assert_refused(provider.get_auth_context(_tampered(idp)), RejectionReason.SIGNATURE)
    assert idp.jwks_requests == 2


@pytest.mark.parametrize("header", [{"nonce": "abc"}, {"x5c": ["A" * 3000]}], ids=["unregistered", "certificate"])
async def test_extra_headers_are_accepted(make_provider, idp, header):
    assert await make_provider(idp).get_auth_context(idp.sign(_claims(idp.issuer), header=header))


async def test_entra_leeway_is_five_minutes(make_provider):
    idp = FakeIdP(ENTRA_V2)
    provider = make_provider(idp, ENTRA_ENV)
    now = int(time.time())

    for changes in ({"iat": now + 270}, {"nbf": now + 270}, {"exp": now - 270}):
        assert await provider.get_auth_context(idp.sign(_claims(ENTRA_V2, **changes)))
    for changes, reason in (
        ({"iat": now + 330}, RejectionReason.NOT_YET_VALID),
        ({"nbf": now + 330}, RejectionReason.NOT_YET_VALID),
        ({"exp": now - 330}, RejectionReason.EXPIRED),
    ):
        await _assert_refused(provider.get_auth_context(idp.sign(_claims(ENTRA_V2, **changes))), reason)


async def test_hs256_is_refused_even_if_discovery_lists_it(make_provider, idp):
    idp.discovery = {"id_token_signing_alg_values_supported": ["HS256", "none", "RS256"]}
    provider = make_provider(idp)
    await provider.start()

    await _assert_refused(provider.get_auth_context(_hs256_with_public_key(idp)), RejectionReason.ALGORITHM)
    assert await provider.get_auth_context(idp.sign(_claims(idp.issuer)))


@pytest.mark.parametrize(
    ("claims", "header"),
    [
        ({}, {"typ": "at+jwt"}),
        ({}, {"typ": "AT+JWT"}),
        ({}, {"typ": "application/at+jwt"}),
        ({}, {"typ": "at+jwt "}),
        ({}, {"typ": "logout+jwt"}),
        ({"events": {}}, {}),
        ({"typ": "Bearer"}, {}),
        ({"typ": "Refresh"}, {}),
        ({"typ": ""}, {}),
        ({"typ": None}, {}),
        ({"typ": 1}, {}),
        ({"scp": "access_as_user"}, {}),
        ({"scope": "openid email"}, {}),
        ({"scope": ""}, {}),
        ({"appid": CLIENT_ID}, {}),
        ({"appidacr": "0"}, {}),
        ({"azpacr": "0"}, {}),
        ({"token_use": "access"}, {}),
        ({"token_use": None}, {}),
    ],
    ids=repr,
)
async def test_access_token_does_not_authenticate(make_provider, idp, claims, header):
    provider = make_provider(idp)
    token = idp.sign(_claims(idp.issuer, **claims), header=header)

    await _assert_refused(provider.get_auth_context(token), RejectionReason.TOKEN_TYPE)
    assert (await provider.verify_jwt(token, audience=CLIENT_ID))["sub"] == "subject-1"


@pytest.mark.parametrize(
    ("claims", "header"),
    [({"typ": "ID"}, {}), ({"typ": "id"}, {}), ({"token_use": "id"}, {}), ({}, {"typ": "JWT"}), ({}, {"typ": "ID"})],
    ids=repr,
)
async def test_id_token_markers_are_accepted(make_provider, idp, claims, header):
    token = idp.sign(_claims(idp.issuer, **claims), header=header)

    assert await make_provider(idp).get_auth_context(token)


async def test_verify_jwt_checks_the_given_audience(make_provider, idp):
    provider = make_provider(idp)
    # An access token: another audience and azp, and no email.
    claims = _claims(idp.issuer, aud=["api://mattin", "account"], azp="some-client", email=_REMOVE, amr="pwd")

    assert await provider.verify_jwt(idp.sign(claims), audience="api://mattin") == claims
    await _assert_refused(provider.verify_jwt(idp.sign(claims), audience=CLIENT_ID), RejectionReason.AUDIENCE)


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        (_with_claims(iss="https://other.test"), RejectionReason.ISSUER),
        (_from_now(exp=-LEEWAY - 30), RejectionReason.EXPIRED),
        (_from_now(nbf=LEEWAY + 30), RejectionReason.NOT_YET_VALID),
        (_from_now(iat=LEEWAY + 30), RejectionReason.NOT_YET_VALID),
        (_with_claims(exp=_REMOVE), RejectionReason.MISSING_CLAIM),
        (_with_claims(iat=_REMOVE), RejectionReason.MISSING_CLAIM),
        (_with_claims(sub=_REMOVE), RejectionReason.MISSING_CLAIM),
        (_with_claims(exp=float("nan")), RejectionReason.MALFORMED),
        (_tampered, RejectionReason.SIGNATURE),
        (_hs256_with_public_key, RejectionReason.ALGORITHM),
    ],
)
async def test_verify_jwt_refuses_invalid_tokens(make_provider, idp, token, reason):
    await _assert_refused(make_provider(idp).verify_jwt(token(idp), audience=CLIENT_ID), reason)


@pytest.mark.parametrize(
    ("legacy", "claims", "reason"),
    [
        pytest.param(
            {"ENTRA_VALIDATE_ISSUER": "false"},
            {"iss": ENTRA_V2.replace("1111", "9999")},
            RejectionReason.ISSUER,
            id="other-tenant-without-issuer-check",
        ),
        pytest.param({"ENTRA_VALIDATE_AUDIENCE": "false"}, {}, None, id="normal-token-without-audience-check"),
        pytest.param(
            {"ENTRA_TOKEN_TYPE": "ACCESS_TOKEN"},
            {"aud": f"api://{CLIENT_ID}", "scp": "access_as_user"},
            RejectionReason.AUDIENCE,
            id="access-token-type",
        ),
        pytest.param({"ENTRA_API_VERSION": "v2.0"}, {}, None, id="api-version"),
        pytest.param({}, {"sub": _REMOVE}, RejectionReason.MISSING_CLAIM, id="no-sub"),
        pytest.param({}, {"iat": _REMOVE}, RejectionReason.MISSING_CLAIM, id="no-iat"),
        pytest.param({}, {"azp": "other-app"}, RejectionReason.AUTHORIZED_PARTY, id="other-azp"),
        pytest.param({}, {"scp": "access_as_user"}, RejectionReason.TOKEN_TYPE, id="access-token-for-us"),
    ],
)
async def test_entra_changes_for_existing_deployments(make_provider, legacy, claims, reason):
    idp = FakeIdP(ENTRA_V2)
    provider = make_provider(idp, {**ENTRA_ENV, **legacy})
    token = idp.sign(_claims(ENTRA_V2, **claims))

    if reason is None:
        assert await provider.get_auth_context(token)
    else:
        await _assert_refused(provider.get_auth_context(token), reason)


async def test_unreachable_idp_at_startup_recovers(make_provider, idp, monkeypatch):
    monkeypatch.setattr(keys_module, "RETRY_INTERVAL_SECONDS", 0.01)
    idp.unreachable = True
    provider = make_provider(idp)
    token = idp.sign(_claims(idp.issuer))

    await provider.start()
    # The first joins the load of the startup. The second uses up the refresh of this minute.
    for _ in range(2):
        with pytest.raises(ProviderUnavailableError):
            await provider.get_auth_context(token)
    idp.unreachable = False

    # So only the background retry can load the keys.
    async with asyncio.timeout(2):
        while True:
            try:
                context = await provider.get_auth_context(token)
                break
            except ProviderUnavailableError:
                await asyncio.sleep(0.01)
    assert context.identity.email == "ada@example.com"


async def test_unresponsive_idp_does_not_block_other_requests(make_provider, idp):
    provider = make_provider(idp, http_timeout_seconds=0.2)
    await provider.start()
    known = idp.sign(_claims(idp.issuer))
    await provider.get_auth_context(known)
    idp.add_key("rsa-2")
    idp.never_answers = True
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    waiting = asyncio.create_task(provider.get_auth_context(idp.sign(_claims(idp.issuer), kid="rsa-2")))
    try:
        async with asyncio.timeout(2):
            while idp.discovery_requests < 2:  # the refresh is now waiting for the IdP
                await asyncio.sleep(0.001)
            assert await provider.get_auth_context(known)
            assert not waiting.done()
            with pytest.raises(ProviderUnavailableError):
                await waiting
    finally:
        ticker.cancel()
    assert ticks >= 5


async def test_idp_that_never_answered_gives_unavailable(make_provider, idp):
    idp.never_answers = True
    provider = make_provider(idp, http_timeout_seconds=0.05)

    async with asyncio.timeout(1):
        await provider.start()
        with pytest.raises(ProviderUnavailableError):
            await provider.get_auth_context(idp.sign(_claims(idp.issuer)))


async def test_token_never_appears_in_logs(make_provider, idp, monkeypatch):
    logs = capture_all_logs(monkeypatch)
    provider = make_provider(idp)
    marker = "marker-7f3a9c"
    accepted = idp.sign(_claims(idp.issuer, nonce=marker))
    refused = [
        idp.sign(_claims(idp.issuer, nonce=marker, **changes))
        for changes in ({"aud": marker}, {"iss": f"https://{marker}.test"}, {"exp": 1}, {"given_name": [marker]},
                        {"email_verified": marker}, {"scope": marker})
    ]
    refused.append(idp.sign(_claims(idp.issuer, nonce=marker), header={"kid": "nowhere"}))
    refused.append(accepted[:-8] + "AAAAAAAA")

    await provider.start()
    assert await provider.get_auth_context(accepted)
    errors = []
    for token in refused:
        with pytest.raises((TokenRejectedError, ProviderUnavailableError)) as error:
            await provider.get_auth_context(token)
        errors.append("".join(traceback.format_exception(error.value)))

    output = "\n".join(logs + errors)
    assert logs  # the capture works
    assert marker not in output
    for token in [accepted, *refused]:
        _, payload, signature = token.split(".")
        assert payload not in output
        assert signature not in output


async def test_token_from_discovery_address_issuer_is_refused(make_provider):
    emulator = f"http://localhost:4577/{TENANT_ID}/v2.0"
    discovery_url = f"{emulator}/.well-known/openid-configuration"
    idp = FakeIdP(ENTRA_V2, discovery_url=discovery_url)
    provider = make_provider(idp, {**ENTRA_ENV, "OIDC_DISCOVERY_URL": discovery_url})

    assert await provider.get_auth_context(idp.sign(_claims(ENTRA_V2)))
    await _assert_refused(provider.get_auth_context(idp.sign(_claims(emulator))), RejectionReason.ISSUER)


async def test_discovery_reporting_the_old_entra_issuer_is_refused(make_provider):
    idp = FakeIdP(ENTRA_V2)
    idp.discovery = {"issuer": ENTRA_V1}
    provider = make_provider(idp, ENTRA_ENV)

    with pytest.raises(ProviderUnavailableError):
        await provider.get_auth_context(idp.sign(_claims(ENTRA_V1)))


async def test_providers_do_not_share_keys_or_rules(make_provider):
    first_idp = FakeIdP("https://first.test")
    second_idp = FakeIdP("https://second.test")
    # Same key ID, other key.
    second_idp.keys["rsa-1"] = RSAKey.generate_key(2048, {"kid": "rsa-1", "use": "sig"})
    first = make_provider(first_idp)
    second = make_provider(second_idp)
    token = first_idp.sign(_claims(first_idp.issuer))
    # Loading at startup does not count for the once per minute limit.
    await first.start()
    await second.start()

    assert await first.get_auth_context(token)
    assert await second.get_auth_context(second_idp.sign(_claims(second_idp.issuer)))

    # The first one uses up its refresh of this minute. The second still has its own.
    unknown = first_idp.sign(_claims(first_idp.issuer), header={"kid": "nowhere"})
    await _assert_refused(first.get_auth_context(unknown), RejectionReason.UNKNOWN_KEY)
    with pytest.raises(ProviderUnavailableError):
        await first.get_auth_context(unknown)
    assert first_idp.jwks_requests == 2
    second_idp.add_key("new-2")
    assert await second.get_auth_context(second_idp.sign(_claims(second_idp.issuer), kid="new-2"))

    await _assert_refused(second.get_auth_context(token), RejectionReason.SIGNATURE)
    # Even with the right key, the rules of the other provider refuse it.
    forged = second_idp.sign(_claims(first_idp.issuer))
    await _assert_refused(second.get_auth_context(forged), RejectionReason.ISSUER)
