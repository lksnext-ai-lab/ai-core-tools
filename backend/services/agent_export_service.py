"""Service for exporting Agents with customizable dependencies."""

from typing import Optional, List
from sqlalchemy.orm import Session
from models.agent import Agent, AgentMCP, AgentSilo, AgentTool
from schemas.export_schemas import (
    ExportAgentSchema,
    AgentExportFileSchema,
    ExportAgentSiloSchema,
    ExportAgentToolRefSchema,
    ExportAgentMCPRefSchema,
    ExportAgentA2ARefSchema,
)
from services.base_export_service import BaseExportService
from services.ai_service_export_service import AIServiceExportService
from services.silo_export_service import SiloExportService
from services.output_parser_export_service import OutputParserExportService
from services.mcp_config_export_service import MCPConfigExportService
from services.a2a_client.export_service import A2AConnectionExportService
from services.middleware_export_service import MiddlewareExportService
from repositories.agent_repository import AgentRepository
from repositories.silo_repository import SiloRepository
import logging

logger = logging.getLogger(__name__)


class AgentExportService(BaseExportService):
    """Service for exporting Agents (configuration only, no conversations)."""

    def __init__(self, session: Session):
        """Initialize Agent export service.

        Args:
            session: SQLAlchemy database session
        """
        super().__init__(session)

    def export_agent(
        self,
        agent_id: int,
        app_id: int,
        user_id: Optional[int] = None,
        include_ai_service: bool = True,
        include_silo: bool = True,
        include_output_parser: bool = True,
        include_mcp_configs: bool = True,
        include_agent_tools: bool = True,
        include_middlewares: bool = True,
        include_a2a_connections: bool = True,
        include_authenticated_a2a: bool = True,
    ) -> AgentExportFileSchema:
        """Export Agent to JSON structure.

        Note: Exports agent CONFIGURATION only (no conversation history).
        Conversation history is NEVER exported to preserve privacy and
        reduce file size. Fixed filters are not exported either; ``warnings``
        of the file says so.

        Args:
            agent_id: ID of agent to export
            app_id: App ID (for permission check)
            user_id: User ID (for permission check, optional)
            include_ai_service: Bundle AI service in export
            include_silo: Bundle silo in export
            include_output_parser: Bundle output parser in export
            include_mcp_configs: Bundle MCP configs in export
            include_agent_tools: Bundle agent tools (other agents) in export
            include_a2a_connections: Bundle the linked A2A connections (credentials removed) in export
            include_authenticated_a2a: Also bundle connections that use authentication (False for callers
                below ADMINISTRATOR: only no-auth connections are bundled, the refs are kept either way)

        Returns:
            AgentExportFileSchema: Export file structure

        Raises:
            ValueError: If agent not found or permission denied
        """
        # Load agent with the filtered lookup: the hidden internal chat agent is "not found" (FR-13.4).
        agent = AgentRepository.get_agent_by_id_and_type(self.session, agent_id, 'any')
        if not agent:
            raise ValueError(f"Agent with ID {agent_id} not found")

        # Check if it's an OCR agent and reload with full OCR data if needed
        if agent.type == 'ocr_agent':
            agent = AgentRepository.get_ocr_agent_by_id(self.session, agent_id)
            if not agent:
                raise ValueError(f"OCR Agent with ID {agent_id} not found")

        # Permission check
        if agent.app_id != app_id:
            raise ValueError(
                f"Agent {agent_id} does not belong to app {app_id} "
                "(permission denied)"
            )

        # Get reference names
        service_name = None
        if agent.ai_service:
            service_name = agent.ai_service.name

        silos = self._exportable_silos(agent, app_id)
        warnings = []
        if agent.rag_fixed_filters:
            warnings.append(
                f"Agent '{agent.name}' has fixed filters. They are not included in the export, so an imported "
                f"copy has no access filter until they are set again."
            )

        output_parser_name = None
        if agent.output_parser:
            output_parser_name = agent.output_parser.name

        # OCR-specific fields
        vision_service_name = None
        vision_system_prompt = None
        text_system_prompt = None
        if hasattr(agent, 'vision_service_rel') and agent.vision_service_rel:
            vision_service_name = agent.vision_service_rel.name
        if hasattr(agent, 'vision_system_prompt'):
            vision_system_prompt = agent.vision_system_prompt
        if hasattr(agent, 'text_system_prompt'):
            text_system_prompt = agent.text_system_prompt

        # Get agent tool references
        agent_tool_refs = []
        tool_associations = AgentRepository.get_agent_tool_associations(
            self.session, agent_id
        )
        for assoc in tool_associations:
            if assoc.tool:
                agent_tool_refs.append(
                    ExportAgentToolRefSchema(tool_agent_name=assoc.tool.name)
                )

        # Get MCP references
        agent_mcp_refs = []
        mcp_associations = AgentRepository.get_agent_mcp_associations(
            self.session, agent_id
        )
        for assoc in mcp_associations:
            if assoc.mcp:
                agent_mcp_refs.append(
                    ExportAgentMCPRefSchema(mcp_name=assoc.mcp.name)
                )

        # Get A2A connection references (links are same-App by invariant; filtered anyway)
        linked_a2a = sorted(
            (
                assoc.connection
                for assoc in (agent.a2a_associations or [])
                if assoc.connection is not None and assoc.connection.app_id == app_id
            ),
            key=lambda conn: conn.name,
        )
        agent_a2a_refs = [ExportAgentA2ARefSchema(connection_name=conn.name) for conn in linked_a2a]

        # Create export schema
        export_agent = ExportAgentSchema(
            name=agent.name,
            description=agent.description,
            system_prompt=agent.system_prompt,
            prompt_template=agent.prompt_template,
            service_name=service_name,
            silo_name=silos[0].silo.name if silos else None,
            silo_names=[link.silo.name or "" for link in silos],
            silo_can_get_files=[link.can_get_files for link in silos],
            silo_can_save_files=[link.can_save_files for link in silos],
            has_fixed_filters=bool(agent.rag_fixed_filters),
            output_parser_name=output_parser_name,
            agent_tool_refs=agent_tool_refs,
            agent_mcp_refs=agent_mcp_refs,
            agent_a2a_refs=agent_a2a_refs,
            middleware_names=[
                assoc.middleware.name for assoc in (agent.middleware_associations or []) if assoc.middleware
            ],
            is_tool=bool(agent.is_tool),
            has_memory=agent.has_memory,
            skill_router_enabled=getattr(agent, 'skill_router_enabled', False) or False,
            memory_max_messages=agent.memory_max_messages,
            memory_max_tokens=agent.memory_max_tokens,
            memory_summarize_threshold=agent.memory_summarize_threshold,
            temperature=agent.temperature,
            # OCR-specific fields
            vision_service_name=vision_service_name,
            vision_system_prompt=vision_system_prompt,
            text_system_prompt=text_system_prompt,
            # A2A fields (FR-24, AC-39): exported as-is; import forces a2a_enabled=False.
            a2a_enabled=agent.a2a_enabled,
            a2a_card_visibility=agent.a2a_card_visibility,
            a2a_name_override=agent.a2a_name_override,
            a2a_description_override=agent.a2a_description_override,
            a2a_skill_tags=list(agent.a2a_skill_tags or []),
            a2a_examples=list(agent.a2a_examples or []),
        )

        # Create metadata
        metadata = self.create_metadata(user_id, app_id)

        # Optionally bundle dependencies
        bundled_ai_service = None
        bundled_output_parser = None
        bundled_mcp_configs = []
        bundled_a2a_connections = (
            [
                A2AConnectionExportService.export_item(conn)
                for conn in linked_a2a
                if include_authenticated_a2a or not A2AConnectionExportService.uses_auth(conn)
            ]
            if include_a2a_connections
            else []
        )
        bundled_agent_tools = []
        bundled_middlewares = (
            MiddlewareExportService(self.session).export_for_agent(agent) if include_middlewares else []
        )

        # Bundle AI Service
        if include_ai_service and agent.service_id:
            try:
                ai_service_export = AIServiceExportService(self.session)
                ai_export_file = ai_service_export.export_ai_service(
                    agent.service_id, app_id, user_id
                )
                bundled_ai_service = ai_export_file.ai_service
            except Exception as e:
                logger.warning(
                    f"Failed to bundle AI service {agent.service_id}: {e}"
                )

        # Bundle Silos
        bundled_silos = []
        if include_silo:
            bundled_silos = [self._bundle_silo(link.silo, app_id, user_id, warnings) for link in silos]
        # Older versions read only the first silo.
        first_silo = bundled_silos[0] if bundled_silos else None

        # Bundle Output Parser
        if include_output_parser and agent.output_parser_id:
            try:
                parser_export = OutputParserExportService(self.session)
                parser_export_file = parser_export.export_output_parser(
                    agent.output_parser_id, app_id, user_id
                )
                bundled_output_parser = parser_export_file.output_parser
            except Exception as e:
                logger.warning(
                    f"Failed to bundle output parser "
                    f"{agent.output_parser_id}: {e}"
                )

        # Bundle MCP Configs
        if include_mcp_configs:
            for assoc in mcp_associations:
                if assoc.mcp:
                    try:
                        mcp_export = MCPConfigExportService(self.session)
                        mcp_export_file = mcp_export.export_mcp_config(
                            assoc.mcp.config_id, app_id, user_id
                        )
                        bundled_mcp_configs.append(mcp_export_file.mcp_config)
                    except Exception as e:
                        logger.warning(
                            f"Failed to bundle MCP config "
                            f"{assoc.mcp.config_id}: {e}"
                        )

        # Bundle Agent Tools (other agents)
        if include_agent_tools:
            for assoc in tool_associations:
                if assoc.tool:
                    try:
                        # Recursively export tool agent (without its own tools
                        # to avoid circular references)
                        tool_agent_export = self.export_agent(
                            assoc.tool.agent_id,
                            app_id,
                            user_id,
                            include_ai_service=True,
                            include_silo=False,
                            include_output_parser=True,
                            include_mcp_configs=False,
                            include_agent_tools=False,  # Prevent recursion
                            include_middlewares=include_middlewares,
                            include_a2a_connections=include_a2a_connections,
                            include_authenticated_a2a=include_authenticated_a2a,
                        )
                        bundled_agent_tools.append(tool_agent_export.agent)
                        warnings.extend(tool_agent_export.warnings)
                        # Tool agents' connections travel with the parent bundle (deduplicated by name).
                        known_a2a = {c.name for c in bundled_a2a_connections}
                        bundled_a2a_connections.extend(
                            c for c in tool_agent_export.a2a_connections if c.name not in known_a2a
                        )
                        # Tool agents run their own middlewares too.
                        known = {m.name for m in bundled_middlewares}
                        bundled_middlewares.extend(
                            m for m in tool_agent_export.middlewares if m.name not in known
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to bundle agent tool "
                            f"{assoc.tool.agent_id}: {e}"
                        )

        return AgentExportFileSchema(
            metadata=metadata,
            agent=export_agent,
            ai_service=bundled_ai_service,
            silos=bundled_silos,
            silo=first_silo.silo if first_silo else None,
            silo_embedding_service=first_silo.embedding_service if first_silo else None,
            silo_output_parser=first_silo.output_parser if first_silo else None,
            output_parser=bundled_output_parser,
            mcp_configs=bundled_mcp_configs,
            a2a_connections=bundled_a2a_connections,
            middlewares=bundled_middlewares,
            agent_tools=bundled_agent_tools,
            warnings=warnings,
        )

    def _exportable_silos(self, agent: Agent, app_id: int) -> List[AgentSilo]:
        """The agent's silo attachments in order; none for an OCR agent."""
        if agent.type == 'ocr_agent' or not agent.silo_associations:
            return []
        visible = SiloRepository.filter_visible_ids_of_app(set(agent.silo_ids), app_id, self.session)
        return [link for link in agent.silo_associations if link.silo_id in visible]

    def _bundle_silo(
        self, silo, app_id: int, user_id: Optional[int], warnings: List[str]
    ) -> ExportAgentSiloSchema:
        """The silo with its embedding service and metadata definition; only its name if that fails."""
        try:
            exported = SiloExportService(self.session).export_silo(
                silo.silo_id, app_id, user_id, include_dependencies=True
            )
        except Exception as e:
            logger.warning("Failed to bundle silo %s: %s", silo.silo_id, type(e).__name__)
            warnings.append(f"Silo '{silo.name}' could not be bundled; the file only references it by name.")
            return ExportAgentSiloSchema(name=silo.name or "")
        return ExportAgentSiloSchema(
            name=silo.name or "",
            silo=exported.silo,
            embedding_service=exported.embedding_service,
            output_parser=exported.output_parser,
        )
