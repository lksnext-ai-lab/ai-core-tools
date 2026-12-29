"""Login with AICT_LOGIN=OIDC through the application (spec: generic-oidc-login).

``pytest.ini`` sets AICT_LOGIN=LOCAL and ``auth_utils.py`` chooses the dependency at import, so the tests of
requests override the dependencies that the router really uses, and the tests of startup change the
environment before the lifespan runs. The identity provider is ``tests/oidc_fake_idp.py``, except in
``TestRealIdentityProviders``, which needs the lab of ``docker/utilities/oidc-lab/`` and ``OIDC_LAB=1``.
"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock

import httpx2
import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from lks_idprovider_fastapi.dependencies import get_default_provider

from models.user import User
from tests.log_capture import capture_all_logs
from tests.oidc_fake_idp import FakeIdP
from utils import provider as provider_module
from utils.oidc import keys as keys_module
from utils.oidc.errors import EmailNotVerifiedError, OIDCConfigurationError
from utils.oidc.keys import SigningKeyStore
from utils.oidc.provider import OIDCProvider
from utils.oidc.settings import load_login_settings

ISSUER = "https://idp.test/realms/mattin"
CLIENT_ID = "mattin-web"
TENANT_ID = "11111111-1111-1111-1111-111111111111"
GENERIC = {"OIDC_ISSUER": ISSUER, "OIDC_CLIENT_ID": CLIENT_ID}
ENTRA = {"ENTRA_TENANT_ID": TENANT_ID, "ENTRA_CLIENT_ID": CLIENT_ID}
ENTRA_V2 = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"
ENTRA_V1 = f"https://sts.windows.net/{TENANT_ID}/"
# Every variable that chooses or configures the identity provider.
PROVIDER_VARIABLES = (
    "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_AUTHORITY", "OIDC_DISCOVERY_URL", "OIDC_LEEWAY_SECONDS",
    "OIDC_REQUIRE_VERIFIED_EMAIL", "OIDC_ALLOW_INSECURE_HTTP",
    "ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET", "ENTRA_LEEWAY", "ENTRA_VALIDATE_ISSUER",
    "ENTRA_VALIDATE_AUDIENCE", "ENTRA_TOKEN_TYPE", "ENTRA_API_VERSION",
)
EMAIL_NOT_VERIFIED_BODY = {"detail": EmailNotVerifiedError.message, "error_code": "EMAIL_NOT_VERIFIED"}
UNAVAILABLE_BODY = {"detail": "Service temporarily unavailable, please retry shortly."}
_MISSING = object()


def _claims(issuer: str = ISSUER, email: str = "ada@oidc.test", **changes) -> dict:
    """Claims of a valid ID token. ``_MISSING`` as a value drops the claim."""
    now = int(time.time())
    claims = {
        "iss": issuer,
        "aud": CLIENT_ID,
        "sub": "subject-1",
        "exp": now + 3600,
        "iat": now,
        "email": email,
        "email_verified": True,
        "name": "Ada Lovelace",
        **changes,
    }
    return {name: value for name, value in claims.items() if value is not _MISSING}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _users(db, email: str) -> list[User]:
    db.expire_all()
    return db.query(User).filter(User.email == email).all()


def _override_current_user() -> None:
    """Serve the internal API with the OIDC dependency. Looked up late: other tests reload these modules."""
    from main import app
    from routers.internal import auth_utils, user

    app.dependency_overrides[user.get_current_user_oauth] = auth_utils.get_current_user_oidc


def _restore_current_user() -> None:
    from main import app
    from routers.internal import user

    app.dependency_overrides.pop(user.get_current_user_oauth, None)


@pytest.fixture
def serve_oidc(client):
    """Make ``/internal`` validate the tokens of a fake IdP, with the settings of ``env``."""
    from main import app

    providers = []

    def serve(idp: FakeIdP, env: dict = GENERIC, **store_options) -> None:
        settings = load_login_settings(env)
        provider = OIDCProvider(settings, SigningKeyStore(settings, transport=idp.transport, **store_options))
        providers.append(provider)
        _override_current_user()
        app.dependency_overrides[get_default_provider] = lambda: provider

    yield serve

    _restore_current_user()
    app.dependency_overrides.pop(get_default_provider, None)
    for provider in providers:
        client.portal.call(provider.aclose)


@pytest.fixture
def oidc_env():
    """AICT_LOGIN=OIDC without any identity provider setting, whatever a developer's ``.env`` holds.

    Request the ``client`` fixture after this one, so that the lifespan starts with this environment.
    """
    import main
    from utils.auth_config import AuthConfig

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("AICT_LOGIN", "OIDC")
        for name in [name for name in os.environ if name.startswith(("OIDC_", "ENTRA_"))]:
            patch.delenv(name)
        # Blank and not deleted: load_dotenv does not replace a variable that exists.
        for name in PROVIDER_VARIABLES:
            patch.setenv(name, "")
        yield patch

    main.AuthConfig.load_config()
    AuthConfig.load_config()
    main.app.dependency_overrides.pop(get_default_provider, None)
    _restore_current_user()


@pytest.fixture
def start_app(request, oidc_env):
    """Run the real lifespan with the settings of ``env``.

    The provider it creates talks to ``idp``, or to the real address of ``env`` without one.
    """

    def start(env: dict, idp: FakeIdP | None = None) -> TestClient:
        for name, value in env.items():
            oidc_env.setenv(name, value)

        def provider_for_the_fake_idp(settings):
            return OIDCProvider(settings, SigningKeyStore(settings, transport=idp.transport))

        if idp is not None:
            oidc_env.setattr(provider_module, "OIDCProvider", provider_for_the_fake_idp)
        client = request.getfixturevalue("client")
        _override_current_user()
        return client

    return start


class TestSignIn:
    @pytest.mark.parametrize(
        ("env", "discovered_issuer", "token_issuer"),
        [
            pytest.param(GENERIC, ISSUER, ISSUER, id="generic"),
            pytest.param(ENTRA, ENTRA_V2, ENTRA_V2, id="entra-v2"),
            pytest.param(ENTRA, ENTRA_V2, ENTRA_V1, id="entra-v1"),
        ],
    )
    def test_valid_token_returns_the_user_created_on_first_login(
        self, client, db, serve_oidc, env, discovered_issuer, token_issuer
    ):
        idp = FakeIdP(discovered_issuer)
        serve_oidc(idp, env)
        headers = _bearer(idp.sign(_claims(token_issuer)))
        assert _users(db, "ada@oidc.test") == []

        first = client.get("/internal/me", headers=headers)
        second = client.get("/internal/me", headers=headers)

        assert first.status_code == 200, first.text
        assert first.json()["email"] == "ada@oidc.test"
        assert first.json()["name"] == "Ada Lovelace"
        assert second.json()["user_id"] == first.json()["user_id"]
        [user] = _users(db, "ada@oidc.test")
        assert user.user_id == first.json()["user_id"]

    @pytest.mark.parametrize(
        ("claims", "header"),
        [
            pytest.param({}, {"typ": "at+jwt"}, id="rfc9068"),
            pytest.param({"typ": "Bearer"}, None, id="keycloak"),
            pytest.param({"scope": "openid profile"}, None, id="scope"),
            pytest.param({"scp": "access_as_user"}, None, id="entra"),
        ],
    )
    def test_access_token_for_the_same_client_is_refused(self, client, db, serve_oidc, claims, header):
        idp = FakeIdP(ISSUER)
        serve_oidc(idp)

        response = client.get("/internal/me", headers=_bearer(idp.sign(_claims(**claims), header=header)))

        assert response.status_code == 401
        assert response.json() == {"detail": "Authentication failed"}
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert _users(db, "ada@oidc.test") == []


class TestUnverifiedEmail:
    @pytest.mark.parametrize("verified", [_MISSING, False, "true"], ids=["missing", "false", "string"])
    def test_refused_without_creating_or_changing_a_user(self, client, db, serve_oidc, monkeypatch, verified):
        monkeypatch.setenv("AICT_OMNIADMINS", "boss@oidc.test,new-boss@oidc.test")
        existing = User(email="boss@oidc.test", name="Before", is_active=True, platform_role="viewer")
        db.add(existing)
        db.flush()
        idp = FakeIdP(ISSUER)
        serve_oidc(idp)

        for email in ("ada@oidc.test", "new-boss@oidc.test", "boss@oidc.test"):
            token = idp.sign(_claims(email=email, name="After", email_verified=verified))
            response = client.get("/internal/me", headers=_bearer(token))

            assert response.status_code == 403
            assert response.json() == EMAIL_NOT_VERIFIED_BODY

        assert _users(db, "ada@oidc.test") == []
        assert _users(db, "new-boss@oidc.test") == []
        [user] = _users(db, "boss@oidc.test")
        assert (user.name, user.platform_role) == ("Before", "viewer")

    @pytest.mark.parametrize("verified", [_MISSING, False, "true"], ids=["missing", "false", "string"])
    def test_accepted_when_the_check_is_disabled(self, client, serve_oidc, verified):
        idp = FakeIdP(ISSUER)
        serve_oidc(idp, {**GENERIC, "OIDC_REQUIRE_VERIFIED_EMAIL": "false"})

        response = client.get("/internal/me", headers=_bearer(idp.sign(_claims(email_verified=verified))))

        assert response.status_code == 200, response.text
        assert response.json()["email"] == "ada@oidc.test"


class TestIdentityProviderFailures:
    def test_unreachable_at_startup_gives_503_until_it_is_back(self, start_app, oidc_env):
        oidc_env.setattr(keys_module, "RETRY_INTERVAL_SECONDS", 0.05)
        idp = FakeIdP(ISSUER)
        idp.unreachable = True
        client = start_app(GENERIC, idp)
        headers = _bearer(idp.sign(_claims()))

        # The second one uses up the refresh that requests may start, so only the background retry is left.
        for _ in range(2):
            response = client.get("/internal/me", headers=headers)
            assert response.status_code == 503
            assert response.json() == UNAVAILABLE_BODY
            assert response.headers["Retry-After"] == "5"

        idp.unreachable = False
        deadline = time.monotonic() + 5
        response = client.get("/internal/me", headers=headers)
        while response.status_code == 503 and time.monotonic() < deadline:
            time.sleep(0.02)
            response = client.get("/internal/me", headers=headers)

        assert response.status_code == 200, response.text
        assert response.json()["email"] == "ada@oidc.test"

    def test_idp_that_never_answers_gives_503_without_blocking_other_requests(self, client, serve_oidc):
        idp = FakeIdP(ISSUER)
        idp.never_answers = True
        serve_oidc(idp, http_timeout_seconds=1.0)
        headers = _bearer(idp.sign(_claims()))
        started = time.monotonic()

        with ThreadPoolExecutor(max_workers=1) as executor:
            waiting = executor.submit(client.get, "/internal/me", headers=headers)
            while not idp.discovery_requests:  # the request is now waiting for the IdP
                assert time.monotonic() - started < 5
                time.sleep(0.005)
            other = client.get("/internal/version/")
            still_waiting = not waiting.done()
            response = waiting.result(timeout=10)

        assert other.status_code == 200
        assert still_waiting
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert time.monotonic() - started < 5


class TestStartup:
    @pytest.mark.parametrize(
        "secret", [{}, {"ENTRA_CLIENT_SECRET": "not-used"}], ids=["without-secret", "with-secret"]
    )
    def test_entra_starts_with_its_current_settings(self, start_app, secret):
        idp = FakeIdP(ENTRA_V2)
        client = start_app({**ENTRA, **secret}, idp)

        response = client.get("/internal/me", headers=_bearer(idp.sign(_claims(ENTRA_V2))))

        assert response.status_code == 200, response.text

    @pytest.mark.parametrize(
        ("env", "named"),
        [
            pytest.param({**GENERIC, **ENTRA}, ["OIDC_ISSUER", "ENTRA_TENANT_ID"], id="both-providers"),
            pytest.param({"OIDC_ISSUER": ISSUER}, ["OIDC_CLIENT_ID"], id="missing-setting"),
            pytest.param({}, ["OIDC_ISSUER", "ENTRA_TENANT_ID"], id="no-provider"),
            pytest.param(
                {**GENERIC, "OIDC_ISSUER": "http://idp.test/realms/mattin"}, ["OIDC_ISSUER"], id="http-issuer"
            ),
        ],
    )
    def test_wrong_settings_stop_startup_before_any_side_effect(self, oidc_env, env, named):
        from main import app

        for name, value in env.items():
            oidc_env.setenv(name, value)
        initialize_dbos = AsyncMock(return_value=False)
        oidc_env.setattr("scheduling.periodic_agent_task.initialize_dbos", initialize_dbos)

        with pytest.raises(OIDCConfigurationError) as error:
            with TestClient(app):
                pass

        for variable in named:
            assert variable in str(error.value)
        initialize_dbos.assert_not_called()

    def test_local_mode_starts_with_conflicting_oidc_settings(self, request, oidc_env):
        from main import app

        oidc_env.setenv("AICT_LOGIN", "LOCAL")
        for name, value in {**GENERIC, **ENTRA, "OIDC_LEEWAY_SECONDS": "never"}.items():
            oidc_env.setenv(name, value)

        client = request.getfixturevalue("client")

        assert client.get("/internal/version/").status_code == 200
        assert get_default_provider not in app.dependency_overrides


class TestTokensStayOutOfLogsAndResponses:
    def test_accepted_and_refused_tokens_are_never_written(self, client, serve_oidc, monkeypatch, capsys):
        from routers.internal import auth_utils

        logs = capture_all_logs(monkeypatch)
        marker = "marker-7f3a9c"
        idp = FakeIdP(ISSUER)
        serve_oidc(idp)
        accepted = idp.sign(_claims(nonce=marker))
        refused = {
            idp.sign(_claims(nonce=marker, aud=marker)): 401,
            idp.sign(_claims(nonce=marker, exp=1)): 401,
            idp.sign(_claims(nonce=marker, scope=marker)): 401,
            idp.sign(_claims(nonce=marker, given_name=[marker])): 401,
            idp.sign(_claims(nonce=marker, email_verified=marker)): 403,
            # 503 and not 401: the first request used up the refresh of this minute, and the token is new.
            idp.sign(_claims(nonce=marker), header={"kid": "nowhere"}): 503,
            accepted[:-8] + "AAAAAAAA": 401,
        }
        responses = []

        response = client.get("/internal/me", headers=_bearer(accepted))
        assert response.status_code == 200, response.text
        responses.append(response)
        for token, status_code in refused.items():
            response = client.get("/internal/me", headers=_bearer(token))
            assert response.status_code == status_code, response.text
            responses.append(response)

        # An unexpected error whose message holds the token, as a pydantic error would.
        def broken_lookup(*_args, **_kwargs):
            raise ValueError(f"invalid input: {accepted}")

        monkeypatch.setattr(auth_utils.UserService, "get_user_by_email", broken_lookup)
        response = client.get("/internal/me", headers=_bearer(accepted))
        assert response.status_code == 401
        responses.append(response)

        unreachable = FakeIdP(ISSUER)
        unreachable.unreachable = True
        serve_oidc(unreachable)
        response = client.get("/internal/me", headers=_bearer(accepted))
        assert response.status_code == 503
        responses.append(response)

        captured = capsys.readouterr()
        written = "\n".join(
            [*logs, captured.out, captured.err] + [f"{dict(r.headers)} {r.text}" for r in responses]
        )
        assert any("OIDC token rejected" in line for line in logs)  # the capture works
        assert marker not in written
        for token in [accepted, *refused]:
            _, payload, signature = token.split(".")
            assert payload not in written
            assert signature not in written


LAB = Path(__file__).parents[4] / "docker" / "utilities" / "oidc-lab"
KEYCLOAK = "http://localhost:8180"
KEYCLOAK_TOKENS = f"{KEYCLOAK}/realms/mattin/protocol/openid-connect/token"
FLOCI_AZ_TOKENS = "http://localhost:4577/00000000-0000-0000-0000-000000000002/oauth2/v2.0/token"


def _lab_env(name: str) -> dict:
    """Provider settings of the lab's example file, so that the file is tested too."""
    values = dotenv_values(LAB / f"{name}.env.example")
    return {key: value for key, value in values.items() if key.startswith(("OIDC_", "ENTRA_"))}


def _lab_tokens(url: str, client_id: str, username: str) -> dict:
    form = {"grant_type": "password", "client_id": client_id, "scope": "openid profile email"}
    response = httpx2.post(url, data={**form, "username": username, "password": "lab"}, timeout=10)
    response.raise_for_status()
    return response.json()


def _get_me(client: TestClient, token: str, timeout: float = 15):
    """Call ``/internal/me``, waiting while the keys are not loaded yet (503)."""
    deadline = time.monotonic() + timeout
    response = client.get("/internal/me", headers=_bearer(token))
    while response.status_code == 503 and time.monotonic() < deadline:
        time.sleep(0.2)
        response = client.get("/internal/me", headers=_bearer(token))
    return response


@pytest.mark.skipif(os.getenv("OIDC_LAB") != "1", reason="needs docker/utilities/oidc-lab running and OIDC_LAB=1")
class TestRealIdentityProviders:
    """Keycloak and the Entra ID emulator floci-az. An unreachable lab fails these tests."""

    @pytest.fixture
    def keycloak(self, start_app):
        env = _lab_env("keycloak")
        client = start_app(env)
        return client, lambda username: _lab_tokens(KEYCLOAK_TOKENS, env["OIDC_CLIENT_ID"], username)

    @pytest.fixture
    def entra(self, start_app):
        env = _lab_env("entra")
        client = start_app(env)
        return client, lambda username: _lab_tokens(FLOCI_AZ_TOKENS, env["ENTRA_CLIENT_ID"], username)

    @pytest.fixture
    def new_signing_key(self):
        """Add an active signing key to the Keycloak realm; remove it at the end."""
        created = []
        with httpx2.Client(base_url=KEYCLOAK, timeout=10) as admin:

            def sign_in() -> None:
                form = {"grant_type": "password", "client_id": "admin-cli", "username": "admin", "password": "admin"}
                response = admin.post("/realms/master/protocol/openid-connect/token", data=form)
                response.raise_for_status()
                admin.headers["Authorization"] = f"Bearer {response.json()['access_token']}"

            def add() -> None:
                sign_in()
                realm = admin.get("/admin/realms/mattin").raise_for_status().json()
                config = {"priority": ["500"], "enabled": ["true"], "active": ["true"], "algorithm": ["RS256"]}
                component = {
                    "name": "rotation-test",
                    "providerId": "rsa-generated",
                    "providerType": "org.keycloak.keys.KeyProvider",
                    "parentId": realm["id"],
                    "config": config,
                }
                response = admin.post("/admin/realms/mattin/components", json=component)
                response.raise_for_status()
                created.append(response.headers["Location"])

            yield add

            for location in created:
                sign_in()  # the first token may have expired: it lasts one minute
                admin.delete(location).raise_for_status()

    def test_keycloak_user_signs_in(self, keycloak, db):
        client, tokens = keycloak

        response = _get_me(client, tokens("user@keycloak.test")["id_token"])

        assert response.status_code == 200, response.text
        assert response.json()["email"] == "user@keycloak.test"
        assert response.json()["name"] == "Lab User"
        assert len(_users(db, "user@keycloak.test")) == 1

    def test_keycloak_unverified_email_is_refused(self, keycloak, db):
        client, tokens = keycloak

        response = _get_me(client, tokens("unverified@keycloak.test")["id_token"])

        assert response.status_code == 403
        assert response.json() == EMAIL_NOT_VERIFIED_BODY
        assert _users(db, "unverified@keycloak.test") == []

    def test_entra_user_signs_in(self, entra, db):
        client, tokens = entra

        response = _get_me(client, tokens("reader@entra.test")["id_token"])

        assert response.status_code == 200, response.text
        assert response.json()["email"] == "reader@entra.test"
        assert len(_users(db, "reader@entra.test")) == 1

    def test_entra_user_without_email_is_refused(self, entra, db, monkeypatch):
        client, tokens = entra
        logs = capture_all_logs(monkeypatch)
        users = db.query(User).count()

        assert _get_me(client, tokens("no-mail@entra.test")["id_token"]).status_code == 401
        assert any("OIDC token rejected: email_missing" in line for line in logs)
        assert db.query(User).count() == users

    @pytest.mark.parametrize(
        ("provider", "username", "reason"),
        [
            # Keycloak's access token names another audience; floci-az's only differs in its type.
            pytest.param("keycloak", "user@keycloak.test", "audience", id="keycloak"),
            pytest.param("entra", "reader@entra.test", "token_type", id="entra"),
        ],
    )
    def test_access_token_is_refused(self, request, monkeypatch, provider, username, reason):
        client, tokens = request.getfixturevalue(provider)
        logs = capture_all_logs(monkeypatch)
        issued = tokens(username)

        assert _get_me(client, issued["id_token"]).status_code == 200
        assert _get_me(client, issued["access_token"]).status_code == 401
        assert any(f"OIDC token rejected: {reason}" in line for line in logs)

    def test_keycloak_key_rotation_needs_no_restart(self, keycloak, new_signing_key):
        client, tokens = keycloak
        before = tokens("user@keycloak.test")["id_token"]
        assert _get_me(client, before).status_code == 200

        new_signing_key()
        after = tokens("user@keycloak.test")["id_token"]

        assert after.split(".")[0] != before.split(".")[0]  # the header names another key
        # A lookup of an unknown key is allowed once a minute.
        response = _get_me(client, after, timeout=75)
        assert response.status_code == 200, response.text
        assert _get_me(client, before).status_code == 200
