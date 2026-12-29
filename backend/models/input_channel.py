"""Input channels: an external messaging channel (e.g. a bot) bound to one Agent of an App.

``provider_key`` is a plain string validated against the connector registry in the service
layer; the schema never names a provider. ``credentials`` holds secrets stored as plain JSON:
they are never logged or returned, are write-only through the API (masked on read), and
encryption at rest is a cross-cutting follow-up (spec D-4). ``public_config`` holds the
non-secret provider settings.
"""

from db.database import Base
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

REPLY_LANGUAGES = ("en", "es", "eu")


class InputChannel(Base):
    __tablename__ = "input_channel"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_input_channel_public_id"),
        UniqueConstraint("app_id", "name", name="uq_input_channel_app_name"),
        CheckConstraint(
            "reply_language IN ('en','es','eu')", name="ck_input_channel_reply_language"
        ),
        Index("ix_input_channel_agent_id", "agent_id"),
        # One channel per external identity, platform-wide (NULL identities never collide).
        Index(
            "uq_input_channel_provider_identity",
            "provider_key",
            "provider_identity",
            unique=True,
            postgresql_where=text("provider_identity IS NOT NULL"),
        ),
    )

    id = Column(Integer, primary_key=True)
    public_id = Column(String(36), nullable=False)
    app_id = Column(
        Integer, ForeignKey("App.app_id", ondelete="CASCADE"), nullable=False
    )
    agent_id = Column(
        Integer, ForeignKey("Agent.agent_id", ondelete="CASCADE"), nullable=False
    )
    provider_key = Column(String(64), nullable=False)
    provider_identity = Column(String(255), nullable=True)
    name = Column(String(255), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    reply_language = Column(
        String(8), nullable=False, default="en", server_default="en"
    )
    public_config = Column(JSON(none_as_null=True), nullable=False)
    credentials = Column(JSON(none_as_null=True), nullable=True)
    created_by = Column(
        Integer, ForeignKey("User.user_id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=text("clock_timestamp()"),
    )
    last_event_at = Column(DateTime(timezone=True), nullable=True)
    last_reply_at = Column(DateTime(timezone=True), nullable=True)
    last_error_code = Column(String(64), nullable=True)
    last_error_at = Column(DateTime(timezone=True), nullable=True)
    # Billing warning for the owner (the channel agent's usage is charged to the App).
    warning_code = Column(String(64), nullable=True)

    # Read-only navigation (eager-loaded by ``get_by_public_id``); deletes cascade in the database.
    agent = relationship("Agent", foreign_keys=[agent_id], viewonly=True)
    app = relationship("App", foreign_keys=[app_id], viewonly=True)
    threads = relationship(
        "InputChannelThread",
        back_populates="channel",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    links = relationship(
        "InputChannelConversationLink",
        back_populates="channel",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    events = relationship(
        "InputChannelEvent",
        back_populates="channel",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
