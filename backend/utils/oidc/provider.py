"""OIDC provider for any IdP, built on Authlib and joserfc (FR-1, FR-5)."""

import json
from collections.abc import Mapping
from typing import Any

from joserfc import jwt
from joserfc.errors import BadSignatureError, InvalidKeyCurveError, KeyParameterError, UnsupportedAlgorithmError
from joserfc.jws import JWSRegistry, extract_compact
from lks_idprovider.models.auth import AuthContext

from utils.oidc.claims import build_auth_context, check_not_access_token, is_timestamp, validate_claims
from utils.oidc.errors import RejectionReason, TokenRejectedError
from utils.oidc.keys import SigningKey, SigningKeyStore
from utils.oidc.settings import OIDCSettings

# Fixed list: the discovery document is never trusted for this (AC-8).
ALLOWED_ALGORITHMS = (
    "RS256", "RS384", "RS512",
    "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512",
)


class OIDCProvider:
    """Validates the tokens of one IdP."""

    def __init__(self, settings: OIDCSettings, keys: SigningKeyStore | None = None) -> None:
        self.settings = settings
        self._keys = keys or SigningKeyStore(settings)
        self._registry = JWSRegistry(algorithms=list(ALLOWED_ALGORITHMS), strict_check_header=False)
        # The defaults refuse headers with a certificate (x5c) and signatures of RSA keys over 6144 bits.
        self._registry.max_header_length = 8192
        self._registry.max_signature_length = 2048

    async def start(self) -> None:
        """Try to load the keys. An unreachable IdP is logged and does not stop startup (FR-7)."""
        await self._keys.start()

    async def aclose(self) -> None:
        """Stop the background key refresh and close the HTTP client. Safe to call more than once."""
        await self._keys.aclose()

    async def get_auth_context(self, token: str) -> AuthContext:
        """Validate an ID token and return its user.

        Raises:
            TokenRejectedError: Answered with 401, or 403 for EmailNotVerifiedError.
            ProviderUnavailableError: Answered with 503.
        """
        header, claims = await self._verify_signature(token)
        validate_claims(
            claims,
            header,
            issuers=self.settings.accepted_issuers,
            audience=self.settings.client_id,
            leeway=self.settings.leeway_seconds,
            client_id=self.settings.client_id,
        )
        check_not_access_token(header, claims)
        return build_auth_context(claims, token, self.settings)

    async def verify_jwt(self, token: str, *, audience: str) -> Mapping[str, Any]:
        """Verify a JWT issued for ``audience`` and return its claims.

        For access tokens in mcp-obo-delegation and mcp-server-auth. It has no ``azp``, token type or
        email rule, so the result alone does not identify a user.

        Raises:
            TokenRejectedError: Answered with 401.
            ProviderUnavailableError: Answered with 503.
        """
        header, claims = await self._verify_signature(token)
        validate_claims(
            claims,
            header,
            issuers=self.settings.accepted_issuers,
            audience=audience,
            leeway=self.settings.leeway_seconds,
        )
        return claims

    async def _verify_signature(self, token: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return header and claims of a token signed with a key of this IdP."""
        key_id, issued_at = self._read_unverified(token)
        key = await self._keys.get_key(key_id, issued_at)
        try:
            return self._decode(token, key)
        except TokenRejectedError as error:
            if error.reason not in (RejectionReason.SIGNATURE, RejectionReason.ALGORITHM):
                raise
            reason = error.reason
        # The IdP may have changed the key, or its type, without changing its ID.
        replacement = await self._keys.get_replacement(key_id, key)
        if replacement is None:
            raise TokenRejectedError(reason)
        return self._decode(token, replacement)

    def _read_unverified(self, token: str) -> tuple[str | None, float | None]:
        """Return ``kid`` and ``iat``, to choose the key.

        Checks the shape and the algorithm of the token, before any key lookup or network request.
        """
        header = payload = None
        try:
            parts = extract_compact(token.encode(), registry=self._registry)
            header = parts.headers()
            self._registry.check_header(header)
            payload = json.loads(parts.payload)
        except Exception:  # includes RecursionError for deeply nested JSON
            header = None
        if not (isinstance(header, dict) and isinstance(payload, dict)):
            raise TokenRejectedError(RejectionReason.MALFORMED)
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise TokenRejectedError(RejectionReason.ALGORITHM)
        # A precaution: "b64": false (RFC 7797) signs the payload in another form than the one read here.
        # joserfc refuses such tokens today. It also checks that kid is a string.
        if header.get("b64", True) is not True:
            raise TokenRejectedError(RejectionReason.MALFORMED)
        issued_at = payload.get("iat")
        return header.get("kid"), issued_at if is_timestamp(issued_at) else None

    def _decode(self, token: str, key: SigningKey) -> tuple[dict[str, Any], dict[str, Any]]:
        reason = None
        try:
            decoded = jwt.decode(token, key, registry=self._registry)
        except BadSignatureError:
            reason = RejectionReason.SIGNATURE
        except (KeyParameterError, InvalidKeyCurveError, UnsupportedAlgorithmError):
            # The key does not fit the algorithm: other key type or curve, or its JWK declares another use.
            reason = RejectionReason.ALGORITHM
        except Exception:
            reason = RejectionReason.MALFORMED
        # Raised outside the except block, so the library's error is not attached to ours.
        if reason:
            raise TokenRejectedError(reason)
        return decoded.header, decoded.claims
