from typing import Any, Optional, List
from sqlalchemy.orm import Session
from models.app import App
from repositories.app_repository import AppRepository
from repositories.app_collaboration_repository import AppCollaborationRepository
from services.app_role_service import AppRoleService
from datetime import datetime
from services.a2a_server.lifecycle_service import schedule_owner_purge
from utils.logger import get_logger

logger = get_logger(__name__)

class AppService:

    def __init__(self, db: Session):
        self.db = db
        self.app_repo = AppRepository(db)
        self.collaboration_repo = AppCollaborationRepository(db)

    def get_apps_by_user(self, user_id: int) -> List[App]:
        """Get apps owned by a specific user ordered by creation date"""
        return self.app_repo.get_by_owner(user_id)

    def get_collaborated_apps(self, user_id: int):
        """Get apps where user is an accepted collaborator"""
        return self.app_repo.get_collaborated_apps(user_id)

    def get_all_apps(self) -> List[App]:
        """Get all apps."""
        return self.app_repo.get_all()

    def get_apps(self, user_id: int) -> List[App]:
        """Get apps accessible through any current app role."""
        apps, _, _ = self.get_apps_with_roles(user_id)
        return apps

    def get_apps_with_roles(
        self, user_id: int, limit: Optional[int] = None, offset: int = 0
    ) -> tuple[List[App], dict[int, str], bool]:
        """Get one ordered app page, effective roles, and whether more rows exist."""
        return AppRoleService(self.db).get_accessible_apps_with_roles(
            user_id, limit, offset
        )

    def get_entity_counts_by_app_ids(
        self, app_ids: List[int]
    ) -> dict[int, dict[str, int]]:
        """Return batched counts for the requested apps."""
        return self.app_repo.get_entity_counts_by_app_ids(app_ids)

    def get_app(self, app_id: int) -> Optional[App]:
        """Get a specific app by ID"""
        return self.app_repo.get_by_id(app_id)
    
    def validate_default_sandbox_service(
        self, app_id: int, sandbox_service_id: Optional[int], current_id: Optional[int]
    ) -> None:
        """Validate an app's ``default_sandbox_service_id`` (``None`` = env default, always valid).

        The service must exist and be system-scoped or owned by this app (checked first, so a
        foreign service id and a missing one are indistinguishable); then a retired service can
        only be kept (``current_id``), not newly selected.

        Raises:
            ValueError: the service is not valid for this app, or is retired and not the current one
                (``RetiredServiceAssignmentError``).
        """
        if sandbox_service_id is None:
            return
        from repositories.sandbox_service_repository import SandboxServiceRepository
        from utils.service_lifecycle import SERVICE_KIND_SANDBOX, ensure_assignable

        sandbox_service = SandboxServiceRepository.get_by_id(self.db, sandbox_service_id)
        if sandbox_service is None or (
            sandbox_service.app_id is not None and sandbox_service.app_id != app_id
        ):
            raise ValueError(
                f"default_sandbox_service_id '{sandbox_service_id}' does not "
                "reference a valid sandbox service for this app."
            )
        ensure_assignable(sandbox_service, current_id, "default_sandbox_service_id", SERVICE_KIND_SANDBOX)

    def validate_default_embedding_service(
        self, app_id: int, embedding_service_id: Optional[int], current_id: Optional[int]
    ) -> None:
        """Validate an app's ``default_embedding_service_id`` (``None`` = no default, always valid).

        The service must exist and be system-scoped (``app_id`` NULL) or owned by this app (checked first, so a
        foreign service id and a missing one are indistinguishable); then a retired service can only be kept
        (``current_id``), not newly selected.

        Raises:
            ValueError: the service is not valid for this app, or is retired and not the current one.
        """
        if embedding_service_id is None:
            return
        from repositories.embedding_service_repository import EmbeddingServiceRepository
        from utils.service_lifecycle import SERVICE_KIND_EMBEDDING, ensure_assignable

        service = EmbeddingServiceRepository.get_by_id(self.db, embedding_service_id)
        if service is None or (service.app_id is not None and service.app_id != app_id):
            raise ValueError(
                f"default_embedding_service_id '{embedding_service_id}' does not "
                "reference a valid embedding service for this app."
            )
        ensure_assignable(service, current_id, "default_embedding_service_id", SERVICE_KIND_EMBEDDING)

    def create_or_update_app(self, app_data: dict, user_id: int = None) -> App:
        """Create a new app or update an existing one.

        In SaaS mode, enforces the per-user app limit before creation.
        """
        app_id = app_data.get('app_id')

        if app_id:
            app = self.app_repo.get_by_id(app_id)
            if app:
                return self.app_repo.update(app, app_data)

        # Enforce app limit (SaaS mode only, no-op in self-managed)
        if user_id is not None:
            from services.tier_enforcement_service import TierEnforcementService
            TierEnforcementService.check_app_limit(self.db, user_id)

        # Create new app
        return self.app_repo.create(app_data)
    
    def delete_app(self, app_id: int) -> bool:
        """Delete an app and all its related data with proper cascade deletion
        
        Note: Access control should be handled at the API level
        """
        from .repository_service import RepositoryService
        from .domain_service import DomainService
        from .agent_service import AgentService
        from .output_parser_service import OutputParserService
        from .ai_service_service import AIServiceService
        from .silo_service import SiloService
        from .embedding_service_service import EmbeddingServiceService
        from .sandbox_service_service import SandboxServiceService
        from .api_key_service import APIKeyService
        from .mcp_config_service import MCPConfigService
        from .resource_service import ResourceService
        
        # Get the app
        app = self.app_repo.get_by_id(app_id)
        if not app:
            logger.warning(f"App {app_id} not found for deletion")
            return False
        
        logger.info(f"Starting cascade deletion for app {app_id}: {app.name}")
        
        try:
            # Initialize all required services
            repository_service = RepositoryService()
            domain_service = DomainService()
            agent_service = AgentService()
            output_parser_service = OutputParserService()
            ai_service_service = AIServiceService()
            silo_service = SiloService()
            embedding_service_service = EmbeddingServiceService()
            sandbox_service_service = SandboxServiceService()
            api_key_service = APIKeyService()
            mcp_config_service = MCPConfigService()
            resource_service = ResourceService()

            # Delete in the correct order to respect foreign key constraints
            
            # 1. Delete agents (they depend on AI services, silos, output parsers)
            agents = self.app_repo.get_agents_by_app_id(app_id)
            for agent in agents:
                logger.info(f"Deleting agent {agent.agent_id}: {agent.name}")
                if not agent_service.delete_agent(self.db, agent.agent_id):
                    raise RuntimeError(f"agent {agent.agent_id} could not be deleted")

            # 1b. Delete middlewares (after agents; before AI services, which they may reference)
            for middleware in MiddlewareRepository.get_all_by_app_id(self.db, app_id):
                logger.info(f"Deleting middleware {middleware.middleware_id}: {middleware.name}")
                MiddlewareService.delete_middleware(self.db, app_id, middleware.middleware_id)

            # 2. Delete skills (after agents, since agents may reference skills)
            skills = self.app_repo.get_skills_by_app_id(app_id)
            for skill in skills:
                logger.info(f"Deleting skill {skill.skill_id}: {skill.name}")
                SkillService.delete_skill(self.db, app_id, skill.skill_id)

            # 3. Delete MCP servers (after agents, since they may expose agents)
            mcp_servers = self.app_repo.get_mcp_servers_by_app_id(app_id)
            for server in mcp_servers:
                logger.info(f"Deleting MCP server {server.server_id}: {server.name}")
                MCPServerService.delete_mcp_server(self.db, app_id, server.server_id)

            # 4. Delete resources (they depend on repositories)
            repositories = self.app_repo.get_repositories_by_app_id(app_id)
            for repository in repositories:
                resources = resource_service.get_resources_by_repo_id(repository.repository_id, self.db)
                for resource in resources:
                    logger.info(f"Deleting resource {resource.resource_id}: {resource.name}")
                    resource_service.delete_resource(resource.resource_id, self.db)
            
            # 5. Get domains (for later deletion; DomainUrl/CrawlPolicy/CrawlJob cascade from domain FK)
            domains = self.app_repo.get_domains_by_app_id(app_id)

            # 5b. Delete SharePoint sources and their silos (before main silo deletion)
            from repositories.sharepoint_source_repository import SharePointSourceRepository
            sp_sources = SharePointSourceRepository.list_by_app(app_id, self.db)
            for sp_source in sp_sources:
                logger.info(f"Deleting SharePoint source {sp_source.id}: {sp_source.name}")
                silo_id = sp_source.silo_id
                # SharePointFile rows cascade-delete via FK; vectors are orphaned (acceptable for app deletion)
                self.db.delete(sp_source)
                self.db.flush()
                if silo_id:
                    silo_service.delete_silo(silo_id, self.db)

            # 6. Delete repositories (they depend on silos)
            for repository in repositories:
                logger.info(f"Deleting repository {repository.repository_id}: {repository.name}")
                repository_service.delete_repository(repository, self.db)
            
            # 7. Delete domains (they depend on silos)
            for domain in domains:
                logger.info(f"Deleting domain {domain.domain_id}: {domain.name}")
                domain_service.delete_domain(domain.domain_id, self.db)
            
            # 8. Delete silos (they depend on embedding services and output parsers)
            silos = self.app_repo.get_silos_by_app_id(app_id)
            for silo in silos:
                logger.info(f"Deleting silo {silo.silo_id}: {silo.name}")
                silo_service.delete_silo(silo.silo_id, self.db)
            
            # 9. Delete output parsers
            output_parsers = self.app_repo.get_output_parsers_by_app_id(app_id)
            for parser in output_parsers:
                logger.info(f"Deleting output parser {parser.parser_id}: {parser.name}")
                output_parser_service.delete_output_parser(self.db, app_id, parser.parser_id)
            
            # 10. Delete MCP configs
            mcp_configs = self.app_repo.get_mcp_configs_by_app_id(app_id)
            for config in mcp_configs:
                logger.info(f"Deleting MCP config {config.config_id}: {config.name}")
                mcp_config_service.delete_mcp_config(self.db, app_id, config.config_id)
            
            # 10b. Delete A2A connections (agent links and continuity rows go by FK cascade)
            a2a_connections = self.app_repo.get_a2a_connections_by_app_id(app_id)
            if a2a_connections:
                from services.a2a_client.factory import build_offline_a2a_connection_service
                a2a_service = build_offline_a2a_connection_service(self.db)
                for connection in a2a_connections:
                    logger.info(f"Deleting A2A connection {connection.id}")
                    a2a_service.delete(app_id, connection.id)

            # 11. Delete API keys
            api_keys = self.app_repo.get_api_keys_by_app_id(app_id)
            for api_key in api_keys:
                logger.info(f"Deleting API key {api_key.key_id}: {api_key.name}")
                api_key_service.delete_api_key(self.db, app_id, api_key.key_id)
            
            # 12. Delete AI services
            ai_services = self.app_repo.get_ai_services_by_app_id(app_id)
            for service in ai_services:
                logger.info(f"Deleting AI service {service.service_id}: {service.name}")
                ai_service_service.delete_ai_service(self.db, app_id, service.service_id)
            
            # 13. Delete embedding services
            embedding_services = self.app_repo.get_embedding_services_by_app_id(app_id)
            for service in embedding_services:
                logger.info(f"Deleting embedding service {service.service_id}: {service.name}")
                embedding_service_service.delete_embedding_service(self.db, app_id, service.service_id)
            
            # 13b. Delete sandbox services
            sandbox_services = self.app_repo.get_sandbox_services_by_app_id(app_id)
            for service in sandbox_services:
                logger.info(f"Deleting sandbox service {service.service_id}: {service.name}")
                sandbox_service_service.delete_sandbox_service(self.db, app_id, service.service_id)

            # 14. Delete collaborations
            collaborations = self.collaboration_repo.get_collaborations_by_app(app_id)
            for collab in collaborations:
                logger.info(f"Deleting collaboration {collab.id}")
                self.collaboration_repo.delete_collaboration(collab)
            
            # 15. Finally, delete the app.
            # FR-15/AC-12 hardening: re-check for any leftover app-private skills right before the
            # delete. Skill creation/import is not blocked while this method runs (repository/silo
            # deletion above can take seconds to minutes), so a skill created after step 2's
            # enumeration but before this point would otherwise be missed by the loop above. With
            # App.skills now passive_deletes='all' and Skill.app_id's FK left at its default NO
            # ACTION, an actual leftover row would raise IntegrityError anyway (caught below and
            # turned into a clean False) — this check just fails fast with a clear log line instead
            # of relying on that DB-level safety net. Uses the app-private accessor (NOT the merged
            # system+app listing) so system skills never factor into this check.
            leftover_skills = self.app_repo.get_skills_by_app_id(app_id)
            if leftover_skills:
                leftover_ids = [s.skill_id for s in leftover_skills]
                logger.error(
                    f"Aborting deletion of app {app_id}: {len(leftover_skills)} skill(s) "
                    f"{leftover_ids} still reference this app (race with concurrent skill "
                    "creation/import). Retry the deletion."
                )
                self.db.rollback()
                return False

            success = self.app_repo.delete(app)

            if success:
                logger.info(f"Successfully deleted app {app_id} and all related data")
                schedule_owner_purge(app_id)  # FR-22/AD-10: app-wide A2A purge; sync, never raises

            return success

        except Exception as e:
            logger.error(f"Error during cascade deletion of app {app_id}: {str(e)}")
            # Rollback the transaction
            self.db.rollback()
            return False

    def _delete_app_agents_and_integrations(
        self, app_id: int, agent_service: Any
    ) -> None:
        from .middleware_service import MiddlewareService
        from .mcp_server_service import MCPServerService
        from .skill_service import SkillService
        from repositories.middleware_repository import MiddlewareRepository

        # Delete agents before the services, silos, parsers, and integrations they reference.
        for agent in self.app_repo.get_agents_by_app_id(app_id):
            logger.info(f"Deleting agent {agent.agent_id}: {agent.name}")
            if not agent_service.delete_agent(self.db, agent.agent_id):
                raise RuntimeError(f"agent {agent.agent_id} could not be deleted")

        for middleware in MiddlewareRepository.get_all_by_app_id(self.db, app_id):
            logger.info(f"Deleting middleware {middleware.middleware_id}: {middleware.name}")
            MiddlewareService.delete_middleware(self.db, app_id, middleware.middleware_id)

        for skill in self.app_repo.get_skills_by_app_id(app_id):
            logger.info(f"Deleting skill {skill.skill_id}: {skill.name}")
            SkillService.delete_skill(self.db, app_id, skill.skill_id)

        for server in self.app_repo.get_mcp_servers_by_app_id(app_id):
            logger.info(f"Deleting MCP server {server.server_id}: {server.name}")
            MCPServerService.delete_mcp_server(self.db, app_id, server.server_id)

    def _delete_app_content(
        self,
        app_id: int,
        resource_service: Any,
        repository_service: Any,
        domain_service: Any,
        silo_service: Any,
    ) -> None:
        from repositories.sharepoint_source_repository import SharePointSourceRepository

        repositories = self.app_repo.get_repositories_by_app_id(app_id)
        for repository in repositories:
            resources = resource_service.get_resources_by_repo_id(
                repository.repository_id, self.db
            )
            for resource in resources:
                logger.info(f"Deleting resource {resource.resource_id}: {resource.name}")
                resource_service.delete_resource(resource.resource_id, self.db)

        domains = self.app_repo.get_domains_by_app_id(app_id)

        for sp_source in SharePointSourceRepository.list_by_app(app_id, self.db):
            logger.info(f"Deleting SharePoint source {sp_source.id}: {sp_source.name}")
            silo_id = sp_source.silo_id
            # SharePointFile rows cascade-delete via FK; vectors are orphaned (acceptable for app deletion)
            self.db.delete(sp_source)
            self.db.flush()
            if silo_id:
                silo_service.delete_silo(silo_id, self.db)

        for repository in repositories:
            logger.info(f"Deleting repository {repository.repository_id}: {repository.name}")
            repository_service.delete_repository(repository, self.db)

        for domain in domains:
            logger.info(f"Deleting domain {domain.domain_id}: {domain.name}")
            domain_service.delete_domain(domain.domain_id, self.db)

        for silo in self.app_repo.get_silos_by_app_id(app_id):
            logger.info(f"Deleting silo {silo.silo_id}: {silo.name}")
            silo_service.delete_silo(silo.silo_id, self.db)

    def _delete_app_services(
        self,
        app_id: int,
        output_parser_service: Any,
        mcp_config_service: Any,
        api_key_service: Any,
        ai_service_service: Any,
        embedding_service_service: Any,
        sandbox_service_service: Any,
    ) -> None:
        for parser in self.app_repo.get_output_parsers_by_app_id(app_id):
            logger.info(f"Deleting output parser {parser.parser_id}: {parser.name}")
            output_parser_service.delete_output_parser(self.db, app_id, parser.parser_id)

        for config in self.app_repo.get_mcp_configs_by_app_id(app_id):
            logger.info(f"Deleting MCP config {config.config_id}: {config.name}")
            mcp_config_service.delete_mcp_config(self.db, app_id, config.config_id)

        for api_key in self.app_repo.get_api_keys_by_app_id(app_id):
            logger.info(f"Deleting API key {api_key.key_id}: {api_key.name}")
            api_key_service.delete_api_key(self.db, app_id, api_key.key_id)

        for service in self.app_repo.get_ai_services_by_app_id(app_id):
            logger.info(f"Deleting AI service {service.service_id}: {service.name}")
            ai_service_service.delete_ai_service(self.db, app_id, service.service_id)

        for service in self.app_repo.get_embedding_services_by_app_id(app_id):
            logger.info(f"Deleting embedding service {service.service_id}: {service.name}")
            embedding_service_service.delete_embedding_service(self.db, app_id, service.service_id)

        for service in self.app_repo.get_sandbox_services_by_app_id(app_id):
            logger.info(f"Deleting sandbox service {service.service_id}: {service.name}")
            sandbox_service_service.delete_sandbox_service(self.db, app_id, service.service_id)