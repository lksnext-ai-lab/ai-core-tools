"""Pure permission policy for the admin user-detail page.

No database or framework access: callers pass ranks, app roles and
timestamps, and receive the allowed-action flags. Rules follow
docs/guides/permissions-matrix.md.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum
from typing import Optional

from models.app_collaborator import CollaborationRole

ADMIN_CHANGE_WINDOW = timedelta(hours=24)


class PlatformRank(IntEnum):
    USER = 1
    ADMIN = 2
    OMNIADMIN = 3


def platform_rank(platform_role: Optional[str], is_omniadmin: bool) -> PlatformRank:
    if is_omniadmin:
        return PlatformRank.OMNIADMIN
    if platform_role == "admin":
        return PlatformRank.ADMIN
    return PlatformRank.USER


def within_admin_window(changed_at: Optional[datetime], now: datetime) -> bool:
    """A NULL timestamp is outside the window, so it can never be downgraded."""
    return changed_at is not None and now - changed_at < ADMIN_CHANGE_WINDOW


@dataclass(frozen=True)
class UserPolicyFlags:
    can_change_platform_role: bool
    can_delete_user: bool


def user_policy_flags(
    actor_id: int,
    actor_rank: PlatformRank,
    target_id: int,
    target_rank: PlatformRank,
    platform_role_changed_at: Optional[datetime],
    now: datetime,
) -> UserPolicyFlags:
    allowed = _can_act_on_user(
        actor_id, actor_rank, target_id, target_rank, platform_role_changed_at, now
    )
    return UserPolicyFlags(can_change_platform_role=allowed, can_delete_user=allowed)


def _can_act_on_user(
    actor_id: int,
    actor_rank: PlatformRank,
    target_id: int,
    target_rank: PlatformRank,
    platform_role_changed_at: Optional[datetime],
    now: datetime,
) -> bool:
    if actor_id == target_id or target_rank is PlatformRank.OMNIADMIN:
        return False
    if actor_rank is PlatformRank.USER:
        return False
    if actor_rank is PlatformRank.OMNIADMIN or target_rank is PlatformRank.USER:
        return True
    return within_admin_window(platform_role_changed_at, now)


@dataclass(frozen=True)
class AppPolicyContext:
    actor_rank: PlatformRank
    # OWNER when the actor owns the app, ADMINISTRATOR for an accepted app admin, None otherwise.
    actor_app_role: Optional[CollaborationRole]
    owner_rank: PlatformRank
    target_rank: PlatformRank
    # Target's role in the app; None when the target owns the app.
    membership_role: Optional[CollaborationRole]
    membership_granted_at: Optional[datetime]
    now: datetime


@dataclass(frozen=True)
class AppPolicyFlags:
    can_block: bool
    can_grant: bool
    can_revoke: bool
    can_delete_app: bool
    can_transfer: bool


_NO_APP_ACTIONS = AppPolicyFlags(False, False, False, False, False)
_FULL_APP_ACTIONS = AppPolicyFlags(True, True, True, True, True)


def app_policy_flags(ctx: AppPolicyContext) -> AppPolicyFlags:
    flags = _app_action_flags(ctx)
    # Transfer depends only on the actor and owner ranks, so it applies on every branch.
    return AppPolicyFlags(
        can_block=flags.can_block,
        can_grant=flags.can_grant,
        can_revoke=flags.can_revoke,
        can_delete_app=flags.can_delete_app,
        can_transfer=app_transfer_allowed(ctx.actor_rank, ctx.owner_rank),
    )


def _app_action_flags(ctx: AppPolicyContext) -> AppPolicyFlags:
    # An omniadmin is never the target of any app action.
    if ctx.target_rank is PlatformRank.OMNIADMIN:
        return _NO_APP_ACTIONS
    # An omniadmin's app is managed only by that omniadmin.
    if ctx.owner_rank is PlatformRank.OMNIADMIN and ctx.actor_app_role is not CollaborationRole.OWNER:
        return _NO_APP_ACTIONS
    if ctx.actor_app_role is CollaborationRole.OWNER:
        return _FULL_APP_ACTIONS
    if ctx.actor_app_role is CollaborationRole.ADMINISTRATOR:
        return _administrator_app_flags(ctx)
    if ctx.actor_rank is PlatformRank.USER:
        return _NO_APP_ACTIONS
    # Omniadmins act on any non-omniadmin app; platform admins only on normal users' apps.
    if ctx.actor_rank is PlatformRank.OMNIADMIN or ctx.owner_rank is PlatformRank.USER:
        return _FULL_APP_ACTIONS
    return _NO_APP_ACTIONS


def app_block_allowed(
    actor_rank: PlatformRank,
    actor_app_role: Optional[CollaborationRole],
    owner_rank: PlatformRank,
) -> bool:
    """Block/unblock depends only on the actor and the app owner, never on the target user."""
    if owner_rank is PlatformRank.OMNIADMIN:
        return actor_app_role is CollaborationRole.OWNER
    if actor_app_role in (CollaborationRole.OWNER, CollaborationRole.ADMINISTRATOR):
        return True
    if actor_rank is PlatformRank.USER:
        return False
    return actor_rank is PlatformRank.OMNIADMIN or owner_rank is PlatformRank.USER


def app_transfer_allowed(actor_rank: PlatformRank, owner_rank: PlatformRank) -> bool:
    """Omniadmin: any app not owned by an omniadmin. Platform admin: only apps owned by a user."""
    if owner_rank is PlatformRank.OMNIADMIN:
        return False
    if actor_rank is PlatformRank.OMNIADMIN:
        return True
    return actor_rank is PlatformRank.ADMIN and owner_rank is PlatformRank.USER


def _administrator_app_flags(ctx: AppPolicyContext) -> AppPolicyFlags:
    """Accepted ADMINISTRATOR of an app they do not own: block, and manage non-admins' access."""
    if ctx.target_rank is PlatformRank.USER:
        manage_access = True
    else:
        # Revoking another ADMINISTRATOR: platform admins only, and in admin-owned apps only within the window.
        manage_access = (
            ctx.membership_role is CollaborationRole.ADMINISTRATOR
            and ctx.actor_rank is not PlatformRank.USER
            and (
                ctx.owner_rank is PlatformRank.USER
                or (
                    ctx.owner_rank is PlatformRank.ADMIN
                    and within_admin_window(ctx.membership_granted_at, ctx.now)
                )
            )
        )
    return AppPolicyFlags(
        can_block=True,
        can_grant=manage_access,
        can_revoke=manage_access,
        can_delete_app=ctx.actor_rank is PlatformRank.OMNIADMIN,
        can_transfer=False,
    )
