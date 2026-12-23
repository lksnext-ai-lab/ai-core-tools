from datetime import datetime, timedelta

from services.admin_user_policy import platform_rank, user_policy_flags

NOW = datetime(2026, 12, 4, 12, 0, 0)
OUTSIDE_WINDOW = NOW - timedelta(hours=25)
INSIDE_WINDOW = NOW - timedelta(hours=1)
ACTOR_ID = 1
TARGET_ID = 2


def _flags(
    actor_role,
    actor_is_omni=False,
    target_role="user",
    target_is_omni=False,
    changed_at=None,
    is_self=False,
):
    target_id = ACTOR_ID if is_self else TARGET_ID
    return user_policy_flags(
        actor_id=ACTOR_ID,
        actor_rank=platform_rank(actor_role, actor_is_omni),
        target_id=target_id,
        target_rank=platform_rank(target_role, target_is_omni),
        platform_role_changed_at=changed_at,
        now=NOW,
    )


def test_omniadmin_acts_on_admin_outside_window():
    flags = _flags("user", actor_is_omni=True, target_role="admin", changed_at=OUTSIDE_WINDOW)
    assert flags.can_change_platform_role is True
    assert flags.can_delete_user is True


def test_admin_cannot_touch_admin_outside_window():
    flags = _flags("admin", target_role="admin", changed_at=OUTSIDE_WINDOW)
    assert flags.can_change_platform_role is False
    assert flags.can_delete_user is False


def test_admin_can_touch_admin_inside_window():
    flags = _flags("admin", target_role="admin", changed_at=INSIDE_WINDOW)
    assert flags.can_change_platform_role is True
    assert flags.can_delete_user is True


def test_admin_with_null_timestamp_is_outside_window():
    flags = _flags("admin", target_role="admin", changed_at=None)
    assert flags.can_change_platform_role is False


def test_admin_can_act_on_plain_user():
    flags = _flags("admin", target_role="editor")
    assert flags.can_change_platform_role is True
    assert flags.can_delete_user is True


def test_user_actor_has_no_platform_rights():
    flags = _flags("editor", target_role="viewer")
    assert flags.can_change_platform_role is False
    assert flags.can_delete_user is False


def test_nobody_acts_on_self():
    flags = _flags("admin", actor_is_omni=True, target_role="admin", changed_at=INSIDE_WINDOW, is_self=True)
    assert flags.can_change_platform_role is False
    assert flags.can_delete_user is False


def test_nobody_acts_on_omniadmin():
    flags = _flags("admin", actor_is_omni=True, target_role="admin", target_is_omni=True)
    assert flags.can_change_platform_role is False
    assert flags.can_delete_user is False
