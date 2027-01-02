"""Rules for the claims of a verified token, and their mapping to the AuthContext the routers already use.

Covers FR-1, FR-4, FR-5 and FR-6. Nothing here checks signatures: pass claims of a verified token only.
"""

from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any

from authlib.oauth2.claims import JWTClaims
from authlib.oidc.core import CodeIDToken
from joserfc.errors import ExpiredTokenError, InvalidClaimError
from lks_idprovider.models.auth import AuthContext
from lks_idprovider.models.identity import User
from lks_idprovider.models.role import Role
from lks_idprovider.models.token import TokenInfo
from lks_idprovider.types.enums import TokenType

from utils.oidc.errors import EmailNotVerifiedError, RejectionReason, TokenRejectedError
from utils.oidc.settings import OIDCSettings, ProviderKind

# 9999-12-31T23:59:59Z, the last second that datetime can hold.
_MAX_TIMESTAMP = 253402300799

# Markers of an access token (AD-9). ID tokens do not carry them.
_ACCESS_TOKEN_CLAIMS = ("scp", "scope", "appid", "appidacr", "azpacr")

# Claims that Authlib refuses, after our own checks, only when they are in the future.
_FUTURE_CLAIMS = ("iat", "nbf")


def validate_claims(
    claims: Mapping[str, Any],
    header: Mapping[str, Any],
    *,
    issuers: Collection[str],
    audience: str,
    leeway: int,
    client_id: str | None = None,
) -> None:
    """Check issuer, audience, subject and times.

    Args:
        claims: Payload of the token.
        header: Protected header of the token.
        issuers: Values allowed in ``iss``.
        audience: Value that ``aud`` must contain.
        leeway: Clock tolerance in seconds.
        client_id: Set it for ID tokens, to apply the ``azp`` rules as well.

    Raises:
        TokenRejectedError: A claim is missing, of the wrong type or has a refused value.
    """
    _check_issuer_and_audience(claims, issuers, audience, client_id)
    _check_claim_types(claims)

    # Presence, types, issuer, audience and azp are decided above, more strictly than Authlib does.
    # Authlib decides the times, and the types of the other claims of an ID token.
    if client_id is None:
        rules = JWTClaims(claims, header)
    else:
        rules = CodeIDToken(claims, header, params={"client_id": client_id})

    reason = None
    try:
        rules.validate(leeway=leeway)
    except ExpiredTokenError:
        reason = RejectionReason.EXPIRED
    except InvalidClaimError as error:
        reason = RejectionReason.NOT_YET_VALID if error.claim in _FUTURE_CLAIMS else RejectionReason.MALFORMED
    except Exception:  # the library's message may repeat claims
        reason = RejectionReason.MALFORMED
    # Raised outside the except block, so the library's error is not attached to ours.
    if reason:
        raise TokenRejectedError(reason)


def check_not_access_token(header: Mapping[str, Any], claims: Mapping[str, Any]) -> None:
    """Refuse a token that looks like an access token or a logout token, even if its audience is the client ID.

    Raises:
        TokenRejectedError: TOKEN_TYPE.
    """
    payload_type = claims.get("typ", "ID")
    if (
        # at+jwt, logout+jwt and others: every explicitly typed JWT that is not a plain one.
        str(header.get("typ", "")).strip().lower().endswith("+jwt")
        or not (isinstance(payload_type, str) and payload_type.lower() == "id")
        or any(name in claims for name in _ACCESS_TOKEN_CLAIMS)
        or claims.get("token_use", "id") != "id"
        or "events" in claims
    ):
        raise TokenRejectedError(RejectionReason.TOKEN_TYPE)


def resolve_email(claims: Mapping[str, Any], settings: OIDCSettings) -> str:
    """Return the email that identifies the user.

    Entra: ``email``, ``upn``, ``unique_name``, without requiring ``email_verified``.
    Generic: ``email``, and ``email_verified`` must be the boolean ``True`` unless disabled. An email with
    spaces around it or control characters is refused, because it could look like another user's. With Entra
    it is used as it is, like before.

    Raises:
        TokenRejectedError: EMAIL_MISSING, EMAIL_NOT_VERIFIED or MALFORMED.
    """
    names = ("email", "upn", "unique_name") if settings.kind is ProviderKind.ENTRA else ("email",)
    values = (claims.get(name) for name in names)
    email = next((value for value in values if isinstance(value, str) and value.strip()), None)
    if email is None:
        raise TokenRejectedError(RejectionReason.EMAIL_MISSING)
    if settings.require_verified_email and claims.get("email_verified") is not True:
        raise EmailNotVerifiedError()
    if settings.kind is ProviderKind.GENERIC and not (email.isprintable() and email == email.strip() and "@" in email):
        raise TokenRejectedError(RejectionReason.MALFORMED)
    return email


def build_auth_context(claims: Mapping[str, Any], token: str, settings: OIDCSettings) -> AuthContext:
    """Build the AuthContext. For Entra it must equal what the previous provider library built (AC-29).

    Args:
        claims: Claims that already passed ``validate_claims``.
        token: The token they come from.
        settings: Settings of the provider that verified it.

    Raises:
        TokenRejectedError: No usable email, or a claim of the wrong type.
    """
    email = resolve_email(claims, settings)
    if settings.kind is ProviderKind.ENTRA:
        provider = "entra_id"
        user_id = _first_text(claims, "oid", "sub")
        username = _first_text(claims, "preferred_username", "upn", "unique_name")
        role_names = _role_names(claims)
    else:
        provider = "oidc"
        user_id = claims["sub"]
        username = _first_text(claims, "preferred_username") or email
        role_names = []

    user = User(
        id=user_id,
        username=username,
        email=email,
        name=_first_text(claims, "name"),  # User falls back to the username
        first_name=_optional_text(claims, "given_name"),
        last_name=_optional_text(claims, "family_name"),
    )
    expires_at = datetime.fromtimestamp(claims["exp"], tz=UTC)
    audience = claims["aud"]
    token_info = TokenInfo(
        token=token,
        token_type=TokenType.ID_TOKEN,
        expires_at=expires_at,
        issued_at=datetime.fromtimestamp(claims["iat"], tz=UTC),
        issuer=claims["iss"],
        # TokenInfo holds one string only.
        audience=audience if isinstance(audience, str) else settings.client_id,
        subject=claims["sub"],
        scopes=role_names,
    )
    return AuthContext(
        identity=user,
        roles=[Role(name=name, description=f"Azure AD application role: {name}") for name in role_names],
        token_expires_at=expires_at,
        refresh_expires_at=None,
        provider=provider,
        scopes=role_names,
        token_info=token_info,
    )


def _check_issuer_and_audience(
    claims: Mapping[str, Any], issuers: Collection[str], audience: str, client_id: str | None
) -> None:
    issuer = claims.get("iss")
    token_audience = claims.get("aud")
    if issuer is None or token_audience is None:
        raise TokenRejectedError(RejectionReason.MISSING_CLAIM)
    audiences = [token_audience] if isinstance(token_audience, str) else token_audience
    if not (isinstance(issuer, str) and isinstance(audiences, list) and all(isinstance(a, str) for a in audiences)):
        raise TokenRejectedError(RejectionReason.MALFORMED)
    if issuer not in issuers:
        raise TokenRejectedError(RejectionReason.ISSUER)
    if audience not in audiences:
        raise TokenRejectedError(RejectionReason.AUDIENCE)
    if client_id is None:
        return
    # Stricter than Authlib, which treats an empty azp as absent.
    if (len(audiences) > 1 and "azp" not in claims) or claims.get("azp", client_id) != client_id:
        raise TokenRejectedError(RejectionReason.AUTHORIZED_PARTY)


def _check_claim_types(claims: Mapping[str, Any]) -> None:
    subject = claims.get("sub")
    if subject in (None, "") or claims.get("exp") is None or claims.get("iat") is None:
        raise TokenRejectedError(RejectionReason.MISSING_CLAIM)
    times = (claims[name] for name in ("exp", "iat", "nbf") if name in claims)
    if not (isinstance(subject, str) and all(is_timestamp(value) for value in times)):
        raise TokenRejectedError(RejectionReason.MALFORMED)


def is_timestamp(value: Any) -> bool:
    """Whether a claim is a number that can be a date."""
    # type() leaves booleans out. The range leaves out NaN, infinity and huge numbers.
    return type(value) in (int, float) and 0 <= value <= _MAX_TIMESTAMP


def _optional_text(claims: Mapping[str, Any], name: str) -> str | None:
    value = claims.get(name)
    if value is not None and not isinstance(value, str):
        raise TokenRejectedError(RejectionReason.MALFORMED)
    return value


def _first_text(claims: Mapping[str, Any], *names: str) -> str:
    """Value of the first claim that is present and not empty, or an empty string."""
    for name in names:
        value = _optional_text(claims, name)
        if value:
            return value
    return ""


def _role_names(claims: Mapping[str, Any]) -> list[str]:
    roles = claims.get("roles")
    if roles is None:
        return []
    names = [roles] if isinstance(roles, str) else roles
    if not (isinstance(names, list) and all(isinstance(name, str) for name in names)):
        raise TokenRejectedError(RejectionReason.MALFORMED)
    return names
