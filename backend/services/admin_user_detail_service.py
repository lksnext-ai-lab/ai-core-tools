"""Business logic for retrieving the internal admin user detail view."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from models.app_collaborator import CollaborationRole
from models.user import User
from repositories.admin_user_detail_repository import (
    AdminUserDetailRepository,
    APIKeyDetailRecord,
    CollaborationDetailRecord,
    OwnedAppDetailRecord,
)
from repositories.usage_record_repository import UsageRecordRepository
from services.admin_user_policy import (
    AppPolicyContext,
    AppPolicyFlags,
    PlatformRank,
    UserPolicyFlags,
    app_policy_flags,
    platform_rank,
    user_policy_flags,
)
from utils.config import is_omniadmin


@dataclass
class AdminUserDetailData:
    """Selected ORM data and policy flags used to construct the admin detail response."""

    user: User
    owned_apps: List[OwnedAppDetailRecord]
    collaborations: List[CollaborationDetailRecord]
    api_keys: List[APIKeyDetailRecord]
    call_count: int
    billing_period_start: date
    is_omniadmin: bool
    user_flags: UserPolicyFlags
    owned_app_flags: Dict[int, AppPolicyFlags] = field(default_factory=dict)
    collaboration_flags: Dict[int, AppPolicyFlags] = field(default_factory=dict)
    grantable_app_ids: List[int] = field(default_factory=list)
    # Keyed by API key id; an API key is managed like its app is blocked (``can_block``).
    api_key_flags: Dict[int, bool] = field(default_factory=dict)


class AdminUserDetailService:
    """Orchestrate the targeted data reads for an admin user detail request."""

    @staticmethod
    def get_manageable_user(
        db: Session,
        user_id: int,
        actor_user_id: int,
    ) -> Optional[User]:
        """Return a target user unless the action targets the actor or an omniadmin."""
        user = AdminUserDetailRepository(db).get_user(user_id)
        if user is None:
            return None
        if user.user_id == actor_user_id:
            raise ValueError("Administrators cannot change their own account through this screen.")
        if is_omniadmin(user.email):
            raise ValueError("Omniadmin accounts cannot be changed through this screen.")
        return user

    @staticmethod
    def get_user_flags(
        db: Session,
        user_id: int,
        actor_user_id: int,
    ) -> Optional[UserPolicyFlags]:
        """Return user-level policy flags for the actor, or ``None`` if the target does not exist."""
        repository = AdminUserDetailRepository(db)
        user = repository.get_user(user_id)
        if user is None:
            return None
        actor = repository.get_user(actor_user_id)
        actor_rank = (
            platform_rank(actor.platform_role, is_omniadmin(actor.email))
            if actor is not None
            else PlatformRank.USER
        )
        return user_policy_flags(
            actor_id=actor_user_id,
            actor_rank=actor_rank,
            target_id=user.user_id,
            target_rank=platform_rank(user.platform_role, is_omniadmin(user.email)),
            platform_role_changed_at=user.platform_role_changed_at,
            now=datetime.now(),
        )

    @staticmethod
    def get_user_detail(
        db: Session,
        user_id: int,
        actor_user_id: int,
    ) -> Optional[AdminUserDetailData]:
        """Return details for one user, or ``None`` if that user does not exist.

        Usage represents system LLM calls recorded for the user in the current
        calendar billing period; it does not include app-wide or execution metrics.
        Policy flags follow docs/guides/permissions-matrix.md for the given actor.
        """
        repository = AdminUserDetailRepository(db)
        user = repository.get_user(user_id)
        if user is None:
            return None

        actor = repository.get_user(actor_user_id)
        now = datetime.now()
        actor_rank = (
            platform_rank(actor.platform_role, is_omniadmin(actor.email))
            if actor is not None
            else PlatformRank.USER
        )
        target_rank = platform_rank(user.platform_role, is_omniadmin(user.email))

        owned_apps = repository.get_owned_apps(user_id)
        collaborations = repository.get_collaborations(user_id)
        all_app_ids = [app_id for app_id, _ in repository.get_apps()]
        actor_app_roles = repository.get_actor_app_roles(actor_user_id, all_app_ids)
        owners = repository.get_app_owners(all_app_ids)

        def flags_for(
            app_id: int,
            membership_role: Optional[CollaborationRole],
            membership_granted_at: Optional[datetime],
        ) -> AppPolicyFlags:
            owner = owners.get(app_id)
            owner_rank = (
                platform_rank(owner.owner_platform_role, is_omniadmin(owner.owner_email))
                if owner is not None
                else PlatformRank.USER
            )
            return app_policy_flags(
                AppPolicyContext(
                    actor_rank=actor_rank,
                    actor_app_role=actor_app_roles.get(app_id),
                    owner_rank=owner_rank,
                    target_rank=target_rank,
                    membership_role=membership_role,
                    membership_granted_at=membership_granted_at,
                    now=now,
                )
            )

        owned_app_flags = {
            app.app_id: flags_for(app.app_id, None, None) for app in owned_apps
        }
        collaboration_flags = {
            c.app_id: flags_for(c.app_id, c.role, c.role_granted_at) for c in collaborations
        }
        member_app_ids = set(owned_app_flags) | set(collaboration_flags)
        grantable_app_ids = [
            app_id
            for app_id in all_app_ids
            if app_id not in member_app_ids and flags_for(app_id, None, None).can_grant
        ]

        api_keys = repository.get_api_keys(user_id)
        api_key_flags = {
            key.key_id: flags_for(key.app_id, None, None).can_block for key in api_keys
        }

        usage = UsageRecordRepository(db).get_current(user_id)
        current_period_start = date.today().replace(day=1)

        return AdminUserDetailData(
            user=user,
            owned_apps=owned_apps,
            collaborations=collaborations,
            api_keys=api_keys,
            call_count=usage.call_count if usage is not None else 0,
            billing_period_start=(
                usage.billing_period_start if usage is not None else current_period_start
            ),
            is_omniadmin=is_omniadmin(user.email),
            user_flags=user_policy_flags(
                actor_id=actor_user_id,
                actor_rank=actor_rank,
                target_id=user.user_id,
                target_rank=target_rank,
                platform_role_changed_at=user.platform_role_changed_at,
                now=now,
            ),
            owned_app_flags=owned_app_flags,
            collaboration_flags=collaboration_flags,
            grantable_app_ids=grantable_app_ids,
            api_key_flags=api_key_flags,
        )

    @staticmethod
    def get_apps(db: Session) -> List[Tuple[int, Optional[str]]]:
        return AdminUserDetailRepository(db).get_apps()
