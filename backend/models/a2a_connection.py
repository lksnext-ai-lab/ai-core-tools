"""A2A client connections: remote A2A agents an Agent can call as tools (AD-18)."""
from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, JSON, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.orm import relationship

from db.database import Base


class A2AConnection(Base):
    __tablename__ = 'a2a_connection'
    __table_args__ = (
        UniqueConstraint('app_id', 'name', name='uq_a2a_connection_app_name'),
        UniqueConstraint('app_id', 'tool_name', name='uq_a2a_connection_app_tool_name'),
        CheckConstraint(
            "last_verification_status IN ('ok','error')", name='ck_a2a_connection_verification_status'
        ),
    )

    id = Column(Integer, primary_key=True)
    app_id = Column(Integer, ForeignKey('App.app_id', ondelete='CASCADE'), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    tool_name = Column(String(64), nullable=False)
    card_url = Column(String(2048), nullable=False)
    card_final_url = Column(String(2048))
    auth_config = Column(JSON, nullable=False, default=lambda: {"scheme": "none"},
                         server_default=text('\'{"scheme":"none"}\''))
    card_snapshot = Column(JSON, nullable=True)
    card_fetched_at = Column(DateTime(timezone=True))
    rpc_url = Column(String(2048))
    rpc_binding = Column(String(32))
    rpc_protocol_version = Column(String(16))
    rpc_tenant = Column(String(255))
    selected_skill_ids = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    description_override = Column(Text)
    send_files_enabled = Column(Boolean, nullable=False, default=False, server_default=text('false'))
    last_verified_at = Column(DateTime(timezone=True))
    last_verification_status = Column(String(16), nullable=True)
    last_verification_error = Column(String(255))
    create_date = Column(DateTime(timezone=True), server_default=text('now()'))
    update_date = Column(DateTime(timezone=True), server_default=text('now()'), onupdate=text('clock_timestamp()'))

    app = relationship('App', back_populates='a2a_connections')
    agent_associations = relationship(
        'AgentA2AConnection', back_populates='connection',
        cascade='all, delete-orphan', passive_deletes=True,
    )


class AgentA2AConnection(Base):
    __tablename__ = 'agent_a2a_connection'
    __table_args__ = (Index('ix_agent_a2a_connection_connection_id', 'connection_id'),)

    agent_id = Column(Integer, ForeignKey('Agent.agent_id', ondelete='CASCADE'), primary_key=True)
    connection_id = Column(Integer, ForeignKey('a2a_connection.id', ondelete='CASCADE'), primary_key=True)

    agent = relationship('Agent', foreign_keys=[agent_id], back_populates='a2a_associations')
    connection = relationship('A2AConnection', foreign_keys=[connection_id], back_populates='agent_associations')


class A2AConnectionContext(Base):
    """Remote context/task ids per (conversation, connection) so a conversation continues the remote one."""
    __tablename__ = 'a2a_connection_context'
    __table_args__ = (Index('ix_a2a_connection_context_connection_id', 'connection_id'),)

    conversation_id = Column(
        Integer, ForeignKey('Conversation.conversation_id', ondelete='CASCADE'), primary_key=True
    )
    connection_id = Column(Integer, ForeignKey('a2a_connection.id', ondelete='CASCADE'), primary_key=True)
    remote_context_id = Column(String(255), nullable=False)
    pending_task_id = Column(String(255), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        server_default=text('now()'), onupdate=text('now()'))
