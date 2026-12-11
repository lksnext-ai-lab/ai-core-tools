"""Runtime tables of input channels: per-conversation threads, conversation links and events.

External conversation/event ids are stored only as SHA-256 hashes (data minimisation).
``input_channel_event`` payload columns (``pending_text``, ``pending_reply``, ``reply_ref``) live
only while the event is non-terminal; the privacy CHECK makes the database refuse a terminal row
that still carries them.
"""

from db.database import Base
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

EVENT_ACTIONS = ("run_agent", "notice")
EVENT_STATUSES = (
    "queued",
    "running",
    "replying",
    "replied",
    "failed",
    "unknown",
    "discarded",
    "cancelled",
)
EVENT_TERMINAL_STATUSES = ("replied", "failed", "unknown", "discarded", "cancelled")
# Exactly the predicate of the partial index ``ix_input_channel_event_open_received``: queries over open events
# must filter with ``status IN OPEN`` (``NOT IN terminal`` cannot use that index).
EVENT_OPEN_STATUSES = ("queued", "running", "replying")

STATUS_QUEUED, STATUS_RUNNING, STATUS_REPLYING = EVENT_OPEN_STATUSES
STATUS_REPLIED, STATUS_FAILED, STATUS_UNKNOWN, STATUS_DISCARDED, STATUS_CANCELLED = EVENT_TERMINAL_STATUSES
ACTION_RUN_AGENT, ACTION_NOTICE = EVENT_ACTIONS

# AD-9 transition table (data only; services and the repository's CAS both read it). ``running -> running`` and
# ``replying -> replying`` are the self-transitions of a recovered execution.
EVENT_TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_QUEUED: frozenset({STATUS_RUNNING, STATUS_REPLYING, STATUS_CANCELLED, STATUS_FAILED}),
    STATUS_RUNNING: frozenset({STATUS_RUNNING, STATUS_REPLYING, STATUS_FAILED, STATUS_UNKNOWN, STATUS_CANCELLED}),
    STATUS_REPLYING: frozenset(
        {STATUS_REPLYING, STATUS_REPLIED, STATUS_FAILED, STATUS_UNKNOWN, STATUS_CANCELLED, STATUS_DISCARDED}
    ),
    **{status: frozenset() for status in EVENT_TERMINAL_STATUSES},
}


def _in_list(column: str, values: tuple) -> str:
    return f"{column} IN ({','.join(repr(v) for v in values)})"


class InputChannelThread(Base):
    """One row per external conversation: ingest lock point and queue partition key."""

    __tablename__ = "input_channel_thread"
    __table_args__ = (
        UniqueConstraint(
            "input_channel_id",
            "conversation_key_hash",
            name="uq_input_channel_thread_key",
        ),
    )

    id = Column(Integer, primary_key=True)
    input_channel_id = Column(
        Integer, ForeignKey("input_channel.id", ondelete="CASCADE"), nullable=False
    )
    conversation_key_hash = Column(String(64), nullable=False)
    last_notice_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    channel = relationship("InputChannel", back_populates="threads")
    events = relationship(
        "InputChannelEvent",
        back_populates="thread",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class InputChannelConversationLink(Base):
    """Maps (channel, agent, external conversation hash) to the Mattin ``Conversation``."""

    __tablename__ = "input_channel_conversation_link"
    __table_args__ = (
        UniqueConstraint(
            "input_channel_id",
            "agent_id",
            "conversation_key_hash",
            name="uq_input_channel_link_key",
        ),
        # One link per Conversation.
        Index("uq_input_channel_link_conversation_id", "conversation_id", unique=True),
        Index("ix_input_channel_link_agent_id", "agent_id"),
    )

    id = Column(Integer, primary_key=True)
    input_channel_id = Column(
        Integer, ForeignKey("input_channel.id", ondelete="CASCADE"), nullable=False
    )
    agent_id = Column(
        Integer, ForeignKey("Agent.agent_id", ondelete="CASCADE"), nullable=False
    )
    conversation_key_hash = Column(String(64), nullable=False)
    conversation_id = Column(
        Integer,
        ForeignKey("Conversation.conversation_id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_used_at = Column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    channel = relationship("InputChannel", back_populates="links")


class InputChannelEvent(Base):
    """One inbound message (or system notice): dedupe key, state machine and transient payload."""

    __tablename__ = "input_channel_event"
    __table_args__ = (
        UniqueConstraint(
            "input_channel_id", "event_key_hash", name="uq_input_channel_event_key"
        ),
        CheckConstraint(
            _in_list("action", EVENT_ACTIONS), name="ck_input_channel_event_action"
        ),
        CheckConstraint(
            _in_list("status", EVENT_STATUSES), name="ck_input_channel_event_status"
        ),
        CheckConstraint(
            f"NOT ({_in_list('status', EVENT_TERMINAL_STATUSES)}) OR "
            "(pending_text IS NULL AND pending_reply IS NULL AND reply_ref IS NULL)",
            name="ck_input_channel_event_terminal_no_payload",
        ),
        # A terminal event must carry finished_at (the purge of finished events keys on it).
        CheckConstraint(
            f"NOT ({_in_list('status', EVENT_TERMINAL_STATUSES)}) OR finished_at IS NOT NULL",
            name="ck_input_channel_event_terminal_finished",
        ),
        Index("ix_input_channel_event_thread_status", "thread_id", "status"),
        # Stuck-event sweep over non-terminal events, oldest first.
        Index(
            "ix_input_channel_event_open_received",
            "received_at",
            postgresql_where=text(_in_list("status", EVENT_OPEN_STATUSES)),
        ),
        # Retention purge of finished events.
        Index(
            "ix_input_channel_event_finished",
            "finished_at",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    input_channel_id = Column(
        Integer, ForeignKey("input_channel.id", ondelete="CASCADE"), nullable=False
    )
    thread_id = Column(
        Integer,
        ForeignKey("input_channel_thread.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_key_hash = Column(String(64), nullable=False)
    action = Column(String(16), nullable=False)
    notice_key = Column(String(32), nullable=True)
    status = Column(String(16), nullable=False)
    pending_text = Column(Text, nullable=True)
    pending_reply = Column(JSON(none_as_null=True), nullable=True)
    reply_ref = Column(JSON(none_as_null=True), nullable=True)
    conversation_kind = Column(String(16), nullable=False)
    correlation_id = Column(String(16), nullable=False)
    attachments_ignored = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    input_truncated = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    error_code = Column(String(64), nullable=True)
    reply_attempts = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    received_at = Column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    enqueued_at = Column(DateTime(timezone=True), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    agent_started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    channel = relationship("InputChannel", back_populates="events")
    thread = relationship("InputChannelThread", back_populates="events")
