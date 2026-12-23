"""Integration tests for the admin action history (admin_action_log) and the block details."""

import sys

import pytest

from tests.factories import (
    AppCollaboratorFactory,
    AppFactory,
    UserFactory,
    configure_factories,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="The full FastAPI client lifespan imports fcntl on Windows.",
)


@pytest.fixture
def admin_headers(fake_user, db, monkeypatch):
    from utils.local_auth_tokens import mint_access_token

    monkeypatch.setenv("AICT_OMNIADMINS", fake_user.email)
    db.flush()
    token, _ = mint_access_token(fake_user.user_id, fake_user.email, fake_user.name)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owner_and_app(db):
    configure_factories(db)
    owner = UserFactory(platform_role="editor")
    app = AppFactory(owner=owner, name="Ventas")
    db.flush()
    return owner, app


def _history(client, headers, user_id, **params):
    response = client.get(f"/internal/admin/users/{user_id}/history", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_blocking_requires_a_reason(client, admin_headers, owner_and_app):
    _, app = owner_and_app
    response = client.patch(
        f"/internal/admin/apps/{app.app_id}/block", json={"is_admin_blocked": True}, headers=admin_headers
    )
    assert response.status_code == 422


def test_block_and_unblock_are_in_the_owner_and_actor_history(client, admin_headers, fake_user, owner_and_app, db):
    owner, app = owner_and_app
    response = client.patch(
        f"/internal/admin/apps/{app.app_id}/block",
        json={"is_admin_blocked": True, "block_reason": "  Abuse report #12 "},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["block_reason"] == "Abuse report #12"
    db.refresh(app)
    assert app.blocked_by_user_id == fake_user.user_id
    assert app.blocked_at is not None

    detail = client.get(f"/internal/admin/users/{owner.user_id}", headers=admin_headers).json()
    assert detail["owned_apps"][0]["block_reason"] == "Abuse report #12"
    assert detail["owned_apps"][0]["blocked_at"]

    # Blocking again changes nothing and records nothing.
    client.patch(
        f"/internal/admin/apps/{app.app_id}/block",
        json={"is_admin_blocked": True, "block_reason": "again"},
        headers=admin_headers,
    )
    client.patch(f"/internal/admin/apps/{app.app_id}/block", json={"is_admin_blocked": False}, headers=admin_headers)

    page = _history(client, admin_headers, owner.user_id)
    assert page["total"] == 2
    unblock, block = page["items"]
    assert (unblock["action"], block["action"]) == ("app.unblock", "app.block")
    assert block["actor_email"] == fake_user.email
    assert block["related_email"] == owner.email
    assert block["app_name"] == "Ventas"
    assert block["details"] == {"reason": "Abuse report #12"}
    assert _history(client, admin_headers, fake_user.user_id)["total"] == 2


def test_access_grant_change_and_removal_are_recorded_with_roles(client, admin_headers, owner_and_app, db):
    _, app = owner_and_app
    member = UserFactory(platform_role="editor")
    db.flush()
    url = f"/internal/admin/users/{member.user_id}/apps/{app.app_id}"

    assert client.put(url, json={"role": "editor"}, headers=admin_headers).status_code == 200
    assert client.put(url, json={"role": "editor"}, headers=admin_headers).status_code == 200  # same role: no record
    assert client.put(url, json={"role": "viewer"}, headers=admin_headers).status_code == 200
    assert client.delete(url, headers=admin_headers).status_code == 200

    items = _history(client, admin_headers, member.user_id)["items"]
    assert [(i["action"], i["details"]) for i in items] == [
        ("app_access.remove", {"from": "viewer"}),
        ("app_access.change", {"from": "editor", "to": "viewer"}),
        ("app_access.grant", {"to": "editor"}),
    ]


def test_a_failed_action_records_nothing(client, admin_headers, owner_and_app, db):
    owner, app = owner_and_app
    # The owner already has access: the grant is refused with 400, and no record is written.
    response = client.put(
        f"/internal/admin/users/{owner.user_id}/apps/{app.app_id}", json={"role": "editor"}, headers=admin_headers
    )
    assert response.status_code == 400
    assert _history(client, admin_headers, owner.user_id)["total"] == 0


def test_transfer_and_platform_role_change_are_recorded(client, admin_headers, owner_and_app, db):
    owner, app = owner_and_app
    recipient = UserFactory(platform_role="editor")
    db.flush()

    response = client.post(
        f"/internal/admin/apps/{app.app_id}/transfer", json={"new_owner_id": recipient.user_id}, headers=admin_headers
    )
    assert response.status_code == 200, response.text
    response = client.post(
        f"/internal/admin/users/{recipient.user_id}/set-platform-role", json={"role": "viewer"}, headers=admin_headers
    )
    assert response.status_code == 200, response.text

    transfer = _history(client, admin_headers, owner.user_id)["items"][0]
    assert (transfer["action"], transfer["target_email"], transfer["related_email"]) == (
        "app.transfer", recipient.email, owner.email,
    )
    actions = [(i["action"], i["details"]) for i in _history(client, admin_headers, recipient.user_id)["items"]]
    assert actions == [("user.platform_role", {"from": "editor", "to": "viewer"}), ("app.transfer", None)]


def test_app_deletion_is_recorded_with_its_saved_name(client, admin_headers, fake_user, owner_and_app, db):
    owner, app = owner_and_app
    app_id = app.app_id
    response = client.delete(f"/internal/admin/apps/{app_id}", headers=admin_headers)
    assert response.status_code == 200, response.text

    deletion = _history(client, admin_headers, owner.user_id)["items"][0]
    assert (deletion["action"], deletion["app_id"], deletion["app_name"]) == ("app.delete", None, "Ventas")
    assert deletion["details"] == {"app_id": app_id}


def test_history_survives_user_deletion_with_saved_emails(client, admin_headers, fake_user, owner_and_app, db):
    owner, app = owner_and_app
    member = UserFactory(platform_role="editor")
    db.flush()
    AppCollaboratorFactory(app=app, user=member, invited_by=owner.user_id)
    db.flush()
    member_email = member.email

    response = client.request("DELETE", f"/internal/admin/users/{member.user_id}", headers=admin_headers)
    assert response.status_code == 200, response.text

    deletion = _history(client, admin_headers, fake_user.user_id)["items"][0]
    assert deletion["action"] == "user.delete"
    assert deletion["target_user_id"] is None  # ON DELETE SET NULL
    assert deletion["target_email"] == member_email
    assert deletion["details"] == {"user_id": member.user_id, "mode": "block"}


def test_history_is_paged_newest_first_and_admin_only(client, admin_headers, owner_and_app, db):
    owner, app = owner_and_app
    for blocked in (True, False, True):
        body = {"is_admin_blocked": blocked, "block_reason": "r"} if blocked else {"is_admin_blocked": False}
        client.patch(f"/internal/admin/apps/{app.app_id}/block", json=body, headers=admin_headers)

    page = _history(client, admin_headers, owner.user_id, limit=2, offset=0)
    assert page["total"] == 3
    assert [i["action"] for i in page["items"]] == ["app.block", "app.unblock"]
    assert [i["action"] for i in _history(client, admin_headers, owner.user_id, limit=2, offset=2)["items"]] == ["app.block"]

    from utils.local_auth_tokens import mint_access_token

    token, _ = mint_access_token(owner.user_id, owner.email, owner.name)
    owner_headers = {"Authorization": f"Bearer {token}"}
    assert client.get(f"/internal/admin/users/{owner.user_id}/history", headers=owner_headers).status_code == 403
    assert client.get("/internal/admin/users/999999/history", headers=admin_headers).status_code == 404


def _headers_for(user) -> dict:
    from utils.local_auth_tokens import mint_access_token

    token, _ = mint_access_token(user.user_id, user.email, user.name)
    return {"Authorization": f"Bearer {token}"}


def test_ownership_offers_are_recorded(client, admin_headers, owner_and_app, db):
    owner, app = owner_and_app
    first, second = UserFactory(platform_role="editor"), UserFactory(platform_role="editor")
    db.flush()
    base = f"/internal/apps/{app.app_id}/ownership"

    offer = client.post(f"{base}/offer", json={"new_owner_id": first.user_id}, headers=_headers_for(owner))
    assert offer.status_code in (200, 201), offer.text
    declined = client.post(f"{base}/decline/{offer.json()['collaboration_id']}", headers=_headers_for(first))
    assert declined.status_code in (200, 204), declined.text

    assert client.post(f"{base}/offer", json={"new_owner_id": second.user_id}, headers=_headers_for(owner)).status_code in (200, 201)
    assert client.delete(f"{base}/offer", headers=_headers_for(owner)).status_code in (200, 204)

    offer = client.post(f"{base}/offer", json={"new_owner_id": second.user_id}, headers=_headers_for(owner))
    accepted = client.post(f"{base}/accept/{offer.json()['collaboration_id']}", headers=_headers_for(second))
    assert accepted.status_code == 200, accepted.text

    actions = [i["action"] for i in _history(client, admin_headers, owner.user_id)["items"]]
    assert actions == [
        "app.ownership_accept",
        "app.ownership_offer",
        "app.ownership_offer_cancel",
        "app.ownership_offer",
        "app.ownership_decline",
        "app.ownership_offer",
    ]
    accept = _history(client, admin_headers, second.user_id)["items"][0]
    assert (accept["actor_email"], accept["target_email"], accept["related_email"]) == (
        second.email, second.email, owner.email,
    )


def test_deleting_a_blocked_app_keeps_its_earlier_records_with_the_saved_name(
    client, admin_headers, owner_and_app, db
):
    from models.admin_action_log import AdminActionLog

    owner, app = owner_and_app
    app_id = app.app_id
    client.patch(
        f"/internal/admin/apps/{app_id}/block", json={"is_admin_blocked": True, "block_reason": "r"}, headers=admin_headers
    )
    assert db.query(AdminActionLog).filter(AdminActionLog.app_id == app_id).count() == 1

    assert client.delete(f"/internal/admin/apps/{app_id}", headers=admin_headers).status_code == 200

    db.expire_all()
    assert db.query(AdminActionLog).filter(AdminActionLog.app_id == app_id).count() == 0  # ON DELETE SET NULL
    actions = {(i["action"], i["app_id"], i["app_name"]) for i in _history(client, admin_headers, owner.user_id)["items"]}
    assert actions == {("app.block", None, "Ventas"), ("app.delete", None, "Ventas")}


def test_deleting_the_admin_who_blocked_an_app_keeps_the_block_and_its_records(client, owner_and_app, db, monkeypatch):
    from models.app import App
    from services.admin_app_management_service import AdminAppManagementService
    from services.user_service import UserService

    owner, app = owner_and_app
    blocker, deleter = UserFactory(platform_role="admin"), UserFactory(platform_role="admin")
    db.flush()
    AdminAppManagementService(db).set_blocked(app.app_id, True, actor_user_id=blocker.user_id, reason="r")
    blocker_email = blocker.email

    UserService.delete_user(db, blocker.user_id, actor_user_id=deleter.user_id, mode="block")

    db.expire_all()
    app = db.get(App, app.app_id)
    assert app.is_admin_blocked is True
    assert app.block_reason == "r"
    assert app.blocked_by_user_id is None  # ON DELETE SET NULL
    monkeypatch.setenv("AICT_OMNIADMINS", deleter.email)
    block = _history(client, _headers_for(deleter), owner.user_id)["items"][0]
    assert (block["action"], block["actor_user_id"], block["actor_email"]) == ("app.block", None, blocker_email)
