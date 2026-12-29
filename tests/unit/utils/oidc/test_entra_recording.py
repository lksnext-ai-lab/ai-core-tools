"""What the current Entra provider returns for a given token (AC-29).

The cases in fixtures/entra_auth_context.json were recorded from the real output of
``EntraIDProvider``. The provider that replaces it must return the same values.
"""

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from lks_idprovider_entraid import EntraIDProvider
from utils.provider import get_entra_config

TENANT_ID = "11111111-1111-1111-1111-111111111111"
CLIENT_ID = "22222222-2222-2222-2222-222222222222"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "entra_auth_context.json"
CASES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def entra_env(monkeypatch):
    monkeypatch.setenv("AICT_LOGIN", "OIDC")
    monkeypatch.setenv("ENTRA_TENANT_ID", TENANT_ID)
    monkeypatch.setenv("ENTRA_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("ENTRA_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("ENTRA_TOKEN_TYPE", "ID_TOKEN")
    for name in (
        "ENTRA_LEEWAY",
        "ENTRA_VALIDATE_AUDIENCE",
        "ENTRA_VALIDATE_ISSUER",
        "ENTRA_API_VERSION",
    ):
        monkeypatch.delenv(name, raising=False)


def _sign(claims: dict) -> str:
    now = int(time.time())
    timed_claims = {**claims, "iat": now, "nbf": now, "exp": now + 3600}
    return jwt.encode(timed_claims, SIGNING_KEY, algorithm="RS256", headers={"kid": "test-key"})


def _provider() -> EntraIDProvider:
    provider = EntraIDProvider(get_entra_config())
    signing_key = MagicMock()
    signing_key.key = SIGNING_KEY.public_key()
    provider._jwks_client = MagicMock()
    provider._jwks_client.get_signing_key_from_jwt.return_value = signing_key
    return provider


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


class TestEntraAuthContextRecording:
    @pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
    async def test_current_provider_returns_recorded_user_data(self, case):
        context = await _provider().get_auth_context(_sign(case["claims"]))

        assert _user_data(context) == case["expected"]

    @pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
    def test_case_has_a_shape_the_new_provider_accepts(self, case):
        claims = case["claims"]

        assert isinstance(claims["sub"], str) and claims["sub"]
        assert claims["aud"] == CLIENT_ID
        assert claims["iss"] in (
            f"https://login.microsoftonline.com/{TENANT_ID}/v2.0",
            f"https://sts.windows.net/{TENANT_ID}/",
        )
        assert not {"iat", "nbf", "exp", "scp"} & claims.keys()
