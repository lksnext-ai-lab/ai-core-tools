"""ORM queries for the internal admin user detail view."""

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from models.api_key import APIKey
from models.app import App
from models.app_collaborator import AppCollaborator, CollaborationRole, CollaborationStatus
from models.user import User


@dataclass
class OwnedAppDetailRecord:
    """Whitelisted owned-app metadata for a user detail response."""

    app_id: int
    name: Optional[str]
    is_frozen: bool
    is_admin_blocked: bool
    blocked_at: Optional[datetime] = None
    block_reason: Optional[str] = None


@dataclass
class CollaborationDetailRecord:
    """Whitelisted collaboration and associated app metadata."""

    collaboration_id: int
    app_id: int
    app_name: Optional[str]
    role: CollaborationRole
    status: CollaborationStatus
    invited_at: datetime
    accepted_at: Optional[datetime]
    is_frozen: bool
    app_is_admin_blocked: bool
    role_granted_at: Optional[datetime]


@dataclass
class AppOwnerRecord:
    """Owner identity needed to rank an app's owner for policy decisions."""

    app_id: int
    owner_id: int
    owner_email: Optional[str]
    owner_platform_role: Optional[str]


@dataclass
class APIKeyDetailRecord:
    """Whitelisted API-key metadata; credential material is never selected."""

    key_id: int
    name: str
    app_id: int
    app_name: Optional[str]
    is_active: bool
    app_is_admin_blocked: bool
    created_at: datetime
    last_used_at: Optional[datetime]


class AdminUserDetailRepository:
    """Fetch a user's detail records without loading unrelated relationships."""

    def __init__(self, db: Session):
        self.db = db

    def get_apps(self) -> List[Tuple[int, Optional[str]]]:
        """Return app IDs and names for the admin access-management selector."""
        return list(
            self.db.execute(
                select(App.app_id, App.name).order_by(App.app_id)
            ).all()
        )

    def get_user(self, user_id: int) -> Optional[User]:
        """Return a user by ID, or ``None`` if it does not exist."""
        return self.db.execute(
            select(User).where(User.user_id == user_id)
        ).scalar_one_or_none()

    def get_owned_apps(self, user_id: int) -> List[OwnedAppDetailRecord]:
        """Return apps owned by the requested user."""
        rows = self.db.execute(
            select(App.app_id, App.name, App.is_frozen, App.is_admin_blocked, App.blocked_at, App.block_reason)
            .where(App.owner_id == user_id)
            .order_by(App.app_id)
        ).all()
        return [OwnedAppDetailRecord(*row) for row in rows]

    def get_collaborations(self, user_id: int) -> List[CollaborationDetailRecord]:
        """Return the requested user's collaboration rows and their app metadata."""
        rows = self.db.execute(
            select(
                AppCollaborator.id,
                AppCollaborator.app_id,
                App.name,
                AppCollaborator.role,
                AppCollaborator.status,
                AppCollaborator.invited_at,
                AppCollaborator.accepted_at,
                AppCollaborator.is_frozen,
                App.is_admin_blocked,
                AppCollaborator.role_granted_at,
            )
            .join(App, App.app_id == AppCollaborator.app_id)
            .where(AppCollaborator.user_id == user_id)
            .order_by(AppCollaborator.app_id)
        ).all()
        return [CollaborationDetailRecord(*row) for row in rows]

    def get_actor_app_roles(
        self, actor_user_id: int, app_ids: Iterable[int]
    ) -> Dict[int, CollaborationRole]:
        """Return the actor's effective role per app: OWNER for owned apps, otherwise the accepted collaboration role."""
        app_id_list = list(app_ids)
        if not app_id_list:
            return {}
        owned_ids = self.db.execute(
            select(App.app_id).where(
                App.owner_id == actor_user_id, App.app_id.in_(app_id_list)
            )
        ).scalars().all()
        accepted = self.db.execute(
            select(AppCollaborator.app_id, AppCollaborator.role).where(
                AppCollaborator.user_id == actor_user_id,
                AppCollaborator.status == CollaborationStatus.ACCEPTED,
                AppCollaborator.app_id.in_(app_id_list),
            )
        ).all()
        roles: Dict[int, CollaborationRole] = {app_id: role for app_id, role in accepted}
        roles.update({app_id: CollaborationRole.OWNER for app_id in owned_ids})
        return roles

    def get_app_owners(self, app_ids: Iterable[int]) -> Dict[int, AppOwnerRecord]:
        """Return the owner identity for each requested app."""
        app_id_list = list(app_ids)
        if not app_id_list:
            return {}
        rows = self.db.execute(
            select(App.app_id, App.owner_id, User.email, User.platform_role)
            .join(User, User.user_id == App.owner_id)
            .where(App.app_id.in_(app_id_list))
        ).all()
        return {row.app_id: AppOwnerRecord(*row) for row in rows}

    def get_api_keys(self, user_id: int) -> List[APIKeyDetailRecord]:
        """Return the requested user's API key rows and their app metadata."""
        rows = self.db.execute(
            select(
                APIKey.key_id,
                APIKey.name,
                APIKey.app_id,
                App.name,
                APIKey.is_active,
                App.is_admin_blocked,
                APIKey.created_at,
                APIKey.last_used_at,
            )
            .join(App, App.app_id == APIKey.app_id)
            .where(APIKey.user_id == user_id)
            .order_by(APIKey.key_id)
        ).all()
        return [APIKeyDetailRecord(*row) for row in rows]
