import enum

from sqlalchemy import (
    Column, Integer, String, Text, Boolean, ForeignKey, Table, DateTime, Float, Enum, JSON, text,
    CheckConstraint, ForeignKeyConstraint, Index,
)
from sqlalchemy.orm import relationship
from db.database import Base
from datetime import datetime
from models.middleware import AgentMiddleware


class MarketplaceVisibility(enum.Enum):
    UNPUBLISHED = "unpublished"
    PRIVATE = "private"
    PUBLIC = "public"

AGENT_ID = 'Agent.agent_id'

# Agent.kind: 'standard' for every user-visible agent; 'internal_chat' marks the single
# hidden per-App agent that backs the flexible Chat (never exposed, see ck_agent_internal_chat_unexposed).
AGENT_KIND_STANDARD = 'standard'
AGENT_KIND_INTERNAL_CHAT = 'internal_chat'

# Default temperature for agents
DEFAULT_AGENT_TEMPERATURE = 0.7

# Default memory summarize threshold (number of messages)
DEFAULT_MEMORY_SUMMARIZE_THRESHOLD = 20

# Default prompt template: passes the user message through unchanged. An empty
# template would format to an empty string and drop the user's message.
DEFAULT_PROMPT_TEMPLATE = '{question}'


class AgentSkill(Base):
    """Association table for Agent-Skill many-to-many relationship"""
    __tablename__ = 'agent_skills'
    agent_id = Column(Integer, ForeignKey(AGENT_ID), primary_key=True)
    skill_id = Column(Integer, ForeignKey('Skill.skill_id'), primary_key=True)
    description = Column(Text, nullable=True)  # Description of how this skill is used

    agent = relationship('Agent', foreign_keys=[agent_id], back_populates='skill_associations')
    skill = relationship('Skill', foreign_keys=[skill_id])


# AgentMCP.tools_mode: which tools of a linked MCP connection the agent may use.
MCP_TOOLS_MODE_ALL = 'all'
# Retired: a link must grant at least one tool. Kept only so the runtime keeps denying
# a legacy or tampered 'none' value without opening a connection.
MCP_TOOLS_MODE_NONE = 'none'
MCP_TOOLS_MODE_CUSTOM = 'custom'
MCP_TOOLS_MODE_PROFILES = 'profiles'
MCP_TOOLS_MODES = (MCP_TOOLS_MODE_ALL, MCP_TOOLS_MODE_CUSTOM)


class AgentMCP(Base):
    __tablename__ = 'agent_mcps'
    agent_id = Column(Integer, ForeignKey(AGENT_ID), primary_key=True)
    config_id = Column(Integer, ForeignKey('MCPConfig.config_id'), primary_key=True)
    description = Column(Text, nullable=True)  # Description of what this MCP is used for
    tools_mode = Column(String(16), nullable=False, default=MCP_TOOLS_MODE_ALL, server_default=MCP_TOOLS_MODE_ALL)
    # [{"server": str, "tool": str}, ...]; only read when tools_mode == 'custom'
    allowed_tools = Column(JSON, nullable=True)

    agent = relationship('Agent', foreign_keys=[agent_id], back_populates='mcp_associations')
    mcp = relationship('MCPConfig', foreign_keys=[config_id])

    __table_args__ = (
        CheckConstraint("tools_mode IN ('all','custom','profiles')", name='ck_agent_mcps_tools_mode'),
    )


class AgentMCPToolProfile(Base):
    """Explicit membership; no ORM relationship can delete or load it implicitly."""

    __tablename__ = 'agent_mcp_tool_profiles'

    agent_id = Column(Integer, primary_key=True)
    config_id = Column(Integer, primary_key=True)
    profile_id = Column(Integer, primary_key=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ['agent_id', 'config_id'], ['agent_mcps.agent_id', 'agent_mcps.config_id'],
            name='fk_agent_mcp_tool_profiles_link', ondelete='CASCADE',
        ),
        ForeignKeyConstraint(
            ['config_id', 'profile_id'], ['mcp_tool_profiles.config_id', 'mcp_tool_profiles.profile_id'],
            name='fk_agent_mcp_tool_profiles_profile', ondelete='RESTRICT',
        ),
        Index('ix_agent_mcp_tool_profiles_config_profile', 'config_id', 'profile_id'),
    )


class AgentTool(Base):
    __tablename__ = 'agent_tools'
    agent_id = Column(Integer, ForeignKey(AGENT_ID), primary_key=True)
    tool_id = Column(Integer, ForeignKey(AGENT_ID), primary_key=True)
    description = Column(Text, nullable=True)  # Description of what this tool is used for
    
    # Add relationships to both the agent and the tool
    agent = relationship('Agent', foreign_keys=[agent_id], back_populates='tool_associations')
    tool = relationship('Agent', foreign_keys=[tool_id])

class Agent(Base):
    __tablename__ = 'Agent'
    agent_id = Column(Integer, primary_key=True)
    name = Column(String(255))
    description = Column(String(1000))
    create_date = Column(DateTime, default=datetime.now)
    system_prompt = Column(Text)
    prompt_template = Column(Text, default=DEFAULT_PROMPT_TEMPLATE)
    type = Column(String(45), nullable=False, default='agent')
    status = Column(String(45))
    request_count = Column(Integer, default=0)
    last_used_date = Column(DateTime, nullable=True)
    is_tool = Column(Boolean, default=False)
    service_id = Column(Integer,
                        ForeignKey('AIService.service_id', ondelete='SET NULL'),
                        nullable=True)
    sandbox_service_id = Column(Integer,
                        ForeignKey('SandboxService.service_id', ondelete='SET NULL'),
                        nullable=True)
    silo_id = Column(Integer,
                        ForeignKey('Silo.silo_id'),
                        nullable=True)
    app_id = Column(Integer,
                        ForeignKey('App.app_id'),
                        nullable=True)

    has_memory = Column(Boolean)
    enable_code_interpreter = Column(Boolean, default=False, nullable=False, server_default='false')
    skill_router_enabled = Column(Boolean, nullable=False, server_default=text('false'), default=False)
    server_tools = Column(JSON, default=list, nullable=False, server_default='[]')

    # RAG retrieval config (step_007 / FR-7); rag_search_type values validated in schemas (step_008).
    # server_default=30 keeps existing agents on the historical retriever default; new agents get
    # k=10 / max_calls=4 from AgentService._update_normal_agent.
    rag_k = Column(Integer, default=30, nullable=False, server_default='30')
    rag_search_type = Column(String(45), default='similarity', nullable=False, server_default='similarity')
    rag_score_threshold = Column(Float, nullable=True)  # only used when rag_search_type='similarity_score_threshold'
    rag_fixed_filters = Column(JSON, nullable=True)     # list of {field, op, value} filter clauses applied on every retrieval
    exposed_chat_filters = Column(JSON, default=list, nullable=False, server_default='[]')  # list of metadata field names the designer exposes as end-user chat-time dropdown filters
    rag_max_retrieval_calls = Column(Integer, nullable=True)  # NULL = legacy unbounded behaviour

    # Memory management via LangChain SummarizationMiddleware (when has_memory=True)
    memory_max_messages = Column(Integer, default=20, nullable=False)  # SummarizationMiddleware.keep=("messages", N) — messages to preserve after summarization
    memory_max_tokens = Column(Integer, default=4000, nullable=True)  # SummarizationMiddleware.trigger=("tokens", N) — token count that triggers summarization
    memory_summarize_threshold = Column(Integer, default=DEFAULT_MEMORY_SUMMARIZE_THRESHOLD, nullable=False)  # SummarizationMiddleware.trim_tokens_to_summarize — max tokens sent to summarizer LLM
    
    output_parser_id = Column(Integer,
                        ForeignKey('OutputParser.parser_id'),
                        nullable=True)
    temperature = Column(Float, default=DEFAULT_AGENT_TEMPERATURE, nullable=False)
    is_frozen = Column(Boolean, default=False, nullable=False)

    # Media processing configuration (used by the playground media upload).
    # Configured once at agent level so uploads only require the file/URL.
    transcription_service_id = Column(
        Integer,
        ForeignKey('AIService.service_id', ondelete='SET NULL'),
        nullable=True,
    )
    video_ai_service_id = Column(
        Integer,
        ForeignKey('AIService.service_id', ondelete='SET NULL'),
        nullable=True,
    )
    # Embedding service used to vectorize media/documents into the session's
    # temp playground silo. Required at agent level (enforced by the API schema)
    # so uploads never fall back to an arbitrary/misconfigured app service.
    media_embedding_service_id = Column(
        Integer,
        ForeignKey('embedding_service.service_id', ondelete='SET NULL'),
        nullable=True,
    )
    media_forced_language = Column(String(10), nullable=True)
    media_chunk_min_duration = Column(Integer, default=30, nullable=False, server_default='30')
    media_chunk_max_duration = Column(Integer, default=120, nullable=False, server_default='120')
    media_chunk_overlap = Column(Integer, default=5, nullable=False, server_default='5')

    marketplace_visibility = Column(
        Enum(MarketplaceVisibility),
        nullable=False,
        default=MarketplaceVisibility.UNPUBLISHED
    )

    # A2A (Agent2Agent protocol) exposure (step_007; FR-3).
    a2a_enabled = Column(Boolean, nullable=False, default=False, server_default='false')
    a2a_card_visibility = Column(String(16), nullable=False, default='public', server_default='public')
    a2a_name_override = Column(String(255), nullable=True)
    a2a_description_override = Column(Text, nullable=True)
    a2a_skill_tags = Column(JSON, nullable=False, default=list, server_default='[]')
    a2a_examples = Column(JSON, nullable=False, default=list, server_default='[]')

    # Hidden-agent marker (not the STI discriminator `type`).
    kind = Column(String(32), nullable=False, default=AGENT_KIND_STANDARD, server_default=AGENT_KIND_STANDARD)

    __table_args__ = (
        CheckConstraint("a2a_card_visibility IN ('public','api_key')", name='ck_agent_a2a_card_visibility'),
        CheckConstraint("kind IN ('standard','internal_chat')", name='ck_agent_kind'),
        # DB-level belt and braces: the internal chat agent can never be exposed.
        CheckConstraint(
            "kind <> 'internal_chat' OR (is_tool IS NOT TRUE AND a2a_enabled = false "
            "AND marketplace_visibility = 'UNPUBLISHED' AND enable_code_interpreter = false)",
            name='ck_agent_internal_chat_unexposed',
        ),
        # Agent.app_id is nullable; the one-per-App index would not cover a NULL app_id.
        CheckConstraint("kind <> 'internal_chat' OR app_id IS NOT NULL", name='ck_agent_internal_chat_has_app'),
        # One and only one internal chat agent per App.
        Index('uq_agent_internal_chat_per_app', 'app_id', unique=True, postgresql_where=text("kind = 'internal_chat'")),
        # Partial index: the A2A catalog/discovery query filters on app_id WHERE a2a_enabled.
        Index('ix_agent_a2a_enabled_app', 'app_id', postgresql_where=text('a2a_enabled')),
    )

    @property
    def is_internal_chat(self) -> bool:
        return self.kind == AGENT_KIND_INTERNAL_CHAT

    @classmethod
    def visible_clause(cls):
        """SQL clause for user-visible agents (excludes the hidden internal chat agent). Single definition."""
        return cls.kind == AGENT_KIND_STANDARD

    @classmethod
    def internal_chat_clause(cls):
        """SQL clause matching only the hidden internal chat agent."""
        return cls.kind == AGENT_KIND_INTERNAL_CHAT

    ai_service = relationship('AIService',
                           foreign_keys=[service_id])

    sandbox_service = relationship('SandboxService',
                           foreign_keys=[sandbox_service_id])

    silo = relationship('Silo',
                           back_populates='agents',
                           foreign_keys=[silo_id])

    app = relationship('App',
                           back_populates='agents',
                           foreign_keys=[app_id],
                           overlaps="ocr_agents")
    
    output_parser = relationship('OutputParser',
                           foreign_keys=[output_parser_id])
    
    # Modified relationship to use back_populates instead of backref
    tool_associations = relationship('AgentTool',
                                   primaryjoin=(agent_id == AgentTool.agent_id),
                                   back_populates='agent')
    
    # Add new MCP relationship
    mcp_associations = relationship('AgentMCP',
                                  primaryjoin=(agent_id == AgentMCP.agent_id),
                                  back_populates='agent')

    # Add Skill relationship
    skill_associations = relationship('AgentSkill',
                                     primaryjoin=(agent_id == AgentSkill.agent_id),
                                     back_populates='agent')

    # Middleware relationship
    middleware_associations = relationship('AgentMiddleware',
                                          primaryjoin=(agent_id == AgentMiddleware.agent_id),
                                          back_populates='agent',
                                          order_by=AgentMiddleware.order,
                                          cascade='all, delete-orphan',
                                          passive_deletes=True)

    # Marketplace profile (1:1)
    marketplace_profile = relationship(
        'AgentMarketplaceProfile',
        back_populates='agent',
        uselist=False,
        cascade='all, delete-orphan'
    )

    __mapper_args__ = {
        'polymorphic_identity': 'agent',
        'polymorphic_on': type
    } 