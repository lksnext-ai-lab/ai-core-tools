from models.admin_action_log import AdminActionLog
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session


class AdminActionLogRepository:
    """Data access for the admin action history (``admin_action_log``)."""

    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _involving_user(user_id: int):
        return or_(
            AdminActionLog.actor_user_id == user_id,
            AdminActionLog.target_user_id == user_id,
            AdminActionLog.related_user_id == user_id,
        )

    def list_for_user(self, user_id: int, *, limit: int, offset: int) -> list[AdminActionLog]:
        """Actions done by, to, or involving the user, newest first."""
        return list(
            self.db.execute(
                select(AdminActionLog)
                .where(self._involving_user(user_id))
                .order_by(AdminActionLog.created_at.desc(), AdminActionLog.id.desc())
                .limit(limit)
                .offset(offset)
            ).scalars()
        )

    def count_for_user(self, user_id: int) -> int:
        return self.db.execute(
            select(func.count()).select_from(AdminActionLog).where(self._involving_user(user_id))
        ).scalar_one()
