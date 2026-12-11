"""Pure verification of Bot Connector / Entra bearer tokens for Teams activities (no network, no global state).

The caller peeks at the unverified token to choose the key source, obtains the matching ``KeySnapshot`` and calls
``validate_activity_request``. Nothing here logs or raises token, claim or key content.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

import jwt

from connectors.core.inbound_types import InboundAuthError, InboundErrorCode
from connectors.core.jwks import KeySnapshot
from connectors.core.messages import JsonValue
from connectors.providers.teams_bot.config import TeamsBotChannelSettings
from connectors.providers.teams_bot.constants import (
    BOT_FRAMEWORK_ISSUER,
    CHANNEL_ID,
    CLOCK_SKEW_SECONDS,
    ENTRA_ISSUER_TEMPLATES,
    MAX_TOKEN_BYTES,
    REQUIRED_ENDORSEMENT,
    SERVICE_URL_CLAIM,
)

_ALG = "RS256"


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def load_activity_body(body: bytes) -> dict[str, JsonValue]:
    """Decode an activity body: duplicate keys, deep nesting, bad JSON and non-objects are refused.

    Raises:
        ValueError: with a fixed message (never the body).
    """
    try:
        activity = json.loads(body, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid activity body") from None
    if not isinstance(activity, dict):
        raise ValueError("invalid activity body")  # noqa: TRY004 - same error class as bad JSON
    return activity  # type: ignore[return-value]


class IssuerKind(StrEnum):
    BOT_FRAMEWORK = "bot_framework"
    ENTRA_V1 = "entra_v1"
    ENTRA_V2 = "entra_v2"


class KeySource(StrEnum):
    """Where signing keys come from; both Entra issuers share one source."""

    BOT_FRAMEWORK = "bot_framework"
    ENTRA = "entra"


def key_source(kind: IssuerKind) -> KeySource:
    """Key source (and therefore JWKS cache) that verifies tokens of ``kind``."""
    return KeySource.BOT_FRAMEWORK if kind is IssuerKind.BOT_FRAMEWORK else KeySource.ENTRA


@dataclass(frozen=True)
class TokenPeek:
    """Unverified header/payload fields, only good for choosing a key source. Never trust them."""

    kid: str
    iss: str
    alg: str

    def __repr__(self) -> str:
        return "TokenPeek(<unverified>)"


def _reject(code: InboundErrorCode = InboundErrorCode.AUTH_REJECTED) -> InboundAuthError:
    return InboundAuthError(code)


def _extract_token(authorization: str | None) -> str | None:
    if not isinstance(authorization, str):
        return None
    scheme, sep, token = authorization.partition(" ")
    token = token.strip()
    if not sep or scheme.lower() != "bearer" or not token:
        return None
    # Cheap character-length check first (avoids encoding a huge string); bytes are what the cap is about.
    if len(token) > MAX_TOKEN_BYTES or len(token.encode("utf-8", "ignore")) > MAX_TOKEN_BYTES:
        return None
    return token


def peek_token(authorization: str | None) -> TokenPeek | None:
    """Read ``kid``/``iss``/``alg`` without verifying anything; ``None`` when the header or token is unusable."""
    token = _extract_token(authorization)
    if token is None:
        return None
    try:
        header = jwt.get_unverified_header(token)
        payload = jwt.decode(token, options={"verify_signature": False})
    except (jwt.PyJWTError, ValueError, TypeError):
        return None
    kid, alg, iss = header.get("kid"), header.get("alg"), payload.get("iss")
    if not (isinstance(kid, str) and kid and isinstance(alg, str) and isinstance(iss, str) and iss):
        return None
    return TokenPeek(kid=kid, iss=iss, alg=alg)


def issuer_string(kind: IssuerKind, settings: TeamsBotChannelSettings) -> str | None:
    """Exact ``iss`` expected for ``kind`` on this channel, or ``None`` when the channel does not accept it."""
    if kind is IssuerKind.BOT_FRAMEWORK:
        return BOT_FRAMEWORK_ISSUER
    cfg = settings.public_config
    if cfg.app_type != "single_tenant" or cfg.bot_tenant_id is None:
        return None
    template = ENTRA_ISSUER_TEMPLATES[0 if kind is IssuerKind.ENTRA_V1 else 1]
    return template.format(tenant=cfg.bot_tenant_id)


def select_issuer(unverified_iss: str, settings: TeamsBotChannelSettings) -> IssuerKind | None:
    """Map an unverified ``iss`` to an issuer this channel accepts (exact match), else ``None``."""
    if not isinstance(unverified_iss, str):
        return None
    for kind in IssuerKind:
        if unverified_iss == issuer_string(kind, settings):
            return kind
    return None


def _service_url_claim(claims: Mapping[str, JsonValue]) -> str:
    lower, camel = claims.get(SERVICE_URL_CLAIM), claims.get("serviceUrl")
    if lower is not None and camel is not None and lower != camel:
        raise _reject()
    value = lower if lower is not None else camel
    if not isinstance(value, str) or not value:
        raise _reject()
    return value


def _decode(token: str, key: object, audience: str) -> dict[str, JsonValue]:
    try:
        return jwt.decode(
            token, key, algorithms=[_ALG], audience=audience, leeway=CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "iss", "aud"], "strict_aud": True},
        )
    except jwt.ExpiredSignatureError:
        raise _reject(InboundErrorCode.TOKEN_EXPIRED) from None
    except jwt.ImmatureSignatureError:
        raise _reject(InboundErrorCode.TOKEN_NOT_YET_VALID) from None
    except (jwt.PyJWTError, ValueError, TypeError):
        raise _reject() from None


def _signing_key(token: str, issuer: IssuerKind, keys: KeySnapshot) -> tuple[str, object]:
    try:
        header = jwt.get_unverified_header(token)
    except (jwt.PyJWTError, ValueError, TypeError):
        raise _reject() from None
    kid = header.get("kid")
    if header.get("alg") != _ALG or not isinstance(kid, str):
        raise _reject()
    jwk = keys.jwk(kid)
    if jwk is None or jwk.get("kty") != "RSA":
        raise _reject()
    if jwk.get("use", "sig") != "sig" or jwk.get("alg", _ALG) != _ALG:
        raise _reject()
    if issuer is IssuerKind.BOT_FRAMEWORK:
        endorsements = jwk.get("endorsements")
        if not isinstance(endorsements, list) or REQUIRED_ENDORSEMENT not in endorsements:
            raise _reject()
    try:
        return kid, jwt.PyJWK(jwk, algorithm=_ALG).key
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise _reject() from None


def validate_activity_request(
    *,
    authorization: str | None,
    body: bytes,
    settings: TeamsBotChannelSettings,
    issuer: IssuerKind,
    keys: Mapping[KeySource, KeySnapshot],
) -> tuple[dict[str, JsonValue], Mapping[str, JsonValue]]:
    """Verify the bearer token against ``keys`` (snapshots by key source; the one of ``issuer`` is used) and bind it to the body.

    Returns:
        ``(claims, activity)`` where claims are ``iss``, ``aud``, ``kid`` and ``serviceUrl``.

    Raises:
        InboundAuthError: ``TOKEN_EXPIRED``, ``TOKEN_NOT_YET_VALID`` or ``AUTH_REJECTED`` (fixed message).
    """
    token = _extract_token(authorization)
    expected_iss = issuer_string(issuer, settings)
    if token is None or expected_iss is None:
        raise _reject()
    snapshot = keys.get(key_source(issuer))
    if snapshot is None:
        raise _reject()
    kid, key = _signing_key(token, issuer, snapshot)
    cfg = settings.public_config
    claims = _decode(token, key, cfg.bot_app_id)
    if claims.get("iss") != expected_iss:
        raise _reject()
    if issuer is not IssuerKind.BOT_FRAMEWORK:
        tid = claims.get("tid")
        if not isinstance(tid, str) or tid.lower() != cfg.bot_tenant_id:
            raise _reject()
    # Mandatory for BOTH issuer families. For Entra issuers it is the only binding to the Bot Connector (any app
    # in the bot tenant can mint a token with aud == bot_app_id), so it must never become optional.
    claim_service_url = _service_url_claim(claims)
    try:
        activity = load_activity_body(body)
    except ValueError:
        raise _reject() from None
    if activity.get("serviceUrl") != claim_service_url or activity.get("channelId") != CHANNEL_ID:
        raise _reject()
    return {"iss": expected_iss, "aud": cfg.bot_app_id, "kid": kid, "serviceUrl": claim_service_url}, activity
