from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Boolean
from sqlalchemy.orm import relationship
from datetime import datetime
from db.database import Base
from utils.security import hash_api_key

KEY_PREFIX_LENGTH = 8

class APIKey(Base):
    '''API Key model for App authentication'''
    __tablename__ = 'APIKey'
    
    key_id = Column(Integer, primary_key=True)
    key_hash = Column(String(64), unique=True, nullable=False)  # SHA-256 of the key; the key itself is never stored
    key_prefix = Column(String(KEY_PREFIX_LENGTH), nullable=False)  # First characters, to recognise the key in the UI
    name = Column(String(255), nullable=False)  # A friendly name for the key
    app_id = Column(Integer, ForeignKey('App.app_id'), nullable=False)
    user_id = Column(Integer, ForeignKey('User.user_id'), nullable=False)  # Owner of the key
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_used_at = Column(DateTime)
    is_active = Column(Boolean, default=True, nullable=False)
    disabled_by_app = Column(Boolean, default=False, nullable=False, server_default='false')
    
    # Relationships
    app = relationship("App", back_populates="api_keys")
    user = relationship("User", back_populates="api_keys")

    def set_key(self, raw_key: str) -> None:
        """Store the digest and the visible prefix of `raw_key`."""
        self.key_hash = hash_api_key(raw_key)
        self.key_prefix = raw_key[:KEY_PREFIX_LENGTH]

    @property
    def key_preview(self) -> str:
        return f"{self.key_prefix}..."
