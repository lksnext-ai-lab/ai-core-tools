"""Platform-admin operations for blocking and deleting apps."""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session


from models.app import App
from models.api_key import APIKey
from models.app_collaborator import CollaborationRole
from repositories.admin_user_detail_repository import AdminUserDetailRepository
from repositories.api_key_repository import APIKeyRepository
from repositories.app_repository import AppRepository
from services.admin_action_log_service import (
    APP_BLOCK,
    APP_UNBLOCK,
    AppRef,
    discard_pending_admin_actions,
    record_admin_action,
    user_ref,
)
from services.admin_user_policy import (
    AppPolicyContext,
    PlatformRank,
    app_block_allowed,
    app_policy_flags,
    app_transfer_allowed,
    platform_rank,
)
from utils.config import is_omniadmin
from utils.logger import get_logger

logger = get_logger(__name__)


def _set_api_keys_blocked(api_keys: list[APIKey], blocked: bool) -> None:
    for api_key in api_keys:
        if blocked and api_key.is_active:
            api_key.is_active = False
            api_key.disabled_by_app = True
        elif not blocked and api_key.disabled_by_app:
            api_key.is_active = True
            api_key.disabled_by_app = False


class AdminAppManagementService:
    def __init__(self, db: Session):
        self.db = db
        self.app_repository = AppRepository(db)
        self.api_key_repository = APIKeyRepository()

    def can_block_app(self, actor_user_id: int, app_id: int) -> bool:
        """Return whether the actor may block or unblock this app (permissions-matrix.md)."""
        repository = AdminUserDetailRepository(self.db)
        actor = repository.get_user(actor_user_id)
        if actor is None:
            return False
        owners = repository.get_app_owners([app_id])
        owner = owners.get(app_id)
        owner_rank = (
            platform_rank(owner.owner_platform_role, is_omniadmin(owner.owner_email))
            if owner is not None
            else PlatformRank.USER
        )
        actor_app_roles = repository.get_actor_app_roles(actor_user_id, [app_id])
        return app_block_allowed(
            platform_rank(actor.platform_role, is_omniadmin(actor.email)),
            actor_app_roles.get(app_id),
            owner_rank,
        )

    def can_delete_app(self, actor_user_id: int, app_id: int) -> bool:
        """Return whether the actor may delete this app; the app owner is the policy target."""
        repository = AdminUserDetailRepository(self.db)
        actor = repository.get_user(actor_user_id)
        if actor is None:
            return False
        owner = repository.get_app_owners([app_id]).get(app_id)
        if owner is None:
            return False
        owner_rank = platform_rank(owner.owner_platform_role, is_omniadmin(owner.owner_email))
        actor_app_roles = repository.get_actor_app_roles(actor_user_id, [app_id])
        flags = app_policy_flags(
            AppPolicyContext(
                actor_rank=platform_rank(actor.platform_role, is_omniadmin(actor.email)),
                actor_app_role=actor_app_roles.get(app_id),
                owner_rank=owner_rank,
                target_rank=owner_rank,
                membership_role=None,
                membership_granted_at=None,
                now=datetime.now(),
            )
        )
        return flags.can_delete_app

    def can_transfer_app(self, actor_user_id: int, app_id: int) -> bool:
        """Return whether the actor may transfer this app's ownership; depends on actor and owner ranks only."""
        repository = AdminUserDetailRepository(self.db)
        actor = repository.get_user(actor_user_id)
        if actor is None:
            return False
        owner = repository.get_app_owners([app_id]).get(app_id)
        if owner is None:
            return False
        return app_transfer_allowed(
            platform_rank(actor.platform_role, is_omniadmin(actor.email)),
            platform_rank(owner.owner_platform_role, is_omniadmin(owner.owner_email)),
        )

    def can_change_app_access(
        self,
        actor_user_id: int,
        app_id: int,
        target_user_id: int,
        new_role: Optional[CollaborationRole],
    ) -> bool:
        """Return whether the actor may set the target's app role (None removes access).

        Downgrades and removals need can_revoke; other changes need can_grant.
        """
        repository = AdminUserDetailRepository(self.db)
        actor = repository.get_user(actor_user_id)
        target = repository.get_user(target_user_id)
        if actor is None or target is None:
            return False
        owner = repository.get_app_owners([app_id]).get(app_id)
        owner_rank = (
            platform_rank(owner.owner_platform_role, is_omniadmin(owner.owner_email))
            if owner is not None
            else PlatformRank.USER
        )
        membership = next(
            (record for record in repository.get_collaborations(target_user_id) if record.app_id == app_id),
            None,
        )
        current_role = membership.role if membership is not None else None
        actor_app_roles = repository.get_actor_app_roles(actor_user_id, [app_id])
        flags = app_policy_flags(
            AppPolicyContext(
                actor_rank=platform_rank(actor.platform_role, is_omniadmin(actor.email)),
                actor_app_role=actor_app_roles.get(app_id),
                owner_rank=owner_rank,
                target_rank=platform_rank(target.platform_role, is_omniadmin(target.email)),
                membership_role=current_role,
                membership_granted_at=membership.role_granted_at if membership is not None else None,
                now=datetime.now(),
            )
        )
        revoking = new_role is None or current_role is CollaborationRole.ADMINISTRATOR
        return flags.can_revoke if revoking else flags.can_grant

    def set_blocked(
        self,
        app_id: int,
        blocked: bool,
        *,
        actor_user_id: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> Optional[App]:
        """Block/unblock app access and disable/restore its API keys atomically.

        Blocking stores who, when and why (``reason`` is shown to the app's owner and members);
        unblocking clears them. With an ``actor_user_id`` the change goes to the admin action
        history in the same commit. Blocking an already blocked app changes nothing.
        """
        app = self.app_repository.get_by_id(app_id)
        if app is None:
            return None
        if app.is_admin_blocked == blocked:
            return app

        try:
            api_keys = self.api_key_repository.get_by_app_id(self.db, app_id)
            _set_api_keys_blocked(api_keys, blocked)

            app.is_admin_blocked = blocked
            app.blocked_by_user_id = actor_user_id if blocked else None
            app.blocked_at = datetime.now(timezone.utc) if blocked else None
            app.block_reason = reason if blocked else None
            if actor_user_id is not None:
                record_admin_action(
                    self.db,
                    APP_BLOCK if blocked else APP_UNBLOCK,
                    actor=user_ref(self.db, actor_user_id),
                    related=user_ref(self.db, app.owner_id),
                    app=AppRef(app_id=app.app_id, name=app.name),
                    details={"reason": reason} if blocked and reason else None,
                )
            self.db.add(app)
            self.db.commit()
            self.db.refresh(app)
        except Exception:
            self.db.rollback()
            discard_pending_admin_actions(self.db)
            logger.exception("Failed to change admin block status for app %s", app_id)
            raise

        logger.info("Admin %s app %s", "blocked" if blocked else "unblocked", app_id)
        return app

    def delete_app(self, app_id: int) -> Optional[bool]:
        """Block an app before invoking the existing cascade-delete workflow."""
        app = self.app_repository.get_by_id(app_id)
        if app is None:
            return None

        self.set_blocked(app_id, True)

        from services.app_service import AppService

        return AppService(self.db).delete_app(app_id)
