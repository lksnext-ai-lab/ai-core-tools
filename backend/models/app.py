from sqlalchemy import Column, Integer, String, ForeignKey, DateTime, Boolean
from sqlalchemy.orm import relationship
from db.database import Base
from datetime import datetime

class App(Base):
    '''User model class constructor'''
    __tablename__ = 'App'
    app_id = Column(Integer, primary_key=True)
    name = Column(String(255))
    slug = Column(String(100), unique=True, nullable=True)  # URL-safe identifier, system-wide unique
    agent_rate_limit = Column(Integer, default=0)
    max_file_size_mb = Column(Integer, default=0)
    agent_cors_origins = Column(String(1000))
    create_date = Column(DateTime, default=datetime.now)
    langsmith_api_key = Column(String(255))
    repositories = relationship('Repository', lazy=True)
    domains = relationship('Domain', back_populates='app', lazy=True)
    # passive_deletes='all': never let the ORM UPDATE Agent.app_id=NULL on app deletion, which
    # would leave invisible agents (and their conversations) behind. AppService.delete_app deletes
    # every agent first; a leftover one hits Agent.app_id's NO ACTION FK and aborts the deletion.
    agents = relationship('Agent', lazy=True, passive_deletes='all')
    ocr_agents = relationship('OCRAgent', lazy=True, overlaps="agents", passive_deletes='all')
    output_parsers = relationship('OutputParser', 
                                back_populates='app',
                                lazy=True)
    owner_id = Column(Integer, ForeignKey('User.user_id'))
    owner = relationship('User', foreign_keys=[owner_id], back_populates='owned_apps')
    
    # Collaboration relationships
    collaborators = relationship('AppCollaborator', back_populates='app', lazy=True)
    
    api_keys = relationship('APIKey', back_populates='app', lazy=True)
    mcp_configs = relationship('MCPConfig', back_populates='app', lazy=True)
    # A2AConnection.app_id is ON DELETE CASCADE: let the database remove them with the app.
    a2a_connections = relationship('A2AConnection', back_populates='app', lazy=True,
                                   cascade='all, delete-orphan', passive_deletes=True)
    # passive_deletes='all': never let the ORM UPDATE Skill.app_id=NULL on app deletion. Skill.app_id
    # IS NULL means "system/platform skill" (see models/skill.py), so an ORM-driven nullify on a
    # leftover row would silently promote a tenant's skill into a platform-wide one visible to every
    # app. With the FK's default NO ACTION, any leftover Skill row instead raises IntegrityError,
    # which AppService.delete_app already catches -> rollback -> return False (FR-15/AC-12 hardening).
    skills = relationship('Skill', back_populates='app', lazy=True, passive_deletes='all')
    # Middleware.app_id is ON DELETE CASCADE: let the database remove them with the app.
    middlewares = relationship('Middleware', back_populates='app', lazy=True,
                               cascade='all, delete-orphan', passive_deletes=True)

    silos = relationship('Silo', back_populates='app', lazy=True)
    ai_services = relationship('AIService', back_populates='app', lazy=True)
    embedding_services = relationship('EmbeddingService', back_populates='app',
                        foreign_keys='EmbeddingService.app_id', lazy=True)
    rerank_services = relationship('RerankService', back_populates='app',
                        foreign_keys='RerankService.app_id', lazy=True)
    sandbox_services = relationship('SandboxService',
                        back_populates='app',
                        foreign_keys='SandboxService.app_id',
                        lazy=True)
    mcp_servers = relationship('MCPServer', back_populates='app', lazy=True)
    sharepoint_sources = relationship('SharePointSource', back_populates='app', cascade='all, delete-orphan', lazy=True)
    onboarding_dismissed = Column(Boolean, default=False, nullable=False, server_default='false')
    is_frozen = Column(Boolean, default=False, nullable=False)
    enable_openai_api = Column(Boolean, default=False, nullable=False, server_default='false')

    # Sandbox configuration.
    # NULL means "inherit system default" (SANDBOX_DEFAULT_PROVIDER env var).
    # use_alter=True breaks the App<->SandboxService table creation cycle
    # (SandboxService.app_id -> App.app_id, App.default_sandbox_service_id ->
    # SandboxService.service_id) so Base.metadata.create_all/drop_all (used by
    # unit tests) can order DDL via a deferred ALTER TABLE, matching how the
    # sandbox001 migration adds/drops this FK as a separate, named step.
    default_sandbox_service_id = Column(Integer,
                        ForeignKey(
                            'SandboxService.service_id',
                            ondelete='SET NULL',
                            use_alter=True,
                            name='App_default_sandbox_service_id_fkey',
                        ),
                        nullable=True)
    default_sandbox_service = relationship('SandboxService',
                        foreign_keys=[default_sandbox_service_id])

    # Default embedding service used by the app Chat to index attachments.
    # NULL = attachments are not indexed. use_alter=True for the same
    # App<->EmbeddingService creation cycle (embedding_service.app_id -> App.app_id);
    # the ichat002 migration adds/drops this FK as a separate, named step.
    default_embedding_service_id = Column(Integer,
                        ForeignKey(
                            'embedding_service.service_id',
                            ondelete='SET NULL',
                            use_alter=True,
                            name='App_default_embedding_service_id_fkey',
                        ),
                        nullable=True)
    default_embedding_service = relationship('EmbeddingService',
                        foreign_keys=[default_embedding_service_id])

    # Default rerank service for the app's agents. NULL = no app default; agents then inherit the platform
    # default. use_alter=True for the App<->RerankService creation cycle (rerank_service.app_id -> App.app_id);
    # the rerank001 migration adds/drops this FK as a separate, named step; rerank002 made it ON DELETE
    # RESTRICT so the DB refuses to delete a service still used as an app default (FR-16 guard backstop).
    default_rerank_service_id = Column(Integer,
                        ForeignKey(
                            'rerank_service.service_id',
                            ondelete='RESTRICT',
                            use_alter=True,
                            name='App_default_rerank_service_id_fkey',
                        ),
                        nullable=True)
    default_rerank_service = relationship('RerankService',
                        foreign_keys=[default_rerank_service_id])

    # Opt-in for the App Chat code interpreter: the Chat only gets one when this is true. It then uses the App
    # default sandbox service or, when the App has none, the system default (like agents); a retired App default
    # disables it (no fallback to the system default).
    chat_code_interpreter_enabled = Column(Boolean, nullable=False, default=False,
                        server_default='false')
