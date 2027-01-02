"""Administrative app blocking (``App.is_admin_blocked``) shared by every surface that runs or lists agents.

Routes gate blocked apps through ``resolve_user_app_role``, API-key validation, MCP auth and A2A
visibility. These helpers cover the paths that do not resolve the app that way: the marketplace
(catalog, detail, conversations, chat, files), scheduled-task runs and the agent execution core.
"""

from fastapi import HTTPException, status
from models.app import App
from sqlalchemy import exists
from sqlalchemy.orm import Session, aliased

APP_ADMIN_BLOCKED_CODE = "APP_ADMIN_BLOCKED"
APP_ADMIN_BLOCKED_MESSAGE = (
    "This app has been blocked by an administrator. "
    "Please contact the administrator for more information."
)


class AppAdminBlockedError(HTTPException):
    """403 raised when an agent of an administratively blocked app is asked to run."""

    code = APP_ADMIN_BLOCKED_CODE

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": APP_ADMIN_BLOCKED_CODE, "message": APP_ADMIN_BLOCKED_MESSAGE},
        )


def app_not_blocked_clause(app_id_column):
    """SQL filter: the app referenced by ``app_id_column`` is not blocked. Needs no join on ``App``.

    The subquery uses its own alias of ``App`` so it stays valid when the outer query already
    selects or joins ``App`` (auto-correlation would otherwise leave the EXISTS without a FROM).
    """
    blocked_app = aliased(App)
    return ~exists().where(blocked_app.app_id == app_id_column, blocked_app.is_admin_blocked.is_(True))


def is_app_blocked(db: Session, app_id: int) -> bool:
    """Read the current block flag from the database (never a possibly stale ORM attribute)."""
    return db.query(App.is_admin_blocked).filter(App.app_id == app_id).scalar() is True


def ensure_app_not_blocked(db: Session, app_id: int) -> None:
    """Raise ``AppAdminBlockedError`` when the app is blocked."""
    if is_app_blocked(db, app_id):
        raise AppAdminBlockedError()
