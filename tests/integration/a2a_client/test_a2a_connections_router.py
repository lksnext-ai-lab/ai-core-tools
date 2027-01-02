"""Internal router of A2A connections: RBAC, tenant isolation, error mapping, rate limit, secret hygiene (step_009)."""

from __future__ import annotations

import pytest
from main import app as fastapi_app
from models.app_collaborator import CollaborationRole
from routers.internal.a2a_connections import get_a2a_cfg, get_a2a_connection_service
from services.a2a_client.connection_service import A2AConnectionService
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode
from services.rate_limit_service import rate_limit_service

from tests.factories import AppFactory, UserFactory, configure_factories
from tests.integration.routers.internal._eos_helpers import headers_for, member_headers

from ._support import CARD_URL, FakeAdapter, FakeDiscovery, make_cfg

pytestmark = pytest.mark.integration

SECRET = "sk-super-secret-value-123"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _committed(db, fake_app):
    db.commit()


@pytest.fixture
def discovery():
    return FakeDiscovery()


@pytest.fixture
def cfg():
    return make_cfg(enabled=True, admin_rate_limit_per_minute=10)


@pytest.fixture(autouse=True)
def _wire(db, discovery, cfg):
    adapter = FakeAdapter()
    fastapi_app.dependency_overrides[get_a2a_cfg] = lambda: cfg
    fastapi_app.dependency_overrides[get_a2a_connection_service] = lambda: (
        A2AConnectionService(db, discovery, adapter, cfg)
    )
    yield
    fastapi_app.dependency_overrides.pop(get_a2a_cfg, None)
    fastapi_app.dependency_overrides.pop(get_a2a_connection_service, None)


@pytest.fixture
def base(fake_app):
    return f"/internal/apps/{fake_app.app_id}/a2a-connections"


@pytest.fixture
def member(db, fake_app):
    """Factory: headers of a fresh member holding ``role`` (committed, the service rolls back before network)."""

    def make(role: CollaborationRole) -> dict:
        headers = member_headers(db, fake_app, role)
        db.commit()
        return headers

    return make


@pytest.fixture
def admin(member):
    return member(CollaborationRole.ADMINISTRATOR)


@pytest.fixture
def viewer(member):
    return member(CollaborationRole.VIEWER)


@pytest.fixture
def editor(member):
    return member(CollaborationRole.EDITOR)


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    rate_limit_service.reset_for_tests()
    yield
    rate_limit_service.reset_for_tests()


def other_base_for(other):
    return f"/internal/apps/{other.app_id}/a2a-connections"


def _create_body(name="remote", **extra):
    return {"name": name, "card_url": CARD_URL, **extra}


def _create(client, base, admin, name="remote", **extra):
    resp = client.post(f"{base}/", json=_create_body(name, **extra), headers=admin)
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.parametrize("who", ["viewer", "editor"])
def test_read_only_roles_read(client, base, admin, who, request):
    viewer = request.getfixturevalue(who)
    cid = _create(client, base, admin)["id"]
    assert client.get(f"{base}/", headers=viewer).status_code == 200
    assert client.get(f"{base}/{cid}", headers=viewer).status_code == 200
    assert client.get(f"{base}/{cid}/usage", headers=viewer).status_code == 200


@pytest.mark.parametrize("who", ["viewer", "editor"])
def test_non_admins_are_403_on_every_mutation(client, base, admin, who, request):
    headers = request.getfixturevalue(who)
    cid = _create(client, base, admin)["id"]
    calls = [
        ("post", f"{base}/", _create_body("other")),
        ("put", f"{base}/{cid}", {"name": "x"}),
        ("delete", f"{base}/{cid}", None),
        ("post", f"{base}/discover", {"card_url": CARD_URL}),
        ("post", f"{base}/{cid}/test", None),
        ("post", f"{base}/{cid}/refresh", None),
    ]
    for method, url, body in calls:
        kwargs = {"json": body} if body is not None else {}
        resp = getattr(client, method)(url, headers=headers, **kwargs)
        assert resp.status_code == 403, (method, url, resp.status_code)


def test_admin_full_flow(client, base, admin):
    cid = _create(client, base, admin)["id"]
    assert (
        client.post(
            f"{base}/discover", json={"card_url": CARD_URL}, headers=admin
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"{base}/{cid}", json={"send_files_enabled": True}, headers=admin
        ).status_code
        == 200
    )
    assert client.post(f"{base}/{cid}/test", headers=admin).status_code == 200
    assert client.post(f"{base}/{cid}/refresh", headers=admin).status_code == 200
    assert client.delete(f"{base}/{cid}", headers=admin).status_code == 204
    assert client.get(f"{base}/{cid}", headers=admin).status_code == 404


def test_non_member_is_rejected(client, base, db):
    configure_factories(db)
    user = UserFactory()
    db.commit()
    headers = headers_for(user)
    assert client.get(f"{base}/", headers=headers).status_code in (403, 404)
    assert client.post(
        f"{base}/", json=_create_body(), headers=headers
    ).status_code in (403, 404)


def test_foreign_app_connection_is_404_everywhere(client, base, admin, db):
    configure_factories(db)
    other = AppFactory()
    db.commit()
    other_headers = member_headers(db, other, CollaborationRole.ADMINISTRATOR)
    db.commit()
    _create(client, base, admin, "mine")
    assert client.get(f"{other_base_for(other)}/", headers=other_headers).json() == []
    other_base = f"/internal/apps/{other.app_id}/a2a-connections"
    cid = _create(client, base, admin)["id"]
    for method, suffix, body in [
        ("get", "", None),
        ("get", "/usage", None),
        ("put", "", {"name": "x"}),
        ("delete", "", None),
        ("post", "/test", None),
        ("post", "/refresh", None),
    ]:
        kwargs = {"json": body} if body is not None else {}
        resp = getattr(client, method)(
            f"{other_base}/{cid}{suffix}", headers=other_headers, **kwargs
        )
        assert resp.status_code == 404, (method, suffix, resp.status_code)
        assert resp.json()["error_code"] == "NOT_FOUND"
    # untouched in the owning App
    assert client.get(f"{base}/{cid}", headers=admin).status_code == 200


@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        (A2AErrorCode.A2A_NAME_CONFLICT, 409),
        (A2AErrorCode.A2A_CONNECTION_CHANGED, 409),
        (A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED, 422),
        (A2AErrorCode.A2A_CREDENTIALS_REQUIRED, 422),
        (A2AErrorCode.A2A_BLOCKED_DESTINATION, 400),
        (A2AErrorCode.A2A_INVALID_URL, 400),
        (A2AErrorCode.A2A_INVALID_CARD, 422),
        (A2AErrorCode.A2A_UNREACHABLE, 502),
        (A2AErrorCode.A2A_AUTH_FAILED, 502),
        (A2AErrorCode.A2A_TIMEOUT, 502),
        (A2AErrorCode.A2A_CLIENT_DISABLED, 503),
    ],
)
def test_error_code_mapping(client, base, admin, discovery, code, status_code):
    discovery.exc = A2AClientAppError(code)
    resp = client.post(f"{base}/discover", json={"card_url": CARD_URL}, headers=admin)
    assert resp.status_code == status_code
    body = resp.json()
    assert body["error_code"] == str(code)
    assert "http" not in body["detail"]


def test_duplicate_name_is_409_name_conflict(client, base, admin):
    _create(client, base, admin, "dup")
    resp = client.post(f"{base}/", json=_create_body("dup"), headers=admin)
    assert resp.status_code == 409
    assert resp.json()["error_code"] == "A2A_NAME_CONFLICT"


def test_kill_switch(client, base, admin, db, discovery):
    cid = _create(client, base, admin)["id"]
    disabled = make_cfg(enabled=False, admin_rate_limit_per_minute=10)
    fastapi_app.dependency_overrides[get_a2a_cfg] = lambda: disabled
    fastapi_app.dependency_overrides[get_a2a_connection_service] = lambda: (
        A2AConnectionService(db, discovery, FakeAdapter(), disabled)
    )
    for url, body in [
        (f"{base}/discover", {"card_url": CARD_URL}),
        (f"{base}/", _create_body("x2")),
        (f"{base}/{cid}/test", None),
        (f"{base}/{cid}/refresh", None),
    ]:
        kwargs = {"json": body} if body is not None else {}
        resp = client.post(url, headers=admin, **kwargs)
        assert resp.status_code == 503, url
        assert resp.json()["error_code"] == "A2A_CLIENT_DISABLED"
    assert client.get(f"{base}/", headers=admin).status_code == 200
    assert client.delete(f"{base}/{cid}", headers=admin).status_code == 204


@pytest.mark.parametrize("spender", ["test", "refresh"])
def test_rate_limit_shared_budget_429(client, base, admin, spender):
    cid = _create(client, base, admin)["id"]  # consumes 1
    for _ in range(9):
        assert client.post(f"{base}/{cid}/{spender}", headers=admin).status_code == 200
    resp = client.post(f"{base}/discover", json={"card_url": CARD_URL}, headers=admin)
    assert resp.status_code == 429
    assert resp.json()["error_code"] == "A2A_RATE_LIMITED"
    assert resp.headers["X-RateLimit-Limit"] == "10"
    assert resp.headers["X-RateLimit-Remaining"] == "0"
    assert int(resp.headers["X-RateLimit-Reset"]) > 0
    assert int(resp.headers["Retry-After"]) >= 1
    assert (
        client.post(f"{base}/", json=_create_body("late"), headers=admin).status_code
        == 429
    )
    assert client.get(f"{base}/", headers=admin).status_code == 200


def test_put_budget_is_spent_only_when_the_card_url_really_changes(client, base, admin):
    cid = _create(client, base, admin)["id"]  # 1
    for _ in range(9):
        client.post(f"{base}/discover", json={"card_url": CARD_URL}, headers=admin)
    assert (
        client.put(f"{base}/{cid}", json={"name": "renamed"}, headers=admin).status_code
        == 200
    )
    same = client.put(f"{base}/{cid}", json={"card_url": CARD_URL}, headers=admin)
    assert same.status_code == 200  # identical URL: no network, no budget
    changed = client.put(
        f"{base}/{cid}", json={"card_url": "https://other.example"}, headers=admin
    )
    assert changed.status_code == 429
    assert changed.json()["error_code"] == "A2A_RATE_LIMITED"


def test_rate_limit_is_per_user(client, base, admin, member):
    for _ in range(11):
        client.post(f"{base}/discover", json={"card_url": CARD_URL}, headers=admin)
    other = member(CollaborationRole.ADMINISTRATOR)
    assert (
        client.post(
            f"{base}/discover", json={"card_url": CARD_URL}, headers=other
        ).status_code
        == 200
    )


def test_viewer_not_rate_limited_before_role_check(client, base, viewer):
    for _ in range(12):
        assert (
            client.post(
                f"{base}/discover", json={"card_url": CARD_URL}, headers=viewer
            ).status_code
            == 403
        )


def test_no_secret_in_any_response(client, base, admin):
    auth = {"scheme": "api_key", "location": "header", "name": "X-Key", "value": SECRET}
    created = client.post(
        f"{base}/", json=_create_body("secret", auth=auth), headers=admin
    )
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    texts = [created.text]
    texts.append(client.get(f"{base}/", headers=admin).text)
    texts.append(client.get(f"{base}/{cid}", headers=admin).text)
    texts.append(
        client.put(f"{base}/{cid}", json={"name": "renamed"}, headers=admin).text
    )
    texts.append(client.post(f"{base}/{cid}/test", headers=admin).text)
    texts.append(client.post(f"{base}/{cid}/refresh", headers=admin).text)
    for text in texts:
        assert SECRET not in text


LEAK = "https://secret.internal/x"


def test_error_context_never_reaches_the_response(client, base, admin, discovery):
    cid = _create(client, base, admin)["id"]
    leaking = A2AClientAppError(A2AErrorCode.A2A_UNREACHABLE, f"cannot reach {LEAK}")
    leaking.__cause__ = RuntimeError(LEAK)
    discovery.exc = leaking
    responses = [
        client.post(f"{base}/discover", json={"card_url": CARD_URL}, headers=admin),
        client.post(f"{base}/", json=_create_body("leaky"), headers=admin),
        client.post(f"{base}/{cid}/test", headers=admin),
        client.post(f"{base}/{cid}/refresh", headers=admin),
        client.put(f"{base}/{cid}", json={"card_url": CARD_URL}, headers=admin),
    ]
    for resp in responses:
        assert "secret.internal" not in resp.text, resp.request.url
        assert LEAK not in resp.text


def test_bad_body_is_a_scrubbed_422(client, base, admin):
    auth = {
        "scheme": "api_key",
        "location": "header",
        "name": "bad name!",
        "value": SECRET,
    }
    resp = client.post(f"{base}/", json=_create_body("v", auth=auth), headers=admin)
    assert resp.status_code == 422
    assert SECRET not in resp.text
    assert "input" not in resp.text and "ctx" not in resp.text
    assert resp.json()["detail"][0]["loc"]


def test_service_validation_error_maps_to_400_with_code(client, base, admin):
    resp = client.post(
        f"{base}/", json=_create_body("v", selected_skill_ids=["nope"]), headers=admin
    )
    assert resp.status_code == 400
    assert resp.json()["error_code"] == "VALIDATION_ERROR"


def test_cookie_session_without_csrf_token_is_403(client, base, admin):
    token = admin["Authorization"].split(" ", 1)[1]
    client.cookies.set("access_token", token)
    try:
        resp = client.post(f"{base}/discover", json={"card_url": CARD_URL})
    finally:
        client.cookies.clear()
    assert resp.status_code == 403
