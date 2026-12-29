"""Errors raised while validating OIDC tokens.

``reason`` is the only detail that may be logged: library messages can contain claims (NFR-1).
"""

from enum import Enum


class OIDCConfigurationError(ValueError):
    """Invalid settings. Stops startup and names the variables involved (FR-3)."""


class RejectionReason(str, Enum):
    MALFORMED = "malformed"
    ALGORITHM = "algorithm"
    SIGNATURE = "signature"
    ISSUER = "issuer"
    AUDIENCE = "audience"
    AUTHORIZED_PARTY = "authorized_party"
    EXPIRED = "expired"
    NOT_YET_VALID = "not_yet_valid"
    MISSING_CLAIM = "missing_claim"
    EMAIL_MISSING = "email_missing"
    EMAIL_NOT_VERIFIED = "email_not_verified"
    UNKNOWN_KEY = "unknown_key"
    TOKEN_TYPE = "token_type"


class TokenRejectedError(Exception):
    """The token is not acceptable. Answered with 401."""

    def __init__(self, reason: RejectionReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


class EmailNotVerifiedError(TokenRejectedError):
    """The token is authentic but its email is not verified. Answered with 403."""

    status_code = 403
    error_code = "EMAIL_NOT_VERIFIED"
    message = "Your email address is not verified in the identity provider."

    def __init__(self) -> None:
        super().__init__(RejectionReason.EMAIL_NOT_VERIFIED)


class ProviderUnavailableError(Exception):
    """The token cannot be checked because the IdP is unreachable. Answered with 503 (FR-7)."""
