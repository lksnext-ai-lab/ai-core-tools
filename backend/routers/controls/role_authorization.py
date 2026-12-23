from enum import Enum
from typing import Optional, Set
from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session
from lks_idprovider import AuthContext

from db.database import get_db
from models.app import App
from models.app_collaborator import AppCollaborator, CollaborationRole, CollaborationStatus
from routers.internal.auth_utils import get_current_user_oauth
from utils.logger import get_logger

logger = get_logger(__name__)

class AppRole(str, Enum):
    OWNER = "owner"
    ADMINISTRATOR = "administrator"
    EDITOR = "editor"
    VIEWER = "viewer"
    USER = "user"   # Authenticated but no app affiliation
    GUEST = "guest" # Not authenticated

# Hierarchy: higher index = higher privilege
ROLE_HIERARCHY = [
    AppRole.GUEST,
    AppRole.USER,
    AppRole.VIEWER,
    AppRole.EDITOR,
    AppRole.ADMINISTRATOR,
    AppRole.OWNER,
]

def get_role_level(role: AppRole) -> int:
    return ROLE_HIERARCHY.index(role)

def _app_blocked_error(app: App) -> HTTPException:
    """The 403 an owner or member of an administratively blocked app gets."""
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "APP_ADMIN_BLOCKED",
            "message": (
                "This app has been blocked by an administrator. "
                "Please contact the administrator for more information."
            ),
            # Shown to the app's owner and members; who blocked it is kept for admins.
            "block_reason": app.block_reason,
            "blocked_at": app.blocked_at.isoformat() if app.blocked_at else None,
        },
    )

def _collaboration_app_role(role: CollaborationRole) -> AppRole:
    """Map a collaboration role to the app role it grants."""
    try:
        # Direct mapping if names match
        return AppRole(role.value)
    except ValueError:
        # Fallback or specific mapping if needed
        if role == CollaborationRole.ADMINISTRATOR:
            return AppRole.ADMINISTRATOR
        elif role == CollaborationRole.EDITOR:
            return AppRole.EDITOR
        elif role == CollaborationRole.OWNER:
            return AppRole.OWNER

        logger.warning(f"Unknown collaboration role: {role}")
        return AppRole.USER

def resolve_user_app_role(
    db: Session,
    app_id: int,
    user_id: Optional[int] = None,
) -> Optional[AppRole]:
    """
    Resolve the effective role of a user for a specific app, based solely on
    ownership/collaboration — omniadmins get no app-level bypass here; their
    elevated privileges are platform-level only (see require_admin / is_omniadmin
    usages in routers/internal/admin.py).
    Returns None if the app does not exist.
    """
    # If not authenticated (no user_id), return GUEST
    if not user_id:
        return AppRole.GUEST

    # 1. Check App existence
    app = db.query(App).filter(App.app_id == app_id).first()
    if not app:
        return None

    is_owner = app.owner_id == user_id
    collaboration = None
    if not is_owner:
        collaboration = db.query(AppCollaborator).filter(
            AppCollaborator.app_id == app_id,
            AppCollaborator.user_id == user_id,
            AppCollaborator.status == CollaborationStatus.ACCEPTED
        ).first()

    if app.is_admin_blocked:
        if is_owner or collaboration is not None:
            raise _app_blocked_error(app)
        return None

    # 2. Check Ownership
    if is_owner:
        return AppRole.OWNER

    # 3. Check Collaboration
    if collaboration:
        return _collaboration_app_role(collaboration.role)

    # 4. Authenticated but no affiliation
    return AppRole.USER

def has_min_role(user_role: AppRole, required_role: AppRole) -> bool:
    return get_role_level(user_role) >= get_role_level(required_role)

def has_any_role(user_role: AppRole, allowed_roles: Set[AppRole]) -> bool:
    return user_role in allowed_roles

class RoleChecker:
    def __init__(self, required_min_role: Optional[AppRole] = None, allowed_roles: Optional[Set[AppRole]] = None):
        self.required_min_role = required_min_role
        self.allowed_roles = allowed_roles

    def __call__(
        self,
        app_id: int,
        auth_context: AuthContext = Depends(get_current_user_oauth),
        db: Session = Depends(get_db)
    ):
        user_id = int(auth_context.identity.id) if auth_context.identity.id else None

        role = resolve_user_app_role(db, app_id, user_id)

        if role is None:
             raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="App not found")

        if self.required_min_role:
            if not has_min_role(role, self.required_min_role):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions"
                )
        
        if self.allowed_roles and not has_any_role(role, self.allowed_roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions"
            )
        
        return role

def require_min_role(role: AppRole | str):
    if isinstance(role, str):
        role = AppRole(role)
    return RoleChecker(required_min_role=role)

def require_any_role(roles: set[AppRole | str]):
    resolved_roles = set()
    for r in roles:
        if isinstance(r, str):
            resolved_roles.add(AppRole(r))
        else:
            resolved_roles.add(r)
    return RoleChecker(allowed_roles=resolved_roles)
