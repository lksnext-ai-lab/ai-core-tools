"""Admin action history: who did what, to whom, on which app.

A record is attached to the request's session with :func:`record_admin_action` *before* the action
runs, and is written by that session's next ``commit()`` — the action's own commit — so it is saved
together with the change and never without it. When the action fails or changes nothing, nothing is
committed and the record is dropped with the session. Actions that commit several times (deleting a
user or an app) use :func:`write_admin_action` after they succeed instead.

Emails and the app name are copied when the record is made, so the history stays readable after the
people or the app are deleted.
"""

from dataclasses import dataclass
from typing import Any

from models.admin_action_log import AdminActionLog
from models.app import App
from models.user import User
from repositories.admin_action_log_repository import AdminActionLogRepository
from sqlalchemy import event
from sqlalchemy.orm import Session
from utils.logger import get_logger

logger = get_logger(__name__)

_PENDING_KEY = "admin_action_log_pending"

# Action names stored in admin_action_log.action (the frontend translates each one).
APP_BLOCK = "app.block"
APP_UNBLOCK = "app.unblock"
APP_DELETE = "app.delete"
APP_TRANSFER = "app.transfer"
APP_OWNERSHIP_OFFER = "app.ownership_offer"
APP_OWNERSHIP_OFFER_CANCEL = "app.ownership_offer_cancel"
APP_OWNERSHIP_ACCEPT = "app.ownership_accept"
APP_OWNERSHIP_DECLINE = "app.ownership_decline"
APP_ACCESS_GRANT = "app_access.grant"
APP_ACCESS_CHANGE = "app_access.change"
APP_ACCESS_REMOVE = "app_access.remove"
API_KEY_ENABLE = "api_key.enable"
API_KEY_DISABLE = "api_key.disable"
USER_ACTIVATE = "user.activate"
USER_DEACTIVATE = "user.deactivate"
USER_DELETE = "user.delete"
USER_PLATFORM_ROLE = "user.platform_role"
USER_MARKETPLACE_QUOTA_RESET = "user.marketplace_quota_reset"
USER_CREATE_LOCAL = "user.create_local"
USER_SET_PASSWORD = "user.set_password"
USER_RESET_LINK = "user.reset_link"
USER_REVOKE_SESSIONS = "user.revoke_sessions"


@dataclass(frozen=True)
class UserRef:
    user_id: int | None
    email: str | None


@dataclass(frozen=True)
class AppRef:
    app_id: int | None
    name: str | None


def user_ref(db: Session, user_id: int | None) -> UserRef | None:
    """Snapshot of a user for a record; ``None`` when ``user_id`` is ``None``."""
    if user_id is None:
        return None
    user = db.get(User, user_id)
    return UserRef(user_id=user_id, email=user.email if user else None)


def app_ref(db: Session, app_id: int | None) -> AppRef | None:
    """Snapshot of an app for a record; ``None`` when ``app_id`` is ``None``."""
    if app_id is None:
        return None
    app = db.get(App, app_id)
    return AppRef(app_id=app_id, name=app.name if app else None)


def _build(
    action: str,
    actor: UserRef | None,
    target: UserRef | None,
    related: UserRef | None,
    app: AppRef | None,
    details: dict[str, Any] | None,
) -> AdminActionLog:
    return AdminActionLog(
        action=action,
        actor_user_id=actor.user_id if actor else None,
        actor_email=actor.email if actor else None,
        target_user_id=target.user_id if target else None,
        target_email=target.email if target else None,
        related_user_id=related.user_id if related else None,
        related_email=related.email if related else None,
        app_id=app.app_id if app else None,
        app_name=app.name if app else None,
        details=details or None,
    )


def record_admin_action(
    db: Session,
    action: str,
    *,
    actor: UserRef | None,
    target: UserRef | None = None,
    related: UserRef | None = None,
    app: AppRef | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Attach a record to ``db``; the session's next commit writes it (see the module docstring)."""
    db.info.setdefault(_PENDING_KEY, []).append(_build(action, actor, target, related, app, details))


def write_admin_action(
    db: Session,
    action: str,
    *,
    actor: UserRef | None,
    target: UserRef | None = None,
    related: UserRef | None = None,
    app: AppRef | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Write a record now, for an action that already succeeded. Best effort: never raises."""
    try:
        db.add(_build(action, actor, target, related, app, details))
        db.commit()
    except Exception:
        db.rollback()
        # The action name is not logged: CodeQL treats names such as "user.set_password" as secrets.
        logger.exception("admin_action_log: failed to write a record")


def discard_pending_admin_actions(db: Session) -> None:
    """Drop records attached to ``db`` that no commit has written yet."""
    db.info.pop(_PENDING_KEY, None)


@event.listens_for(Session, "before_commit")
def _write_pending_admin_actions(session: Session) -> None:
    # Kept until a commit succeeds: a commit that fails and is retried (rollback, then commit
    # again) still writes them.
    pending = session.info.get(_PENDING_KEY)
    if pending:
        session.add_all(pending)


@event.listens_for(Session, "after_commit")
def _forget_written_admin_actions(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)


class AdminActionLogService:
    """Read side of the history, for the admin user detail page."""

    @staticmethod
    def list_for_user(db: Session, user_id: int, *, limit: int, offset: int) -> tuple[list[AdminActionLog], int]:
        repository = AdminActionLogRepository(db)
        return repository.list_for_user(user_id, limit=limit, offset=offset), repository.count_for_user(user_id)
