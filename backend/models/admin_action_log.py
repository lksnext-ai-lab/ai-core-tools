from datetime import UTC, datetime

from db.database import Base
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import JSON

_USER_ID = 'User.user_id'
_SET_NULL = 'SET NULL'


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AdminActionLog(Base):
    """One administrative action: who did what, to whom, on which app (migration ``admlog001``).

    Emails and the app name are copied in, so the row stays readable once the people or the app are
    deleted (their ids then become NULL by ``ON DELETE SET NULL``). No ORM relationships on purpose:
    deleting a User or an App must leave these rows to the database.

    - ``target``: the user the action is about (the new owner for a transfer).
    - ``related``: a second user involved (the previous owner for a transfer, the owner of a blocked app).
    """

    __tablename__ = 'admin_action_log'

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    action = Column(String(64), nullable=False)
    actor_user_id = Column(Integer, ForeignKey(_USER_ID, ondelete=_SET_NULL), nullable=True)
    actor_email = Column(String(255), nullable=True)
    target_user_id = Column(Integer, ForeignKey(_USER_ID, ondelete=_SET_NULL), nullable=True)
    target_email = Column(String(255), nullable=True)
    related_user_id = Column(Integer, ForeignKey(_USER_ID, ondelete=_SET_NULL), nullable=True)
    related_email = Column(String(255), nullable=True)
    app_id = Column(Integer, ForeignKey('App.app_id', ondelete=_SET_NULL), nullable=True)
    app_name = Column(String(255), nullable=True)
    details = Column(JSON().with_variant(JSONB(), 'postgresql'), nullable=True)

    __table_args__ = (
        Index('ix_admin_action_log_actor_created', 'actor_user_id', 'created_at'),
        Index('ix_admin_action_log_target_created', 'target_user_id', 'created_at'),
        Index('ix_admin_action_log_related_created', 'related_user_id', 'created_at'),
        Index('ix_admin_action_log_app_created', 'app_id', 'created_at'),
    )
