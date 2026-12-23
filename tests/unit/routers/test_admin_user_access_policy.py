"""Deactivating and activating a user follow the same policy as deleting it.

An admin acts on another admin only within the 24 h window; nobody acts on an omniadmin.
Acting on yourself keeps the service's own 400.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from routers.internal import admin
from services.admin_user_policy import UserPolicyFlags

ACTOR_ID, TARGET_ID = 1, 2
ENDPOINTS = [
    pytest.param(admin.deactivate_user, "deactivate_user", id="deactivate"),
    pytest.param(admin.activate_user, "activate_user", id="activate"),
]


def _auth(user_id=ACTOR_ID):
    return SimpleNamespace(identity=SimpleNamespace(id=str(user_id), email="actor@example.com"))


def _flags(allowed):
    return UserPolicyFlags(can_change_platform_role=allowed, can_delete_user=allowed)


@pytest.mark.asyncio
@pytest.mark.parametrize(("endpoint", "service_method"), ENDPOINTS)
async def test_refused_when_the_policy_forbids_acting_on_the_target(endpoint, service_method):
    auth_context, db = _auth(), MagicMock()
    with (
        patch("services.admin_user_detail_service.AdminUserDetailService.get_user_flags", return_value=_flags(False)),
        patch.object(admin.UserService, service_method) as change,
        pytest.raises(HTTPException) as exc_info,
    ):
        await endpoint(user_id=TARGET_ID, auth_context=auth_context, db=db)

    assert exc_info.value.status_code == 403
    change.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("endpoint", "service_method"), ENDPOINTS)
async def test_allowed_when_the_policy_allows_it(endpoint, service_method):
    user = SimpleNamespace(email="target@example.com", user_id=TARGET_ID, is_active=True)
    with (
        patch("services.admin_user_detail_service.AdminUserDetailService.get_user_flags", return_value=_flags(True)),
        patch.object(admin.UserService, service_method, return_value=user) as change,
    ):
        result = await endpoint(user_id=TARGET_ID, auth_context=_auth(), db=MagicMock())

    assert result["user_id"] == TARGET_ID
    change.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("endpoint", "service_method"), ENDPOINTS)
async def test_missing_target_is_404(endpoint, service_method):
    auth_context, db = _auth(), MagicMock()
    with (
        patch("services.admin_user_detail_service.AdminUserDetailService.get_user_flags", return_value=None),
        patch.object(admin.UserService, service_method) as change,
        pytest.raises(HTTPException) as exc_info,
    ):
        await endpoint(user_id=TARGET_ID, auth_context=auth_context, db=db)

    assert exc_info.value.status_code == 404
    change.assert_not_called()


@pytest.mark.asyncio
async def test_self_deactivation_keeps_the_service_error():
    auth_context, db = _auth(ACTOR_ID), MagicMock()
    with (
        patch("services.admin_user_detail_service.AdminUserDetailService.get_user_flags", return_value=_flags(False)),
        patch.object(
            admin.UserService, "deactivate_user", side_effect=ValueError("Cannot deactivate your own account")
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await admin.deactivate_user(user_id=ACTOR_ID, auth_context=auth_context, db=db)

    assert exc_info.value.status_code == 400
