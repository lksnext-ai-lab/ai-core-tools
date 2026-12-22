"""Service for importing Agents with dependency selection."""

from typing import Optional, List, Dict
from datetime import datetime
from sqlalchemy.orm import Session
from models.agent import Agent, AgentMCP, AgentTool
from models.ai_service import AIService
from models.silo import Silo
from models.output_parser import OutputParser
from models.mcp_config import MCPConfig
from models.system_one_service import SystemOneService
from schemas.export_schemas import (
    AgentExportFileSchema,
    ExportAgentA2ARefSchema,
    ExportAgentSchema,
    MCPConfigExportFileSchema,
)
from schemas.import_schemas import (
    ConflictMode,
    ValidateImportResponseSchema,
    ImportSummarySchema,
    ComponentType,
    ComponentPreviewItem,
    DependencyInfo,
    AgentImportPreviewSchema,
)
from core.export_constants import validate_export_version
from services.ai_service_import_service import AIServiceImportService
from services.silo_import_service import SiloImportService
from services.output_parser_import_service import OutputParserImportService
from services.mcp_config_import_service import MCPConfigImportService
from repositories.a2a_connection_repository import A2AConnectionRepository
from services.a2a_client.factory import build_offline_a2a_connection_service
from services.a2a_client.import_service import A2AConnectionImportService
from utils.error_handlers import AppError
from services.middleware_import_service import MiddlewareImportService
from repositories.agent_repository import AgentRepository
from services.system_one_porting import import_system_one_agent
from repositories.ai_service_repository import AIServiceRepository
from repositories.silo_repository import SiloRepository
from repositories.output_parser_repository import OutputParserRepository
from repositories.mcp_config_repository import MCPConfigRepository
from utils.schema_utils import sanitize_identifier
from utils.service_lifecycle import SERVICE_KIND_AI, RetiredServiceAssignmentError, ensure_assignable
import logging

logger = logging.getLogger(__name__)


def _a2a_import_fields(agent_schema: ExportAgentSchema) -> Dict[str, object]:
    """Build the A2A (Agent2Agent protocol) field kwargs for an imported agent.

    Single source of truth for FR-24 / AC-39: every A2A field is restored from
    the export file as-is, **except** ``a2a_enabled``, which is always forced
    to ``False``. An imported agent must be re-enabled for A2A explicitly by
    its new owner; it must never come back enabled just because it was enabled
    in the source app. Used identically by both ``Agent``/``OCRAgent``
    construction (as ``**kwargs``) and the ``OVERRIDE`` conflict-mode update
    path (via ``setattr``), so the two paths cannot silently drift apart.

    Args:
        agent_schema: The ``ExportAgentSchema`` parsed from the import file.

    Returns:
        Dict[str, object]: Keyword arguments / attribute names matching the
        ``Agent`` model's ``a2a_*`` columns.
    """
    return {
        "a2a_enabled": False,
        "a2a_card_visibility": agent_schema.a2a_card_visibility,
        "a2a_name_override": agent_schema.a2a_name_override,
        "a2a_description_override": agent_schema.a2a_description_override,
        "a2a_skill_tags": list(agent_schema.a2a_skill_tags or []),
        "a2a_examples": list(agent_schema.a2a_examples or []),
    }


class AgentImportService:
    """Service for importing Agents (configuration only)."""

    @staticmethod
    def _ensure_ai_service_assignable(
        service: AIService, existing_agent: Optional[Agent], conflict_mode: ConflictMode
    ) -> None:
        """Reject newly assigning a retired AI service (OVERRIDE may keep the agent's current one)."""
        current_id = (
            existing_agent.service_id
            if existing_agent is not None and conflict_mode == ConflictMode.OVERRIDE
            else None
        )
        try:
            ensure_assignable(service, current_id, "service_id", SERVICE_KIND_AI)
        except RetiredServiceAssignmentError as exc:
            raise ValueError(str(exc)) from exc

    def _find_ai_service_by_name(self, name: str, app_id: int) -> Optional[AIService]:
        """Resolve an AI service by name: the app's own first, then a system one (app_id NULL).

        Another app's services are never matched. When several services of the same scope share
        the name, the lowest service_id wins so the result is deterministic.
        """
        for scope in (AIService.app_id == app_id, AIService.app_id.is_(None)):
            service = (
                self.session.query(AIService)
                .filter(AIService.name == name, scope)
                .order_by(AIService.service_id)
                .first()
            )
            if service is not None:
                logger.info(
                    f"Resolved AI service by name '{name}' -> ID {service.service_id} "
                    f"({'system' if service.app_id is None else 'app'} service)"
                )
                return service
        return None

    def __init__(self, session: Session):
        """Initialize Agent import service.

        Args:
            session: SQLAlchemy database session
        """
        self.session = session

        # Import services for bundled dependencies
        self.ai_service_import = AIServiceImportService(session)
        self.silo_import = SiloImportService(session)
        self.parser_import = OutputParserImportService(session)
        self.mcp_import = MCPConfigImportService(session)
        self.a2a_import = A2AConnectionImportService(session)
        self.middleware_import = MiddlewareImportService(session)

    def get_by_name_and_app(
        self, name: str, app_id: int
    ) -> Optional[Agent]:
        """Get Agent by name and app ID.

        Args:
            name: Agent name
            app_id: App ID

        Returns:
            Optional[Agent]: Agent if found, None otherwise
        """
        return (
            self.session.query(Agent)
            .filter(Agent.name == name, Agent.app_id == app_id, Agent.visible_clause())
            .first()
        )

    def validate_import(
        self, export_data: AgentExportFileSchema, app_id: int
    ) -> ValidateImportResponseSchema:
        """Validate Agent import without importing.

        Args:
            export_data: Parsed export file
            app_id: Target app ID

        Returns:
            ValidateImportResponseSchema: Validation result
        """
        # Validate version
        validate_export_version(export_data.metadata.export_version)

        # Check for name conflict
        existing_agent = self.get_by_name_and_app(
            export_data.agent.name, app_id
        )

        warnings = []
        missing_dependencies = []
        requires_ai_service_selection = False

        # Check AI service dependency (MANDATORY)
        if export_data.agent.service_name:
            # If AI service is NOT bundled, require user selection
            if export_data.ai_service is None:
                requires_ai_service_selection = True
                warnings.append(
                    f"AI service '{export_data.agent.service_name}' not "
                    f"bundled. You must select an existing AI service."
                )
            else:
                #Bundled - validate it can be imported
                try:
                    from schemas.export_schemas import AIServiceExportFileSchema
                    
                    ai_service_export = AIServiceExportFileSchema(
                        metadata=export_data.metadata,
                        ai_service=export_data.ai_service
                    )
                    self.ai_service_import.validate_import(
                        ai_service_export, app_id
                    )
                except Exception as e:
                    warnings.append(
                        f"Bundled AI service validation issue: {e}"
                    )

        # Check optional dependencies
        if export_data.agent.silo_name and export_data.silo is None:
            existing_silo = (
                self.session.query(Silo)
                .filter(
                    Silo.name == export_data.agent.silo_name,
                    Silo.app_id == app_id,
                    SiloRepository.visible_clause(),
                )
                .first()
            )
            if not existing_silo:
                warnings.append(
                    f"Silo '{export_data.agent.silo_name}' not found. "
                    f"Agent will be created without silo."
                )

        if (
            export_data.agent.output_parser_name
            and export_data.output_parser is None
        ):
            existing_parser = (
                self.session.query(OutputParser)
                .filter(
                    OutputParser.name == export_data.agent.output_parser_name,
                    OutputParser.app_id == app_id,
                )
                .first()
            )
            if not existing_parser:
                warnings.append(
                    f"Output parser "
                    f"'{export_data.agent.output_parser_name}' not found. "
                    f"Agent will be created without output parser."
                )

        missing_system_one = self._missing_system_one_service(export_data, app_id)
        if missing_system_one:
            missing_dependencies.append(missing_system_one)

        return ValidateImportResponseSchema(
            component_type=ComponentType.AGENT,
            component_name=export_data.agent.name,
            has_conflict=existing_agent is not None,
            warnings=warnings,
            missing_dependencies=missing_dependencies,
            requires_ai_service_selection=requires_ai_service_selection,
        )

    def preview_import(
        self, export_data: AgentExportFileSchema, app_id: int
    ) -> AgentImportPreviewSchema:
        """Preview agent import without importing.

        Returns a structured breakdown of the export file contents
        with conflict detection, dependency info, and warnings.

        Args:
            export_data: Parsed export file
            app_id: Target app ID

        Returns:
            AgentImportPreviewSchema: Full preview of what will happen
        """
        validate_export_version(export_data.metadata.export_version)

        global_warnings = []
        dependencies = []

        # Preview the main agent
        existing_agent = self.get_by_name_and_app(
            export_data.agent.name, app_id
        )
        agent_preview = ComponentPreviewItem(
            component_type=ComponentType.AGENT,
            component_name=export_data.agent.name,
            bundled=True,
            has_conflict=existing_agent is not None,
            existing_id=(
                existing_agent.agent_id if existing_agent else None
            ),
        )

        # Preview AI service
        ai_service_preview = None
        requires_ai_service_selection = False
        if export_data.agent.service_name:
            if export_data.ai_service:
                ai_service_preview = ComponentPreviewItem(
                    component_type=ComponentType.AI_SERVICE,
                    component_name=export_data.ai_service.name,
                    bundled=True,
                    has_conflict=self._check_ai_service_conflict(
                        export_data.ai_service.name, app_id
                    ),
                    needs_api_key=True,
                    provider=export_data.ai_service.provider,
                )
            else:
                requires_ai_service_selection = True
                global_warnings.append(
                    f"AI service '{export_data.agent.service_name}' "
                    f"not bundled. You must select an existing one."
                )
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="ai_service",
                depends_on_name=export_data.agent.service_name,
                mandatory=True,
                bundled=export_data.ai_service is not None,
            ))

        # Preview silo
        silo_preview = None
        silo_emb_preview = None
        silo_parser_preview = None
        if export_data.silo:
            silo_preview = ComponentPreviewItem(
                component_type=ComponentType.SILO,
                component_name=export_data.silo.name,
                bundled=True,
                has_conflict=self._check_silo_conflict(
                    export_data.silo.name, app_id
                ),
            )
            if export_data.silo_embedding_service:
                silo_emb_preview = ComponentPreviewItem(
                    component_type=ComponentType.EMBEDDING_SERVICE,
                    component_name=(
                        export_data.silo_embedding_service.name
                    ),
                    bundled=True,
                    needs_api_key=True,
                    provider=(
                        export_data.silo_embedding_service.provider
                    ),
                )
            if export_data.silo_output_parser:
                silo_parser_preview = ComponentPreviewItem(
                    component_type=ComponentType.OUTPUT_PARSER,
                    component_name=(
                        export_data.silo_output_parser.name
                    ),
                    bundled=True,
                )
        if export_data.agent.silo_name:
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="silo",
                depends_on_name=export_data.agent.silo_name,
                mandatory=False,
                bundled=export_data.silo is not None,
            ))

        # Preview output parser
        parser_preview = None
        if export_data.output_parser:
            parser_preview = ComponentPreviewItem(
                component_type=ComponentType.OUTPUT_PARSER,
                component_name=export_data.output_parser.name,
                bundled=True,
            )
        if export_data.agent.output_parser_name:
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="output_parser",
                depends_on_name=(
                    export_data.agent.output_parser_name
                ),
                mandatory=False,
                bundled=export_data.output_parser is not None,
            ))

        # Preview MCP configs
        mcp_previews = []
        for mcp in export_data.mcp_configs:
            mcp_previews.append(ComponentPreviewItem(
                component_type=ComponentType.MCP_CONFIG,
                component_name=mcp.name,
                bundled=True,
            ))
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="mcp_config",
                depends_on_name=mcp.name,
                mandatory=False,
                bundled=True,
            ))

        # Preview A2A connections
        a2a_previews = []
        for a2a in export_data.a2a_connections:
            a2a_previews.append(self.a2a_import.preview_item(a2a, app_id))
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="a2a_connection",
                depends_on_name=a2a.name,
                mandatory=False,
                bundled=True,
            ))

        # Preview agent tools
        tool_previews = []
        for tool in export_data.agent_tools:
            tool_previews.append(ComponentPreviewItem(
                component_type=ComponentType.AGENT,
                component_name=tool.name,
                bundled=True,
            ))
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="agent",
                depends_on_name=tool.name,
                mandatory=False,
                bundled=True,
            ))

        if export_data.agent.type == "system_one_agent" and export_data.agent.system_one_service_name:
            missing_system_one = self._missing_system_one_service(export_data, app_id)
            if missing_system_one:
                global_warnings.append(missing_system_one)
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="system_one_service",
                depends_on_name=export_data.agent.system_one_service_name,
                mandatory=True,
                bundled=any(b.name == export_data.agent.system_one_service_name
                            for b in export_data.system_one_services),
            ))

        return AgentImportPreviewSchema(
            valid=True,
            export_version=(
                export_data.metadata.export_version
            ),
            agent=agent_preview,
            ai_service=ai_service_preview,
            silo=silo_preview,
            silo_embedding_service=silo_emb_preview,
            silo_output_parser=silo_parser_preview,
            output_parser=parser_preview,
            mcp_configs=mcp_previews,
            a2a_connections=a2a_previews,
            agent_tools=tool_previews,
            dependencies=dependencies,
            global_warnings=global_warnings,
            requires_ai_service_selection=(
                requires_ai_service_selection
            ),
        )

    def _missing_system_one_service(self, export_data: AgentExportFileSchema, app_id: int) -> Optional[str]:
        """Message when a System One agent's service is neither bundled nor in this app (the import would fail)."""
        name = export_data.agent.system_one_service_name
        if export_data.agent.type != "system_one_agent" or not name:
            return None
        if any(b.name == name for b in export_data.system_one_services):
            return None
        exists = (self.session.query(SystemOneService)
                  .filter(SystemOneService.name == name, SystemOneService.app_id == app_id).first())
        if exists:
            return None
        return f"System One service: {name} not found in this app and not bundled; create it before importing"

    def _check_ai_service_conflict(
        self, name: str, app_id: int
    ) -> bool:
        """Check if AI service with given name exists."""
        return (
            self.session.query(AIService)
            .filter(
                AIService.name == name,
                AIService.app_id == app_id,
            )
            .first()
            is not None
        )

    def _check_silo_conflict(
        self, name: str, app_id: int
    ) -> bool:
        """Check if silo with given name exists."""
        return (
            self.session.query(Silo)
            .filter(
                Silo.name == name,
                Silo.app_id == app_id,
                SiloRepository.visible_clause(),
            )
            .first()
            is not None
        )

    def import_agent(
        self,
        export_data: AgentExportFileSchema,
        app_id: int,
        conflict_mode: ConflictMode = ConflictMode.FAIL,
        new_name: Optional[str] = None,
        selected_ai_service_id: Optional[int] = None,
        selected_silo_id: Optional[int] = None,
        selected_output_parser_id: Optional[int] = None,
        ai_service_id_map: Optional[dict] = None,
        import_bundled_silo: bool = True,
        import_bundled_output_parser: bool = True,
        import_bundled_mcp_configs: bool = True,
        import_bundled_agent_tools: bool = True,
        middleware_id_map: Optional[Dict[str, int]] = None,
        system_one_service_id_map: Optional[dict] = None,
        import_bundled_a2a_connections: bool = True,
        a2a_connection_id_map: Optional[Dict[str, int]] = None,
    ) -> ImportSummarySchema:
        """Import Agent configuration.

        Important: Conversation history is NOT imported.

        Dependencies:
        - AI service (mandatory): Must be bundled or selected
        - Silo (optional): Bundled, existing, or selected
        - Output parser (optional): Bundled, existing, or selected
        - MCP configs (optional): Bundled or matched by name
        - Agent tools (optional): Bundled or matched by name

        Args:
            export_data: Parsed export file
            app_id: Target app ID
            conflict_mode: How to handle name conflicts
            new_name: New name if renaming
            selected_ai_service_id: User-selected AI service ID (if not
                bundled)
            selected_silo_id: User-selected silo ID (optional)
            selected_output_parser_id: User-selected parser ID (optional)
            ai_service_id_map: Mapping of original AI service names to new IDs
                (from full app import)

        Returns:
            ImportSummarySchema: Import result

        Raises:
            ValueError: If validation fails or mandatory dependencies missing
        """
        warnings = []

        # Validate version
        validate_export_version(export_data.metadata.export_version)

        # System One agents have no LLM service: they follow their own, shorter flow.
        if export_data.agent.type == "system_one_agent":
            return import_system_one_agent(
                self.session, export_data, app_id, conflict_mode, new_name,
                service_id_map=system_one_service_id_map,
                bundled_services=export_data.system_one_services,
            )

        # Step 0: Determine agent's final name (needed for dependency naming)
        agent_name = export_data.agent.name
        existing_agent = self.get_by_name_and_app(agent_name, app_id)

        if existing_agent:
            if conflict_mode == ConflictMode.FAIL:
                raise ValueError(f"Agent '{agent_name}' already exists")
            elif conflict_mode == ConflictMode.RENAME:
                if new_name:
                    agent_name = new_name
                else:
                    # Auto-generate unique name
                    base_name = agent_name
                    counter = 1
                    while self.get_by_name_and_app(agent_name, app_id):
                        agent_name = f"{base_name} ({counter})"
                        counter += 1
            # For OVERRIDE mode, keep original name
        elif new_name:
            # No conflict but user provided a custom name
            agent_name = new_name

        # Step 1: Import or resolve AI service (MANDATORY)
        service_id = None
        # Priority 1: Check ID map from full app import (already imported services)
        if ai_service_id_map and export_data.agent.service_name in ai_service_id_map:
            service_id = ai_service_id_map[export_data.agent.service_name]
            logger.info(
                f"Resolved AI service via ID map: '{export_data.agent.service_name}' -> ID {service_id}"
            )
        # Priority 2: User selected existing AI service
        elif selected_ai_service_id:
            service = AIServiceRepository.get_by_id(self.session, selected_ai_service_id)
            # System services (app_id NULL) are allowed; another app's services never are.
            if service is not None and service.app_id is not None and service.app_id != app_id:
                service = None
            if not service:
                raise ValueError(
                    f"Selected AI service {selected_ai_service_id} not found"
                )
            self._ensure_ai_service_assignable(service, existing_agent, conflict_mode)
            service_id = selected_ai_service_id
        # Priority 3: Try to find by name (for existing services)
        elif export_data.agent.service_name and not export_data.ai_service:
            service = self._find_ai_service_by_name(export_data.agent.service_name, app_id)
            if service:
                self._ensure_ai_service_assignable(service, existing_agent, conflict_mode)
                service_id = service.service_id
            else:
                raise ValueError(
                    f"AI service '{export_data.agent.service_name}' not "
                    f"found. Please select an AI service."
                )
        # Priority 4: Bundled AI service - import it (last resort for individual agent imports)
        elif export_data.ai_service:
            try:
                from schemas.export_schemas import AIServiceExportFileSchema
                
                ai_service_export = AIServiceExportFileSchema(
                    metadata=export_data.metadata,
                    ai_service=export_data.ai_service
                )
                # Use custom name: {original_name} {agent_name}
                ai_service_custom_name = f"{export_data.ai_service.name} {agent_name}"
                ai_import_result = self.ai_service_import.import_ai_service(
                    ai_service_export,
                    app_id,
                    conflict_mode=ConflictMode.RENAME,
                    new_name=ai_service_custom_name,
                )
                # Find the imported service by name
                imported_service = (
                    self.session.query(AIService)
                    .filter(
                        AIService.name == ai_import_result.component_name,
                        AIService.app_id == app_id,
                    )
                    .first()
                )
                if imported_service:
                    service_id = imported_service.service_id
                    warnings.extend(ai_import_result.warnings)
            except Exception as e:
                logger.error(f"Failed to import bundled AI service: {e}")
                raise ValueError(
                    f"Failed to import bundled AI service: {e}"
                )
        else:
            raise ValueError(
                "AI service is mandatory but not provided. Please bundle an AI service, "
                "select an existing one, or ensure it's available in the target app."
            )

        # Ensure we have a service_id
        if not service_id:
            raise ValueError("Failed to resolve AI service ID")

        # Step 2: Import or resolve Silo (OPTIONAL)
        silo_id = None
        if export_data.silo and import_bundled_silo:
            # Bundled silo - import it
            try:
                # Use custom name: {original_name} {agent_name}
                silo_custom_name = f"{export_data.silo.name} {agent_name}"
                
                # Create SiloExportFileSchema wrapper
                from schemas.export_schemas import (
                    SiloExportFileSchema,
                )
                silo_wrapper = SiloExportFileSchema(
                    metadata=export_data.metadata,
                    silo=export_data.silo,
                    embedding_service=(
                        export_data.silo_embedding_service
                    ),
                    output_parser=(
                        export_data.silo_output_parser
                    ),
                )
                
                silo_import_result = self.silo_import.import_silo(
                    silo_wrapper,
                    app_id,
                    conflict_mode=ConflictMode.RENAME,
                    new_name=silo_custom_name,
                )
                imported_silo = (
                    self.session.query(Silo)
                    .filter(
                        Silo.name == silo_import_result.component_name,
                        Silo.app_id == app_id,
                        SiloRepository.visible_clause(),
                    )
                    .first()
                )
                if imported_silo:
                    silo_id = imported_silo.silo_id
                    warnings.extend(silo_import_result.warnings)
            except Exception as e:
                logger.warning(f"Failed to import bundled silo: {e}")
                warnings.append(f"Failed to import bundled silo: {e}")
        elif selected_silo_id:
            # User selected existing silo
            silo = SiloRepository.get_by_id(selected_silo_id, self.session)
            if silo and silo.app_id == app_id and not SiloRepository.is_temp_silo(selected_silo_id, self.session):
                silo_id = selected_silo_id
            else:
                warnings.append(
                    f"Selected silo {selected_silo_id} not found"
                )
        elif export_data.agent.silo_name:
            # Try to find by name
            silo = (
                self.session.query(Silo)
                .filter(
                    Silo.name == export_data.agent.silo_name,
                    Silo.app_id == app_id,
                    SiloRepository.visible_clause(),
                )
                .first()
            )
            if silo:
                silo_id = silo.silo_id
            else:
                warnings.append(
                    f"Silo '{export_data.agent.silo_name}' not found. "
                    f"Agent created without silo."
                )

        # Step 3: Import or resolve Output Parser (OPTIONAL)
        parser_id = None
        if export_data.output_parser and import_bundled_output_parser:
            # Bundled parser - import it
            try:
                # Use custom name: {original_name} {agent_name}
                parser_custom_name = f"{export_data.output_parser.name} {agent_name}"
                parser_import_result = (
                    self.parser_import.import_output_parser(
                        export_data,
                        app_id,
                        conflict_mode=ConflictMode.RENAME,
                        new_name=parser_custom_name,
                    )
                )
                imported_parser = (
                    self.session.query(OutputParser)
                    .filter(
                        OutputParser.name
                        == parser_import_result.component_name,
                        OutputParser.app_id == app_id,
                    )
                    .first()
                )
                if imported_parser:
                    parser_id = imported_parser.parser_id
                    warnings.extend(parser_import_result.warnings)
            except Exception as e:
                logger.warning(f"Failed to import bundled parser: {e}")
                warnings.append(f"Failed to import bundled parser: {e}")
        elif selected_output_parser_id:
            # User selected existing parser
            parser_repo = OutputParserRepository()
            parser = parser_repo.get_by_id_and_app_id(
                self.session, selected_output_parser_id, app_id
            )
            if parser:
                parser_id = selected_output_parser_id
            else:
                warnings.append(
                    f"Selected parser {selected_output_parser_id} not found"
                )
        elif export_data.agent.output_parser_name:
            # Try to find by name
            parser = (
                self.session.query(OutputParser)
                .filter(
                    OutputParser.name
                    == export_data.agent.output_parser_name,
                    OutputParser.app_id == app_id,
                )
                .first()
            )
            if parser:
                parser_id = parser.parser_id
            else:
                warnings.append(
                    f"Output parser "
                    f"'{export_data.agent.output_parser_name}' not found. "
                    f"Agent created without parser."
                )

        # Step 4: Import bundled MCP configs
        imported_mcp_ids = {}
        _mcp_list = export_data.mcp_configs if import_bundled_mcp_configs else []
        for mcp_config in _mcp_list:
            try:
                mcp_file = MCPConfigExportFileSchema(
                    metadata=export_data.metadata,
                    mcp_config=mcp_config,
                )
                mcp_import_result = self.mcp_import.import_mcp_config(
                    mcp_file,
                    app_id,
                    ConflictMode.RENAME,
                )
                imported_mcp = (
                    self.session.query(MCPConfig)
                    .filter(
                        MCPConfig.name == mcp_import_result.component_name,
                        MCPConfig.app_id == app_id,
                    )
                    .first()
                )
                if imported_mcp:
                    imported_mcp_ids[mcp_config.name] = (
                        imported_mcp.config_id
                    )
                    warnings.extend(mcp_import_result.warnings)
            except Exception as e:
                logger.warning(f"Failed to import MCP config: {e}")
                warnings.append(f"Failed to import MCP config: {e}")

        # Step 4b: Import bundled A2A connections (an existing same-name one is linked, never overwritten)
        imported_a2a_ids: Dict[str, int] = dict(a2a_connection_id_map or {})
        _a2a_list = export_data.a2a_connections if import_bundled_a2a_connections else []
        for a2a_item in _a2a_list:
            try:
                a2a_id, a2a_warnings = self.a2a_import.import_or_link(a2a_item, app_id)
                imported_a2a_ids[a2a_item.name] = a2a_id
                warnings.extend(a2a_warnings)
            except Exception as e:
                logger.warning("Failed to import A2A connection: %s", type(e).__name__)
                reason = e.message if isinstance(e, AppError) else "unexpected error"
                warnings.append(f"Failed to import A2A connection '{a2a_item.name}': {reason}")

        # Step 5: Import bundled agent tools
        imported_tool_ids = {}
        tool_renames: Dict[str, str] = {}
        _tool_list = export_data.agent_tools if import_bundled_agent_tools else []
        for tool_agent in _tool_list:
            try:
                # Create a minimal export file for the tool agent
                from schemas.export_schemas import (
                    AgentExportFileSchema,
                    ExportMetadataSchema,
                )

                tool_export_data = AgentExportFileSchema(
                    metadata=export_data.metadata,
                    agent=tool_agent,
                    ai_service=export_data.ai_service,  # Share AI service
                    middlewares=export_data.middlewares,
                    system_one_services=export_data.system_one_services,
                )
                tool_import_result = self.import_agent(
                    tool_export_data,
                    app_id,
                    ConflictMode.RENAME,
                    selected_ai_service_id=service_id,
                    a2a_connection_id_map=imported_a2a_ids,
                )
                imported_tool = (
                    self.session.query(Agent)
                    .filter(
                        Agent.name == tool_import_result.component_name,
                        Agent.app_id == app_id,
                        Agent.visible_clause(),
                    )
                    .first()
                )
                if imported_tool:
                    imported_tool_ids[tool_agent.name] = (
                        imported_tool.agent_id
                    )
                    tool_renames[sanitize_identifier(tool_agent.name)] = sanitize_identifier(imported_tool.name)
                    warnings.extend(tool_import_result.warnings)
            except Exception as e:
                logger.warning(f"Failed to import tool agent: {e}")
                warnings.append(f"Failed to import tool agent: {e}")

        # Step 5b: Middlewares (imported with the full app, or bundled with the agent).
        # Approval rules follow tool agents that were renamed on import.
        middleware_ids = self._resolve_middlewares(
            export_data, app_id, middleware_id_map, ai_service_id_map, tool_renames, warnings
        )

        # Step 6: Handle existing agent (name already resolved in Step 0)
        if existing_agent and conflict_mode == ConflictMode.RENAME:
            warnings.append(
                f"Agent renamed to '{agent_name}' to avoid conflict"
            )
        
        if existing_agent and conflict_mode == ConflictMode.OVERRIDE:
                # Update existing agent configuration
                existing_agent.description = export_data.agent.description
                existing_agent.system_prompt = (
                    export_data.agent.system_prompt
                )
                existing_agent.prompt_template = (
                    export_data.agent.prompt_template
                )
                existing_agent.service_id = service_id
                existing_agent.silo_id = silo_id
                existing_agent.output_parser_id = parser_id
                existing_agent.has_memory = export_data.agent.has_memory
                existing_agent.is_tool = bool(export_data.agent.is_tool)
                existing_agent.skill_router_enabled = bool(
                    export_data.agent.skill_router_enabled
                )
                existing_agent.memory_max_messages = (
                    export_data.agent.memory_max_messages
                )
                existing_agent.memory_max_tokens = (
                    export_data.agent.memory_max_tokens
                )
                existing_agent.memory_summarize_threshold = (
                    export_data.agent.memory_summarize_threshold
                )
                existing_agent.temperature = export_data.agent.temperature
                if export_data.agent.is_tool is not None:
                    existing_agent.is_tool = export_data.agent.is_tool

                # Restore A2A fields (FR-24, AC-39) via the shared helper, so
                # this path and the create paths below can never drift apart
                # on the "always force a2a_enabled=False" rule.
                was_a2a_enabled = existing_agent.a2a_enabled
                for field_name, value in _a2a_import_fields(export_data.agent).items():
                    setattr(existing_agent, field_name, value)
                if was_a2a_enabled:
                    warnings.append(
                        "A2A exposure disabled by import; re-enable it in the "
                        "agent settings."
                    )

                # Update OCR-specific fields if present
                if hasattr(existing_agent, 'vision_system_prompt'):
                    existing_agent.vision_system_prompt = (
                        export_data.agent.vision_system_prompt
                    )
                if hasattr(existing_agent, 'text_system_prompt'):
                    existing_agent.text_system_prompt = (
                        export_data.agent.text_system_prompt
                    )

                # Update tool associations
                self._update_agent_tools(
                    existing_agent.agent_id,
                    export_data.agent.agent_tool_refs,
                    imported_tool_ids,
                    app_id,
                )

                # Update MCP associations
                self._update_agent_mcps(
                    existing_agent.agent_id,
                    export_data.agent.agent_mcp_refs,
                    imported_mcp_ids,
                    app_id,
                )

                # Update A2A connection links (same-name connections of the target App only)
                self._update_agent_a2a_connections(
                    existing_agent.agent_id,
                    export_data.agent.agent_a2a_refs,
                    imported_a2a_ids,
                    app_id,
                    warnings,
                    replace=True,
                )

                if export_data.agent.middleware_names:
                    self._attach_middlewares(existing_agent, middleware_ids, warnings)
                self.session.commit()
                warnings.append(
                    "Existing agent configuration updated. "
                    "Conversation history preserved."
                )

                return ImportSummarySchema(
                    component_type=ComponentType.AGENT,
                    component_id=existing_agent.agent_id,
                    component_name=agent_name,
                    mode=conflict_mode,
                    created=False,
                    conflict_detected=True,
                    warnings=warnings,
                    next_steps=[
                        "Review updated agent configuration",
                    ],
                )

        # Step 7: Create new agent
        # Determine agent type based on OCR fields
        agent_type = "agent"
        if export_data.agent.vision_system_prompt or export_data.agent.text_system_prompt:
            agent_type = "ocr_agent"
        
        if agent_type == "ocr_agent":
            # Import OCRAgent model
            from models.ocr_agent import OCRAgent
            
            # Resolve vision service if specified
            vision_service_id = None
            if export_data.agent.vision_service_name:
                vision_service = self._find_ai_service_by_name(
                    export_data.agent.vision_service_name, app_id
                )
                if vision_service:
                    # New agent only, so any retired service is a new assignment.
                    try:
                        ensure_assignable(vision_service, None, "vision_service_id", SERVICE_KIND_AI)
                    except RetiredServiceAssignmentError as exc:
                        raise ValueError(str(exc)) from exc
                    vision_service_id = vision_service.service_id
            
            new_agent = OCRAgent(
                app_id=app_id,
                name=agent_name,
                description=export_data.agent.description,
                system_prompt=export_data.agent.system_prompt,
                prompt_template=export_data.agent.prompt_template,
                service_id=service_id,
                silo_id=silo_id,
                output_parser_id=parser_id,
                has_memory=export_data.agent.has_memory,
                skill_router_enabled=bool(export_data.agent.skill_router_enabled),
                memory_max_messages=export_data.agent.memory_max_messages,
                memory_max_tokens=export_data.agent.memory_max_tokens,
                memory_summarize_threshold=(
                    export_data.agent.memory_summarize_threshold
                ),
                temperature=export_data.agent.temperature,
                vision_service_id=vision_service_id,
                vision_system_prompt=export_data.agent.vision_system_prompt,
                text_system_prompt=export_data.agent.text_system_prompt,
                create_date=datetime.now(),
                request_count=0,
                is_tool=bool(export_data.agent.is_tool),  # None (old files): False
                # A2A fields restored (FR-24, AC-39) via the shared helper;
                # a2a_enabled is always forced to False there.
                **_a2a_import_fields(export_data.agent),
            )
        else:
            new_agent = Agent(
                app_id=app_id,
                name=agent_name,
                description=export_data.agent.description,
                system_prompt=export_data.agent.system_prompt,
                prompt_template=export_data.agent.prompt_template,
                service_id=service_id,
                silo_id=silo_id,
                output_parser_id=parser_id,
                has_memory=export_data.agent.has_memory,
                skill_router_enabled=bool(export_data.agent.skill_router_enabled),
                memory_max_messages=export_data.agent.memory_max_messages,
                memory_max_tokens=export_data.agent.memory_max_tokens,
                memory_summarize_threshold=(
                    export_data.agent.memory_summarize_threshold
                ),
                temperature=export_data.agent.temperature,
                create_date=datetime.now(),
                request_count=0,
                is_tool=bool(export_data.agent.is_tool),  # None (old files): False
                type="agent",
                # A2A fields restored (FR-24, AC-39) via the shared helper;
                # a2a_enabled is always forced to False there.
                **_a2a_import_fields(export_data.agent),
            )

        self.session.add(new_agent)
        self.session.flush()

        # Step 8: Create tool associations
        self._update_agent_tools(
            new_agent.agent_id,
            export_data.agent.agent_tool_refs,
            imported_tool_ids,
            app_id,
        )

        # Step 9: Create MCP associations
        self._update_agent_mcps(
            new_agent.agent_id,
            export_data.agent.agent_mcp_refs,
            imported_mcp_ids,
            app_id,
        )

        # Step 9b: A2A connection links
        self._update_agent_a2a_connections(
            new_agent.agent_id,
            export_data.agent.agent_a2a_refs,
            imported_a2a_ids,
            app_id,
            warnings,
        )

        # Step 10: Middlewares
        if middleware_ids:
            self._attach_middlewares(new_agent, middleware_ids, warnings)
        self.session.commit()

        return ImportSummarySchema(
            component_type=ComponentType.AGENT,
            component_id=new_agent.agent_id,
            component_name=agent_name,
            mode=conflict_mode,
            created=True,
            conflict_detected=existing_agent is not None,
            warnings=warnings,
            next_steps=[
                "Configure AI service API key if needed",
            ],
        )

    def _resolve_middlewares(
        self,
        export_data: AgentExportFileSchema,
        app_id: int,
        middleware_id_map: Optional[Dict[str, int]],
        ai_service_id_map: Optional[dict],
        tool_renames: Dict[str, str],
        warnings: List[str],
    ) -> List[int]:
        """Ids of the agent's middlewares in the target app, in the agent's order."""
        names = export_data.agent.middleware_names
        if not names:
            return []
        if middleware_id_map is not None:
            ids = [middleware_id_map[name] for name in names if name in middleware_id_map]
            warnings.extend(
                f"Middleware '{name}' was not imported; agent '{export_data.agent.name}' runs without it"
                for name in names if name not in middleware_id_map
            )
            return ids
        ids, middleware_warnings = self.middleware_import.import_for_agent(
            export_data.middlewares, names, app_id, ai_service_id_map, tool_renames
        )
        warnings.extend(middleware_warnings)
        return ids

    def _attach_middlewares(self, agent: Agent, middleware_ids: List[int], warnings: List[str]) -> None:
        """Attach middlewares, skipping those the agent cannot take (repeated type, approval without memory)."""
        from models.middleware import Middleware, MiddlewareType
        from services.agent_service import AgentService

        middlewares = {
            m.middleware_id: m
            for m in self.session.query(Middleware).filter(Middleware.middleware_id.in_(middleware_ids))
        }
        accepted, seen_types = [], set()
        for middleware_id in dict.fromkeys(middleware_ids):
            middleware = middlewares.get(middleware_id)
            if middleware is None:
                continue
            if middleware.middleware_type in seen_types:
                warnings.append(f"Middleware '{middleware.name}' skipped: the agent already has one of its type")
                continue
            if middleware.middleware_type == MiddlewareType.HUMAN_IN_THE_LOOP and not agent.has_memory:
                warnings.append(f"Middleware '{middleware.name}' skipped: human approval needs conversation memory")
                continue
            seen_types.add(middleware.middleware_type)
            accepted.append(middleware_id)
        AgentService().update_agent_middlewares(self.session, agent.agent_id, accepted)

    def _update_agent_tools(
        self,
        agent_id: int,
        tool_refs: List,
        imported_tool_ids: Dict[str, int],
        app_id: int,
    ):
        """Update agent tool associations."""
        # Remove existing associations
        existing_assocs = AgentRepository.get_agent_tool_associations(
            self.session, agent_id
        )
        for assoc in existing_assocs:
            AgentRepository.delete_agent_tool_association(
                self.session, assoc
            )

        # Create new associations
        for tool_ref in tool_refs:
            tool_id = None

            # Check if tool was imported
            if tool_ref.tool_agent_name in imported_tool_ids:
                tool_id = imported_tool_ids[tool_ref.tool_agent_name]
            else:
                # Try to find by name
                tool_agent = (
                    self.session.query(Agent)
                    .filter(
                        Agent.name == tool_ref.tool_agent_name,
                        Agent.app_id == app_id,
                        Agent.visible_clause(),
                    )
                    .first()
                )
                if tool_agent:
                    tool_id = tool_agent.agent_id

            if tool_id:
                AgentRepository.create_agent_tool_association(
                    self.session, agent_id, tool_id
                )

    def _update_agent_a2a_connections(
        self,
        agent_id: int,
        a2a_refs: List[ExportAgentA2ARefSchema],
        imported_a2a_ids: Dict[str, int],
        app_id: int,
        warnings: List[str],
        replace: bool = False,
    ) -> None:
        """Link an agent to A2A connections by name: an imported one, else an existing one of the target App.

        The ids go through the connection service (``link_to_agent``), the single owner of the same-App rule,
        so a name that only exists in another App can never be linked. ``replace`` (an overridden agent) also
        applies an empty list, clearing the old links.
        """
        ids: List[int] = []
        for ref in a2a_refs:
            conn_id = imported_a2a_ids.get(ref.connection_name)
            if conn_id is None:
                existing = A2AConnectionRepository.get_by_name(
                    self.session, app_id, ref.connection_name
                )
                conn_id = existing.id if existing is not None else None
            if conn_id is None:
                warnings.append(
                    f"A2A connection '{ref.connection_name}' not found. Agent created without that link."
                )
            else:
                ids.append(conn_id)
        if not ids and not replace:
            return
        try:
            build_offline_a2a_connection_service(self.session).apply_links(agent_id, ids)
        except Exception as e:  # noqa: BLE001 - a link failure must not abort the agent import
            logger.warning("Failed to link A2A connections: %s", type(e).__name__)
            warnings.append("The A2A connection links of the agent could not be applied.")

    def _update_agent_mcps(
        self,
        agent_id: int,
        mcp_refs: List,
        imported_mcp_ids: Dict[str, int],
        app_id: int,
    ):
        """Update agent MCP associations."""
        # Remove existing associations
        existing_assocs = AgentRepository.get_agent_mcp_associations(
            self.session, agent_id
        )
        for assoc in existing_assocs:
            AgentRepository.delete_agent_mcp_association(
                self.session, assoc
            )

        # Create new associations
        for mcp_ref in mcp_refs:
            mcp_id = None

            # Check if MCP was imported
            if mcp_ref.mcp_name in imported_mcp_ids:
                mcp_id = imported_mcp_ids[mcp_ref.mcp_name]
            else:
                # Try to find by name
                mcp_config = (
                    self.session.query(MCPConfig)
                    .filter(
                        MCPConfig.name == mcp_ref.mcp_name,
                        MCPConfig.app_id == app_id,
                    )
                    .first()
                )
                if mcp_config:
                    mcp_id = mcp_config.config_id

            if mcp_id:
                AgentRepository.create_agent_mcp_association(
                    self.session, agent_id, mcp_id
                )
