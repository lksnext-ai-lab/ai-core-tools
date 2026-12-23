from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.admin_app_management_service import AdminAppManagementService


def _service_with(app, api_keys):
    db = MagicMock()
    app_repository = MagicMock()
    app_repository.get_by_id.return_value = app
    key_repository = MagicMock()
    key_repository.get_by_app_id.return_value = api_keys
    with (
        patch("services.admin_app_management_service.AppRepository", return_value=app_repository),
        patch("services.admin_app_management_service.APIKeyRepository", return_value=key_repository),
    ):
        service = AdminAppManagementService(db)
    return service, db, app_repository, key_repository


def test_blocking_app_deactivates_only_previously_active_keys():
    app = SimpleNamespace(app_id=12, is_admin_blocked=False)
    active_key = SimpleNamespace(is_active=True, disabled_by_app=False)
    inactive_key = SimpleNamespace(is_active=False, disabled_by_app=False)
    service, db, _, _ = _service_with(app, [active_key, inactive_key])

    result = service.set_blocked(12, True)

    assert result is app
    assert app.is_admin_blocked is True
    assert active_key.is_active is False
    assert active_key.disabled_by_app is True
    assert inactive_key.is_active is False
    assert inactive_key.disabled_by_app is False
    db.commit.assert_called_once()


def test_unblocking_app_reactivates_only_keys_disabled_by_that_block():
    app = SimpleNamespace(app_id=12, is_admin_blocked=True)
    block_disabled_key = SimpleNamespace(is_active=False, disabled_by_app=True)
    already_inactive_key = SimpleNamespace(is_active=False, disabled_by_app=False)
    service, db, _, _ = _service_with(app, [block_disabled_key, already_inactive_key])

    result = service.set_blocked(12, False)

    assert result is app
    assert app.is_admin_blocked is False
    assert block_disabled_key.is_active is True
    assert block_disabled_key.disabled_by_app is False
    assert already_inactive_key.is_active is False
    db.commit.assert_called_once()


def test_blocking_stores_who_when_and_why_and_unblocking_clears_them():
    app = SimpleNamespace(app_id=12, name="Ventas", owner_id=5, is_admin_blocked=False,
                          blocked_by_user_id=None, blocked_at=None, block_reason=None)
    service, db, _, _ = _service_with(app, [])
    db.info = {}

    with patch("services.admin_app_management_service.user_ref", return_value=None):
        service.set_blocked(12, True, actor_user_id=1, reason="Abuse report #12")

    assert (app.blocked_by_user_id, app.block_reason) == (1, "Abuse report #12")
    assert app.blocked_at is not None
    assert [entry.action for entry in db.info["admin_action_log_pending"]] == ["app.block"]
    assert db.info["admin_action_log_pending"][0].details == {"reason": "Abuse report #12"}

    with patch("services.admin_app_management_service.user_ref", return_value=None):
        service.set_blocked(12, False, actor_user_id=1)

    assert (app.blocked_by_user_id, app.blocked_at, app.block_reason) == (None, None, None)


def test_blocking_an_already_blocked_app_records_nothing():
    app = SimpleNamespace(app_id=12, is_admin_blocked=True)
    service, db, _, _ = _service_with(app, [])
    db.info = {}

    service.set_blocked(12, True, actor_user_id=1, reason="again")

    assert db.info == {}
    db.commit.assert_not_called()
