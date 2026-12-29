"""Settings of an OIDC provider, read from the environment (FR-3, FR-4)."""

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from authlib.oidc.discovery import get_well_known_url

from utils.oidc.errors import OIDCConfigurationError

DEFAULT_LEEWAY_SECONDS = 60
# Matches Microsoft.IdentityModel's default ClockSkew; today's value for Entra.
ENTRA_DEFAULT_LEEWAY_SECONDS = 300
MAX_LEEWAY_SECONDS = 300

# Default of docker-compose.yaml and the example files.
_EXAMPLE_ADMIN = "admin@example.com"

# Any UUID version: emulators use values such as 00000000-0000-0000-0000-000000000002.
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class ProviderKind(str, Enum):
    ENTRA = "entra"
    GENERIC = "generic"


@dataclass(frozen=True)
class OIDCSettings:
    """Everything one provider needs. Holds no global state, so several can coexist (AC-31)."""

    kind: ProviderKind
    issuer: str
    """Issuer the discovery document must report."""
    accepted_issuers: frozenset[str]
    """Values allowed in a token's ``iss``. Entra has two; other IdPs only ``issuer``."""
    client_id: str
    discovery_url: str
    leeway_seconds: int = DEFAULT_LEEWAY_SECONDS
    require_verified_email: bool = True
    allow_insecure_http: bool = False


def load_login_settings(env: Mapping[str, str]) -> OIDCSettings:
    """Choose the generic provider or the Entra preset. Call only when AICT_LOGIN=OIDC.

    Blank values count as not set.

    Raises:
        OIDCConfigurationError: Both providers configured, a setting missing or invalid.
    """
    issuer = _get(env, "OIDC_ISSUER")
    tenant_id = _get(env, "ENTRA_TENANT_ID")
    if issuer and tenant_id:
        raise OIDCConfigurationError(
            "OIDC_ISSUER and ENTRA_TENANT_ID are both set. Keep OIDC_ISSUER for a generic provider "
            "or ENTRA_TENANT_ID for Microsoft Entra ID, and remove the other."
        )
    if issuer:
        return generic_settings(env)
    if tenant_id or _get(env, "ENTRA_CLIENT_ID"):
        return entra_settings(env)
    raise OIDCConfigurationError(
        "AICT_LOGIN=OIDC needs an identity provider. Set OIDC_ISSUER and OIDC_CLIENT_ID, "
        "or ENTRA_TENANT_ID and ENTRA_CLIENT_ID for Microsoft Entra ID."
    )


def generic_settings(env: Mapping[str, str]) -> OIDCSettings:
    """Build the settings from ``OIDC_*``.

    Raises:
        OIDCConfigurationError: A setting is missing or invalid.
    """
    issuer, client_id = _require(env, "OIDC_ISSUER", "OIDC_CLIENT_ID")
    allow_insecure_http = _boolean(env, "OIDC_ALLOW_INSECURE_HTTP", default=False)
    require_secure_url(issuer, "OIDC_ISSUER", allow_insecure_http=allow_insecure_http)
    if "?" in issuer or "#" in issuer or any(char.isspace() for char in issuer):
        raise OIDCConfigurationError("OIDC_ISSUER must not contain a query, a fragment or spaces.")
    if "@" in urlsplit(issuer).netloc:
        # The issuer is public: the client configuration and the browser show it.
        raise OIDCConfigurationError("OIDC_ISSUER must not contain credentials.")
    return OIDCSettings(
        kind=ProviderKind.GENERIC,
        issuer=issuer,
        accepted_issuers=frozenset({issuer}),
        client_id=client_id,
        discovery_url=_discovery_url(env, issuer, allow_insecure_http=allow_insecure_http),
        leeway_seconds=_leeway(env, "OIDC_LEEWAY_SECONDS", default=DEFAULT_LEEWAY_SECONDS),
        require_verified_email=_boolean(env, "OIDC_REQUIRE_VERIFIED_EMAIL", default=True),
        allow_insecure_http=allow_insecure_http,
    )


def entra_settings(env: Mapping[str, str]) -> OIDCSettings:
    """Build the settings from ``ENTRA_*``. The tenant must be a GUID of any UUID version.

    Raises:
        OIDCConfigurationError: A setting is missing or invalid.
    """
    tenant_id, client_id = _require(env, "ENTRA_TENANT_ID", "ENTRA_CLIENT_ID")
    if not _GUID.fullmatch(tenant_id):
        raise OIDCConfigurationError(
            "ENTRA_TENANT_ID must be the tenant's GUID (Directory ID), not a domain name or an alias."
        )
    # Entra writes the GUID in lower case in `iss`, and issuers are compared exactly.
    tenant_id = tenant_id.lower()
    issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
    allow_insecure_http = _boolean(env, "OIDC_ALLOW_INSECURE_HTTP", default=False)
    return OIDCSettings(
        kind=ProviderKind.ENTRA,
        issuer=issuer,
        accepted_issuers=frozenset({issuer, f"https://sts.windows.net/{tenant_id}/"}),
        client_id=client_id,
        discovery_url=_discovery_url(env, issuer, allow_insecure_http=allow_insecure_http),
        leeway_seconds=_leeway(env, "ENTRA_LEEWAY", default=ENTRA_DEFAULT_LEEWAY_SECONDS),
        require_verified_email=False,
        allow_insecure_http=allow_insecure_http,
    )


def require_secure_url(url: str, variable: str, *, allow_insecure_http: bool) -> None:
    """Reject HTTP unless the host is loopback or insecure HTTP is allowed.

    Raises:
        OIDCConfigurationError: Names ``variable``. The URL is not repeated, as it may hold credentials.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # raises ValueError for an invalid port
    except ValueError:
        host = None
    if host and parts.scheme == "https":
        return
    if host and parts.scheme == "http" and (allow_insecure_http or _is_loopback(host)):
        return
    raise OIDCConfigurationError(
        f"{variable} must be an absolute https URL with a host. "
        "http is accepted only for a loopback host, or with OIDC_ALLOW_INSECURE_HTTP=true."
    )


def startup_warnings(env: Mapping[str, str], settings: OIDCSettings) -> list[str]:
    """Messages to log at startup: ignored ENTRA_* settings, insecure HTTP, unverified emails,
    the example administrator, and a discovery override with the Entra preset (FR-3, FR-4, FR-6)."""
    warnings: list[str] = []
    if settings.kind is ProviderKind.ENTRA:
        warnings.extend(_entra_warnings(env))
    elif not settings.require_verified_email:
        warnings.append(
            "OIDC_REQUIRE_VERIFIED_EMAIL=false: unverified emails are accepted. Keep it only if users "
            "cannot change their own email in the identity provider, otherwise remove it."
        )
    admins = (env.get("AICT_OMNIADMINS") or "").lower().split(",")
    if _EXAMPLE_ADMIN in (admin.strip() for admin in admins):
        warnings.append(
            f"AICT_OMNIADMINS contains the example address {_EXAMPLE_ADMIN}: whoever gets it accepted by the "
            "identity provider becomes platform administrator. Replace it."
        )
    if settings.allow_insecure_http:
        warnings.append(
            "OIDC_ALLOW_INSECURE_HTTP=true: identity provider URLs may use plain HTTP, so keys and "
            "metadata can be altered on the network. Use it only for development."
        )
    return warnings


def _entra_warnings(env: Mapping[str, str]) -> list[str]:
    warnings: list[str] = []
    if (_get(env, "ENTRA_VALIDATE_ISSUER") or "true").lower() != "true":
        warnings.append(
            "ENTRA_VALIDATE_ISSUER is ignored: the issuer is always checked, so tokens from other "
            "tenants are refused. Remove the variable."
        )
    if (_get(env, "ENTRA_VALIDATE_AUDIENCE") or "true").lower() != "true":
        warnings.append(
            "ENTRA_VALIDATE_AUDIENCE is ignored: the audience is always checked against "
            "ENTRA_CLIENT_ID. Remove the variable."
        )
    if (_get(env, "ENTRA_TOKEN_TYPE") or "").upper() == "ACCESS_TOKEN":
        warnings.append(
            "ENTRA_TOKEN_TYPE=ACCESS_TOKEN is ignored: only ID tokens authenticate. Remove the variable "
            "and send the ID token."
        )
    if _get(env, "ENTRA_API_VERSION"):
        warnings.append("ENTRA_API_VERSION is ignored and has no effect on login. Remove the variable.")
    if _get(env, "OIDC_DISCOVERY_URL"):
        warnings.append(
            "OIDC_DISCOVERY_URL is set with Microsoft Entra ID: metadata and signing keys are read from "
            "that address. Remove it unless you use an emulator or a proxy that you trust."
        )
    for name in ("OIDC_LEEWAY_SECONDS", "OIDC_REQUIRE_VERIFIED_EMAIL"):
        if _get(env, name):
            hint = "Use ENTRA_LEEWAY instead." if name == "OIDC_LEEWAY_SECONDS" else "Remove the variable."
            warnings.append(f"{name} has no effect with Microsoft Entra ID. {hint}")
    return warnings


def _get(env: Mapping[str, str], name: str) -> str | None:
    """Trimmed value, or None if missing, empty or blank."""
    return (env.get(name) or "").strip() or None


def _require(env: Mapping[str, str], *names: str) -> list[str]:
    values = {name: _get(env, name) for name in names}
    missing = [name for name, value in values.items() if value is None]
    if missing:
        raise OIDCConfigurationError(f"Missing required settings for AICT_LOGIN=OIDC: {', '.join(missing)}.")
    return list(values.values())


def _boolean(env: Mapping[str, str], name: str, *, default: bool) -> bool:
    value = _get(env, name)
    if value is None:
        return default
    if value.lower() not in ("true", "false"):
        raise OIDCConfigurationError(f"{name} must be true or false.")
    return value.lower() == "true"


def _leeway(env: Mapping[str, str], name: str, *, default: int) -> int:
    value = _get(env, name)
    if value is None:
        return default
    if not re.fullmatch(r"[0-9]{1,3}", value) or int(value) > MAX_LEEWAY_SECONDS:
        raise OIDCConfigurationError(f"{name} must be a whole number from 0 to {MAX_LEEWAY_SECONDS}.")
    return int(value)


def _discovery_url(env: Mapping[str, str], issuer: str, *, allow_insecure_http: bool) -> str:
    override = _get(env, "OIDC_DISCOVERY_URL")
    if override is None:
        return get_well_known_url(issuer, external=True)
    require_secure_url(override, "OIDC_DISCOVERY_URL", allow_insecure_http=allow_insecure_http)
    return override


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
