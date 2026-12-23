from sqlalchemy import Column, Integer, String, ForeignKey, DateTime, Enum, Boolean, Index, text
from sqlalchemy.orm import relationship
from db.database import Base
from datetime import datetime
import enum

class CollaborationRole(enum.Enum):
    OWNER = "owner"
    ADMINISTRATOR = "administrator"
    EDITOR = "editor"
    VIEWER = "viewer"
    USER = "user"


class CollaborationStatus(enum.Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"

class AppCollaborator(Base):
    __tablename__ = 'AppCollaborator'
    __table_args__ = (
        Index(
            'uq_app_collaborator_app_user_membership',
            'app_id',
            'user_id',
            unique=True,
            postgresql_where=text("role <> 'OWNER'"),
        ),
        Index(
            'uq_app_collaborator_app_user_pending_owner_offer',
            'app_id',
            'user_id',
            unique=True,
            postgresql_where=text("role = 'OWNER' AND status = 'PENDING'"),
        ),
    )
    
    id = Column(Integer, primary_key=True)
    app_id = Column(Integer, ForeignKey('App.app_id'), nullable=False)
    user_id = Column(Integer, ForeignKey('User.user_id'), nullable=False)
    role = Column(Enum(CollaborationRole), nullable=False, default=CollaborationRole.EDITOR)
    invited_by = Column(Integer, ForeignKey('User.user_id', ondelete='SET NULL'), nullable=True)
    invited_at = Column(DateTime, default=datetime.now, nullable=False)
    accepted_at = Column(DateTime, nullable=True)
    role_granted_at = Column(DateTime, nullable=True)
    status = Column(Enum(CollaborationStatus), nullable=False, default=CollaborationStatus.PENDING)
    is_frozen = Column(Boolean, default=False, nullable=False)
    
    app = relationship('App', back_populates='collaborators')
    user = relationship('User', foreign_keys=[user_id], back_populates='app_collaborations')
    inviter = relationship('User', foreign_keys=[invited_by])
    
    def __repr__(self):
        return f"<AppCollaborator(app_id={self.app_id}, user_id={self.user_id}, role={self.role}, status={self.status})>" 