"""Unit tests for the pure Teams bot token validation (AC-6, AC-48)."""

import base64
import hashlib
import hmac
import json
import time
from types import MappingProxyType

import jwt
import pytest
from connectors.core.inbound_types import InboundAuthError, InboundErrorCode
from connectors.core.jwks import KeySnapshot
from connectors.providers.teams_bot.auth import (
    IssuerKind,
    KeySource,
    key_source,
    peek_token,
    select_issuer,
    validate_activity_request,
)
from connectors.providers.teams_bot.config import parse_teams_bot_settings
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

APP = "11111111-2222-3333-4444-555555555555"
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_TENANT = "99999999-8888-7777-6666-555555555555"
SVC = "https://smba.trafficmanager.net/emea/"
BF_ISS = "https://api.botframework.com"
V1 = f"https://sts.windows.net/{TENANT}/"
V2 = f"https://login.microsoftonline.com/{TENANT}/v2.0"
SECRET = {"client_secret": "s3cr3t-value"}


def _gen():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


BF_KEY, ENTRA_KEY = _gen(), _gen()


def _b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


def _jwk(key, kid, **extra):
    nums = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "n": _b64(nums.n), "e": _b64(nums.e), "use": "sig", **extra}


def _snap(*jwks):
    return KeySnapshot(keys=MappingProxyType({j["kid"]: MappingProxyType(j) for j in jwks}), fetched_at=0.0)


BF_SNAP = _snap(_jwk(BF_KEY, "bf", endorsements=["msteams"]))
BF_NOENDORSE = _snap(_jwk(BF_KEY, "bf"))
BF_OTHER_ENDORSE = _snap(_jwk(BF_KEY, "bf", endorsements=["webchat"]))
ENTRA_SNAP = _snap(_jwk(ENTRA_KEY, "en"))


def settings(app_type="single_tenant"):
    cfg = {"app_type": app_type, "bot_app_id": APP}
    if app_type == "single_tenant":
        cfg["bot_tenant_id"] = TENANT
    else:
        cfg["allowed_tenant_ids"] = [TENANT]
    return parse_teams_bot_settings(cfg, SECRET)


def token(key=BF_KEY, kid="bf", iss=BF_ISS, aud=APP, svc=SVC, alg="RS256", exp=300, nbf=None, drop=(), **extra):
    now = int(time.time())
    claims = {"iss": iss, "aud": aud, "exp": now + exp, "serviceurl": svc, **extra}
    if nbf is not None:
        claims["nbf"] = now + nbf
    for name in drop:
        claims.pop(name, None)
    headers = {"kid": kid} if kid else {}
    return jwt.encode(claims, key, algorithm=alg, headers=headers)


def _hs256(secret: bytes, claims: dict) -> str:
    """Built by hand: PyJWT refuses to sign HS256 with a PEM public key, which is exactly the attack to simulate."""

    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    signing = f"{enc({'alg': 'HS256', 'typ': 'JWT', 'kid': 'bf'})}.{enc(claims)}"
    sig = hmac.new(secret, signing.encode(), hashlib.sha256).digest()
    return f"{signing}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def body(**over):
    act = {"type": "message", "channelId": "msteams", "serviceUrl": SVC, "text": "hi"}
    act.update(over)
    return json.dumps(act).encode()


def run(tok=None, *, snap=BF_SNAP, issuer=IssuerKind.BOT_FRAMEWORK, data=None, st=None, header=None, keys=None):
    return validate_activity_request(
        authorization=header if header is not None else f"Bearer {tok}",
        body=body() if data is None else data,
        settings=st or settings(),
        issuer=issuer,
        keys={key_source(issuer): snap} if keys is None else keys,
    )


def rejected(code=InboundErrorCode.AUTH_REJECTED, tok=None, **kw):
    with pytest.raises(InboundAuthError) as exc:
        run(tok, **kw)
    assert exc.value.code == code
    assert str(exc.value) == "inbound authentication failed"
    return exc.value


def test_valid_token_returns_claims_and_activity():
    claims, activity = run(token())
    assert claims == {"iss": BF_ISS, "aud": APP, "kid": "bf", "serviceUrl": SVC}
    assert activity["text"] == "hi"


def test_valid_token_multi_tenant_bot_framework():
    claims, _ = run(token(), st=settings("multi_tenant"))
    assert claims["iss"] == BF_ISS


# ---- AC-6 negatives -------------------------------------------------------------------------------------------

def test_missing_header():
    rejected(header="")
    rejected(header=None)


@pytest.mark.parametrize("scheme", ["Basic", "Token", ""])
def test_wrong_scheme(scheme):
    rejected(header=f"{scheme} {token()}")


def test_scheme_case_insensitive():
    run(token(), header=f"bEaReR {token()}")


def test_alg_none():
    forged = jwt.encode({"iss": BF_ISS, "aud": APP, "exp": int(time.time()) + 60, "serviceurl": SVC},
                        None, algorithm="none", headers={"kid": "bf"})
    rejected(tok=forged)


def test_alg_hs256_with_public_key_as_secret():
    pem = BF_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    claims = {"iss": BF_ISS, "aud": APP, "exp": int(time.time()) + 60, "serviceurl": SVC}
    forged = _hs256(pem, claims)
    rejected(tok=forged)


def test_invalid_signature():
    rejected(tok=token(key=ENTRA_KEY))


def test_kid_absent_from_snapshot():
    rejected(tok=token(kid="unknown"))


def test_missing_kid_header():
    rejected(tok=token(kid=None))


def test_wrong_issuer():
    rejected(tok=token(iss="https://evil.example.com"))


def test_wrong_audience():
    rejected(tok=token(aud="00000000-0000-0000-0000-000000000000"))


def test_expired_beyond_skew():
    rejected(InboundErrorCode.TOKEN_EXPIRED, tok=token(exp=-400))


def test_expired_within_skew_accepted():
    run(token(exp=-60))


def test_missing_exp_rejected():
    rejected(tok=token(drop=("exp",)))


def test_nbf_future_beyond_skew():
    rejected(InboundErrorCode.TOKEN_NOT_YET_VALID, tok=token(nbf=400))


def test_nbf_future_within_skew_accepted():
    run(token(nbf=60))


def test_key_without_endorsement():
    rejected(tok=token(), snap=BF_NOENDORSE)
    rejected(tok=token(), snap=BF_OTHER_ENDORSE)


def test_missing_service_url_claim():
    rejected(tok=token(drop=("serviceurl",)))


def test_service_url_mismatch():
    rejected(tok=token(), data=body(serviceUrl="https://smba.trafficmanager.net/other/"))
    rejected(tok=token(), data=body(serviceUrl=None))


def test_non_string_service_url_claim():
    rejected(tok=token(svc=5), data=body(serviceUrl=5))


def test_channel_not_msteams():
    rejected(tok=token(), data=body(channelId="webchat"))


@pytest.mark.parametrize("data", [b"not json", b"[1]", b'"x"', b"", b"\xff\xfe"])
def test_body_not_json_object(data):
    rejected(tok=token(), data=data)


def test_oversize_token():
    big = token(extra="x" * 20000)
    assert len(big) > 16384
    rejected(tok=big)


# ---- peek / select --------------------------------------------------------------------------------------------

def test_peek_ok():
    peek = peek_token(f"Bearer {token()}")
    assert (peek.kid, peek.iss, peek.alg) == ("bf", BF_ISS, "RS256")
    assert "bf" not in repr(peek)


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "Bearer ", "Bearer not.a.jwt", "abc"])
def test_peek_none(header):
    assert peek_token(header) is None


def test_peek_oversize_and_missing_kid():
    assert peek_token("Bearer " + token(extra="x" * 20000)) is None
    assert peek_token("Bearer " + token(kid=None)) is None
    assert peek_token("bearer " + token()) is not None


def test_select_issuer():
    st = settings()
    assert select_issuer(BF_ISS, st) is IssuerKind.BOT_FRAMEWORK
    assert select_issuer(V1, st) is IssuerKind.ENTRA_V1
    assert select_issuer(V2, st) is IssuerKind.ENTRA_V2
    assert select_issuer(f"https://sts.windows.net/{OTHER_TENANT}/", st) is None
    assert select_issuer(V1.rstrip("/"), st) is None
    assert select_issuer(V2 + "/", st) is None
    assert select_issuer(V2.upper(), st) is None
    mt = settings("multi_tenant")
    assert select_issuer(BF_ISS, mt) is IssuerKind.BOT_FRAMEWORK
    assert select_issuer(V1, mt) is None and select_issuer(V2, mt) is None


def test_key_source_shared_by_entra():
    assert key_source(IssuerKind.BOT_FRAMEWORK) is KeySource.BOT_FRAMEWORK
    assert key_source(IssuerKind.ENTRA_V1) is key_source(IssuerKind.ENTRA_V2) is KeySource.ENTRA


# ---- AC-48 matrix ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("iss", "kind"), [(V1, IssuerKind.ENTRA_V1), (V2, IssuerKind.ENTRA_V2)])
def test_entra_issuers_share_one_snapshot(iss, kind):
    tok = token(key=ENTRA_KEY, kid="en", iss=iss, tid=TENANT.upper())
    assert select_issuer(peek_token(f"Bearer {tok}").iss, settings()) is kind
    claims, _ = run(tok, snap=ENTRA_SNAP, issuer=kind)
    assert claims["iss"] == iss and claims["kid"] == "en"


def test_other_tenant_issuer_not_selected():
    tok = token(key=ENTRA_KEY, kid="en", iss=f"https://sts.windows.net/{OTHER_TENANT}/", tid=OTHER_TENANT)
    assert select_issuer(peek_token(f"Bearer {tok}").iss, settings()) is None


@pytest.mark.parametrize("kind", [IssuerKind.ENTRA_V1, IssuerKind.ENTRA_V2])
def test_entra_multi_tenant_rejected(kind):
    tok = token(key=ENTRA_KEY, kid="en", iss=V2, tid=TENANT)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=kind, st=settings("multi_tenant"))


def test_bf_issuer_signed_with_entra_key():
    rejected(tok=token(key=ENTRA_KEY, kid="en", iss=BF_ISS), snap=BF_SNAP)


def test_entra_issuer_signed_with_bf_key():
    tok = token(key=BF_KEY, kid="bf", iss=V2, tid=TENANT)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2)


def test_entra_audience_mismatch():
    tok = token(key=ENTRA_KEY, kid="en", iss=V2, tid=TENANT, aud=OTHER_TENANT)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2)


def test_entra_issuer_mismatch_with_selected_kind():
    tok = token(key=ENTRA_KEY, kid="en", iss=V1, tid=TENANT)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2)


@pytest.mark.parametrize("extra", [{}, {"tid": OTHER_TENANT}, {"tid": 5}])
def test_entra_tid_missing_or_different(extra):
    tok = token(key=ENTRA_KEY, kid="en", iss=V2, **extra)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2)


def test_bf_requires_endorsement_entra_does_not():
    rejected(tok=token(), snap=BF_NOENDORSE)
    run(token(key=ENTRA_KEY, kid="en", iss=V2, tid=TENANT), snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2)


def test_entra_service_url_still_bound():
    tok = token(key=ENTRA_KEY, kid="en", iss=V2, tid=TENANT)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2, data=body(serviceUrl="https://x.example/"))


# ---- review round 1 -------------------------------------------------------------------------------------------

def test_service_url_camel_case_only_accepted():
    claims, _ = run(token(drop=("serviceurl",), serviceUrl=SVC))
    assert claims["serviceUrl"] == SVC


def test_service_url_both_equal_accepted():
    run(token(serviceUrl=SVC))


def test_service_url_both_different_rejected():
    rejected(tok=token(serviceUrl="https://smba.trafficmanager.net/other/"))


def test_service_url_missing_rejected_for_entra_too():
    tok = token(key=ENTRA_KEY, kid="en", iss=V2, tid=TENANT, drop=("serviceurl",))
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V2)


def test_only_other_sources_snapshot_rejected():
    rejected(tok=token(), keys={KeySource.ENTRA: BF_SNAP})
    rejected(tok=token(), keys={})
    tok = token(key=ENTRA_KEY, kid="en", iss=V2, tid=TENANT)
    rejected(tok=tok, issuer=IssuerKind.ENTRA_V2, keys={KeySource.BOT_FRAMEWORK: ENTRA_SNAP})


def test_audience_list_rejected_strict_aud():
    rejected(tok=token(aud=[APP]))
    rejected(tok=token(aud=[APP, "other"]))


@pytest.mark.parametrize(
    "template",
    [
        # The valid value comes last: only the duplicate-key check can reject these bodies.
        b'{"channelId":"webchat","channelId":"msteams","serviceUrl":"%s"}',
        b'{"channelId":"msteams","serviceUrl":"https://evil.example.net/","serviceUrl":"%s"}',
    ],
)
def test_duplicate_json_keys_rejected(template):
    rejected(tok=token(), data=template % SVC.encode())


@pytest.mark.parametrize("extra", [{"use": "enc"}, {"alg": "RS384"}, {"kty": "EC"}])
def test_jwk_use_alg_kty_checked(extra):
    snap = _snap({**_jwk(BF_KEY, "bf", endorsements=["msteams"]), **extra})
    rejected(tok=token(), snap=snap)


def test_jwk_use_alg_explicit_valid_accepted():
    run(token(), snap=_snap(_jwk(BF_KEY, "bf", endorsements=["msteams"], alg="RS256")))


@pytest.mark.parametrize("kwargs", [{"exp": -400}, {"nbf": 400}])
def test_no_clock_oracle_with_invalid_signature(kwargs):
    tok = token(key=ENTRA_KEY, kid="bf", **kwargs)
    rejected(tok=tok)


@pytest.mark.parametrize("alg", ["RS384", "PS256"])
def test_other_algorithms_rejected(alg):
    rejected(tok=token(alg=alg))


def test_multibyte_token_over_limit_in_bytes():
    tok = token() + "\u00e9" * 9000  # valid JWTs are ASCII; the raw header can still carry multibyte text
    assert len(tok) < 16384 < len(tok.encode())
    assert peek_token(f"Bearer {tok}") is None
    rejected(tok=tok)


def test_other_tenant_token_rejected_through_validate():
    tok = token(key=ENTRA_KEY, kid="en", iss=f"https://sts.windows.net/{OTHER_TENANT}/", tid=OTHER_TENANT)
    rejected(tok=tok, snap=ENTRA_SNAP, issuer=IssuerKind.ENTRA_V1)
