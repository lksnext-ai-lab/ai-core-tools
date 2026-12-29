"""Fakes of the Microsoft side of a Teams bot: signing keys, Bot Framework / Entra tokens, key endpoints, activities.

Pure test helpers (no pytest): used by the conformance kit and by the Teams provider tests (unit and integration).
Keys are generated once per process; the generic checks never see any of this.
"""

import base64
import time
from collections.abc import Callable
from functools import cache
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

APP_ID = "11111111-2222-4333-8444-555555555555"
TENANT_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER_APP_ID = "66666666-7777-4888-8999-000000000000"
OTHER_TENANT_ID = "99999999-8888-4777-8666-555555555555"
SECRET = "example-client-secret-not-real-0123"
OTHER_SECRET = "other-channel-client-secret-9876"
SERVICE_URL = "https://smba.trafficmanager.net/emea/"
ACCESS_TOKEN = "issued-teams-access-token-0123456789"
BF_ISSUER = "https://api.botframework.com"
BF_HOST = "login.botframework.com"
ENTRA_HOST = "login.microsoftonline.com"
BF_KID, ENTRA_KID = "bf-kid-1", "entra-kid-1"
BF_JWKS_PATH = "/v1/.well-known/keys"
PUBLIC_IP = "20.1.2.3"


def entra_issuer(tenant: str = TENANT_ID, *, v2: bool = False) -> str:
    return (
        f"https://login.microsoftonline.com/{tenant}/v2.0"
        if v2
        else f"https://sts.windows.net/{tenant}/"
    )


@cache
def private_key(name: str) -> rsa.RSAPrivateKey:
    """One RSA key per name for the whole session (``bf``, ``entra``, ``wrong``, ...)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(number: int) -> str:
    return (
        base64.urlsafe_b64encode(number.to_bytes((number.bit_length() + 7) // 8, "big"))
        .rstrip(b"=")
        .decode()
    )


def jwk(key_name: str, kid: str, **extra: Any) -> dict[str, Any]:
    numbers = private_key(key_name).public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "n": _b64(numbers.n),
        "e": _b64(numbers.e),
        "use": "sig",
        **extra,
    }


def bot_framework_jwks() -> dict[str, Any]:
    return {"keys": [jwk("bf", BF_KID, endorsements=["msteams"])]}


def entra_jwks() -> dict[str, Any]:
    return {"keys": [jwk("entra", ENTRA_KID)]}


def make_token(
    *,
    issuer: str = BF_ISSUER,
    audience: str = APP_ID,
    service_url: str | None = SERVICE_URL,
    key_name: str | None = None,
    kid: str | None = None,
    expires_in: int = 300,
    extra: dict[str, Any] | None = None,
    tid: str | None = None,
) -> str:
    """Sign a bearer token the way Bot Framework (default) or Entra (``issuer`` of Entra, ``tid`` set) would."""
    is_bf = issuer == BF_ISSUER
    claims: dict[str, Any] = {
        "iss": issuer,
        "aud": audience,
        "exp": int(time.time()) + expires_in,
    }
    if service_url is not None:
        claims["serviceurl"] = service_url
    if tid is not None:
        claims["tid"] = tid
    claims.update(extra or {})
    key = private_key(key_name or ("bf" if is_bf else "entra"))
    return jwt.encode(
        claims,
        key,
        algorithm="RS256",
        headers={"kid": kid or (BF_KID if is_bf else ENTRA_KID)},
    )


def activity(
    *,
    text: str = "hello from the conformance kit",
    service_url: str = SERVICE_URL,
    tenant: str = TENANT_ID,
    activity_id: str = "activity-0123456789",
    conversation: str = "a:conversation-0123456789",
    **extra: Any,
) -> dict[str, Any]:
    """A personal message addressed to the bot."""
    base = {
        "type": "message",
        "id": activity_id,
        "channelId": "msteams",
        "serviceUrl": service_url,
        "text": text,
        "from": {
            "id": "29:sender-0123456789",
            "aadObjectId": "aad-object-0123456789",
            "name": "Ann",
        },
        "recipient": {"id": "28:bot-0123456789", "name": "Bot"},
        "conversation": {
            "id": conversation,
            "conversationType": "personal",
            "tenantId": tenant,
        },
        "channelData": {"tenant": {"id": tenant}},
    }
    return {**base, **extra}


class MicrosoftFake:
    """Answers the traffic towards Microsoft hosts: key endpoints and the client-credentials token endpoint.

    ``requests`` records every request it served (host, method, path) so tests can assert on network usage.
    """

    def __init__(self, *, error_marker: str = "error-body-marker") -> None:
        self.requests: list[tuple[str, str, str]] = []
        self.reject_credentials = False
        self.error_marker = error_marker
        self.tenants = {TENANT_ID, OTHER_TENANT_ID}
        self.any_tenant = False  # serve Entra keys for any tenant id
        self.fail_keys = False  # key endpoints answer 503

    def hosts(self, host: str) -> list[tuple[str, str, str]]:
        return [r for r in self.requests if r[0] == host]

    def handle(self, request: httpx.Request) -> httpx.Response | None:
        host, path = request.url.host, request.url.path
        if host not in {BF_HOST, ENTRA_HOST}:
            return None
        self.requests.append((host, request.method, path))
        if (
            request.method == "POST"
            and host == ENTRA_HOST
            and path.endswith("/oauth2/v2.0/token")
        ):
            if self.reject_credentials:
                return httpx.Response(
                    401,
                    json={
                        "error": "invalid_client",
                        "error_description": self.error_marker,
                    },
                )
            return httpx.Response(
                200, json={"access_token": ACCESS_TOKEN, "expires_in": 3600}
            )
        if request.method != "GET":
            return httpx.Response(405, json={"error": self.error_marker})
        if self.fail_keys:
            return httpx.Response(503, json={"error": self.error_marker})
        if host == BF_HOST and path == "/v1/.well-known/openidconfiguration":
            return httpx.Response(
                200, json={"jwks_uri": f"https://{BF_HOST}{BF_JWKS_PATH}"}
            )
        if host == BF_HOST and path == BF_JWKS_PATH:
            return httpx.Response(200, json=bot_framework_jwks())
        parts = path.strip("/").split("/")
        if (
            host == ENTRA_HOST
            and len(parts) == 4
            and parts[1:] == ["discovery", "v2.0", "keys"]
            and (self.any_tenant or parts[0] in self.tenants)
        ):
            return httpx.Response(200, json=entra_jwks())
        return httpx.Response(404, json={"error": self.error_marker})


def mock_transport_handler(
    fake: MicrosoftFake, rest: Callable[[httpx.Request], httpx.Response]
) -> Callable[[httpx.Request], httpx.Response]:
    """Handler that serves Microsoft hosts from ``fake`` and everything else from ``rest``."""
    return lambda request: fake.handle(request) or rest(request)
