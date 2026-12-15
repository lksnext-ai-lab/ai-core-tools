from typing import Optional, List
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from models.app import App
from models.app_collaborator import AppCollaborator, CollaborationStatus
from datetime import datetime
from utils.logger import get_logger

logger = get_logger(__name__)

class AppRepository:
    
    def __init__(self, db: Session):
        self.db = db
    
    def get_by_id(self, app_id: int) -> Optional[App]:
        """Get a specific app by ID"""
        return self.db.query(App).filter(App.app_id == app_id).first()

    def get_slug_by_id(self, app_id: int) -> Optional[str]:
        """Return only the app's slug, without loading the full App row.

        Used where only the slug is needed (e.g. building A2A URLs): a
        ``with_entities`` projection avoids fetching every App column.
        """
        row = (
            self.db.query(App)
            .with_entities(App.slug)
            .filter(App.app_id == app_id)
            .first()
        )
        return row[0] if row else None

    def get_all(self) -> List[App]:
        """Get all apps."""
        return self.db.query(App).all()

    def get_entity_counts_by_app_ids(
        self, app_ids: List[int]
    ) -> dict[int, dict[str, int]]:
        """Return batched counts of app-owned entities for the requested apps."""
        counts = {
            app_id: {
                "agent_count": 0,
                "repository_count": 0,
                "domain_count": 0,
                "silo_count": 0,
                "collaborator_count": 0,
            }
            for app_id in dict.fromkeys(app_ids)
        }
        if not counts:
            return counts

        from models.agent import Agent
        from models.domain import Domain
        from models.repository import Repository as AppRepositoryModel
        from models.silo import Silo

        entity_models = (
            (Agent, "agent_count"),
            (AppRepositoryModel, "repository_count"),
            (Domain, "domain_count"),
            (Silo, "silo_count"),
            (AppCollaborator, "collaborator_count"),
        )
        for model, count_key in entity_models:
            rows = self.db.execute(
                select(model.app_id, func.count())
                .where(model.app_id.in_(counts))
                .group_by(model.app_id)
            ).all()
            for app_id, count in rows:
                counts[app_id][count_key] = count
        return counts
    
    def get_by_owner(self, user_id: int) -> List[App]:
        """Get apps owned by a specific user ordered by creation date"""
        return self.db.query(App)\
            .filter(App.owner_id == user_id)\
            .order_by(App.create_date.desc())\
            .all()
    
    def get_collaborated_apps(self, user_id: int) -> List[AppCollaborator]:
        """Get apps where user is an accepted collaborator"""
        from sqlalchemy.orm import joinedload
        return self.db.query(AppCollaborator)\
            .filter(
                AppCollaborator.user_id == user_id,
                AppCollaborator.status == CollaborationStatus.ACCEPTED
            )\
            .options(joinedload(AppCollaborator.app))\
            .all()
    
    def create(self, app_data: dict) -> App:
        """Create a new app"""
        app = App()
        app.create_date = datetime.now()
        self._update_app_fields(app, app_data)
        
        self.db.add(app)
        self.db.commit()
        self.db.refresh(app)
        return app
    
    def update(self, app: App, app_data: dict) -> App:
        """Update an existing app"""
        self._update_app_fields(app, app_data)
        
        self.db.add(app)
        self.db.commit()
        self.db.refresh(app)
        return app
    
    def delete(self, app: App) -> bool:
        """Delete an app.

        FR-15/AC-12 hardening: `app_id` is captured up front, before attempting the delete, so the
        except branch never touches a (possibly now-expired, post-failed-flush) ORM attribute on
        `app` — doing so on a session left in a pending-rollback state after a failed flush (e.g. a
        FK violation from a leftover Skill row still referencing this app; see models/app.py's
        `skills` relationship) would itself raise `PendingRollbackError`, masking the real error and
        skipping the `self.db.rollback()` below.
        """
        app_id = app.app_id
        try:
            self.db.delete(app)
            self.db.commit()
            return True
        except Exception as e:
            logger.error(f"Error deleting app {app_id}: {e}")
            self.db.rollback()
            return False
    
    def _update_app_fields(self, app: App, data: dict):
        """Update app attributes with the provided data"""
        if 'name' in data:
            app.name = data['name']
        if 'owner_id' in data:
            app.owner_id = data['owner_id']
        if 'langsmith_api_key' in data:
            app.langsmith_api_key = data['langsmith_api_key']
        if 'agent_rate_limit' in data:
            app.agent_rate_limit = data['agent_rate_limit']
        if 'max_file_size_mb' in data:
            app.max_file_size_mb = data['max_file_size_mb']
        if 'agent_cors_origins' in data:
            app.agent_cors_origins = data['agent_cors_origins']
        if 'enable_openai_api' in data:
            app.enable_openai_api = data['enable_openai_api']
        if 'default_sandbox_service_id' in data:
            app.default_sandbox_service_id = data['default_sandbox_service_id']
        if 'default_embedding_service_id' in data:
            app.default_embedding_service_id = data['default_embedding_service_id']
        if 'chat_code_interpreter_enabled' in data:
            app.chat_code_interpreter_enabled = bool(data['chat_code_interpreter_enabled'])
        if 'onboarding_dismissed' in data:
            app.onboarding_dismissed = data['onboarding_dismissed']
    
    # Methods to get related entities for cascade deletion
    
    def get_agents_by_app_id(self, app_id: int):
        """Get all agents for an app"""
        from models.agent import Agent
        return self.db.query(Agent).filter(Agent.app_id == app_id).all()
    
    def get_repositories_by_app_id(self, app_id: int, visible_only: bool = False):
        """Get all repositories for an app.

        The delete cascade needs every row (``visible_only=False``, including the temp repositories of
        playground / Chat conversations); the export passes ``visible_only=True`` to leave those out.
        """
        from models.repository import Repository
        from repositories.repository_repository import RepositoryRepository
        query = self.db.query(Repository).filter(Repository.app_id == app_id)
        if visible_only:
            query = query.filter(RepositoryRepository.visible_clause())
        return query.all()
    
    def get_domains_by_app_id(self, app_id: int):
        """Get all domains for an app"""
        from models.domain import Domain
        return self.db.query(Domain).filter(Domain.app_id == app_id).all()
    
    def get_silos_by_app_id(self, app_id: int, visible_only: bool = False):
        """Get all silos for an app (``visible_only=True`` leaves out the temp silos of conversations; see above)."""
        from models.silo import Silo
        from repositories.silo_repository import SiloRepository
        query = self.db.query(Silo).filter(Silo.app_id == app_id)
        if visible_only:
            query = query.filter(SiloRepository.visible_clause())
        return query.all()
    
    def get_output_parsers_by_app_id(self, app_id: int, visible_only: bool = False):
        """Get all output parsers for an app (``visible_only=True`` leaves out the temp silos' metadata parsers)."""
        from models.output_parser import OutputParser
        from repositories.output_parser_repository import OutputParserRepository
        query = self.db.query(OutputParser).filter(OutputParser.app_id == app_id)
        if visible_only:
            query = query.filter(OutputParserRepository.visible_clause())
        return query.all()
    
    def get_mcp_configs_by_app_id(self, app_id: int):
        """Get all MCP configs for an app"""
        from models.mcp_config import MCPConfig
        return self.db.query(MCPConfig).filter(MCPConfig.app_id == app_id).all()
    
    def get_a2a_connections_by_app_id(self, app_id: int):
        """Get all A2A client connections for an app"""
        from models.a2a_connection import A2AConnection
        return self.db.query(A2AConnection).filter(A2AConnection.app_id == app_id).all()

    def get_api_keys_by_app_id(self, app_id: int):
        """Get all API keys for an app"""
        from models.api_key import APIKey
        return self.db.query(APIKey).filter(APIKey.app_id == app_id).all()
    
    def get_ai_services_by_app_id(self, app_id: int):
        """Get all AI services for an app"""
        from models.ai_service import AIService
        return self.db.query(AIService).filter(AIService.app_id == app_id).all()
    
    def get_embedding_services_by_app_id(self, app_id: int):
        """Get all embedding services for an app"""
        from models.embedding_service import EmbeddingService
        return self.db.query(EmbeddingService).filter(EmbeddingService.app_id == app_id).all()

    def get_sandbox_services_by_app_id(self, app_id: int):
        """Get all sandbox services for an app"""
        from models.sandbox_service import SandboxService
        return self.db.query(SandboxService).filter(SandboxService.app_id == app_id).all()

    def get_urls_by_domain_id(self, domain_id: int):
        """Get all URLs for a domain"""
        from models.domain_url import DomainUrl
        return self.db.query(DomainUrl).filter(DomainUrl.domain_id == domain_id).all()

    def get_skills_by_app_id(self, app_id: int):
        """Get all skills for an app.

        Used by AppService.delete_app() for cascade deletion. Must stay app-private
        (`Skill.app_id == app_id`, excluding system skills where app_id IS NULL). NEVER switch this
        to the merged accessor (SkillRepository.get_selectable_for_app / AgentRepository
        .get_selectable_skills_for_app) — a merged list here would delete platform-owned system
        skills as a side effect of deleting a single tenant's app.
        """
        from models.skill import Skill
        return self.db.query(Skill).filter(Skill.app_id == app_id).all()

    def get_mcp_servers_by_app_id(self, app_id: int):
        """Get all MCP servers for an app"""
        from models.mcp_server import MCPServer
        return self.db.query(MCPServer).filter(MCPServer.app_id == app_id).all()
