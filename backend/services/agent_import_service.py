"""Service for importing Agents with dependency selection."""

from typing import Optional, List, Dict
from datetime import datetime
from sqlalchemy.orm import Session
from models.agent import Agent, AgentMCP, AgentTool
from models.ai_service import AIService
from models.ocr_agent import OCRAgent
from models.output_parser import OutputParser
from models.mcp_config import MCPConfig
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
    AgentSiloPreviewSchema,
)
from core.export_constants import validate_export_version
from services.ai_service_import_service import AIServiceImportService
from services.silo_import_service import SiloImportService
from services.agent_silo_transfer import (
    AgentSiloEntry,
    AgentSiloImporter,
    attach_silos,
    fixed_filters_import_warning,
    is_ocr_export,
    keep_fixed_filters_applicable,
    safe_reason,
    silo_entries,
    silo_list_warnings,
    silos_not_found_warning,
)
from services.output_parser_import_service import OutputParserImportService
from services.mcp_config_import_service import MCPConfigImportService
from repositories.a2a_connection_repository import A2AConnectionRepository
from services.a2a_client.factory import build_offline_a2a_connection_service
from services.a2a_client.import_service import A2AConnectionImportService
from utils.error_handlers import AppError
from services.middleware_import_service import MiddlewareImportService
from repositories.agent_repository import AgentRepository
from repositories.ai_service_repository import AIServiceRepository
from repositories.silo_repository import SiloRepository
from repositories.output_parser_repository import OutputParserRepository
from repositories.mcp_config_repository import MCPConfigRepository
from utils.platform_tool_names import is_platform_tool_name, platform_name_message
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


def _reserved_name_warning(name: str, new_name: str, verb: str) -> str:
    return f"Agent '{name}' {verb} imported as '{new_name}': the name is a platform tool's"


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
        self.agent_silos = AgentSiloImporter(session, self.silo_import)
        self.parser_import = OutputParserImportService(session)
        self.mcp_import = MCPConfigImportService(session)
        self.a2a_import = A2AConnectionImportService(session)
        self.middleware_import = MiddlewareImportService(session)
        # (app_id, name in the file) -> agent id, of agents renamed because their name is a platform tool's.
        self._renamed_reserved: Dict[tuple, int] = {}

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

    def _free_agent_name(self, reserved: str, app_id: int) -> str:
        name, counter = f"{reserved} (agent)", 1
        while self.get_by_name_and_app(name, app_id):
            counter += 1
            name = f"{reserved} (agent {counter})"
        return name

    def _reserved_name_warnings(self, name: str, app_id: int, existing_agent: Optional[Agent]) -> List[str]:
        """What a preview says of the rename an import does. An agent of that name is overridden or renamed anyway."""
        if existing_agent is not None or not is_platform_tool_name(name):
            return []
        return [_reserved_name_warning(name, self._free_agent_name(name, app_id), "will be")]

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
        warnings.extend(self._reserved_name_warnings(export_data.agent.name, app_id, existing_agent))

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
        warnings.extend(silo_list_warnings(export_data))
        entries = [] if is_ocr_export(export_data.agent) else silo_entries(export_data)
        existing_silos = self._silo_ids_by_name(entries, app_id)
        not_found = [f"'{e.name}'" for e in entries if e.silo is None and e.name not in existing_silos]
        if not_found:
            warnings.append(silos_not_found_warning(not_found, "will be"))
        warnings.extend(self._fixed_filter_warnings(export_data, existing_agent))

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
        global_warnings.extend(self._reserved_name_warnings(export_data.agent.name, app_id, existing_agent))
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

        # Preview silos
        silo_previews = []
        global_warnings.extend(silo_list_warnings(export_data))
        entries = [] if is_ocr_export(export_data.agent) else silo_entries(export_data)
        existing_silos = self._silo_ids_by_name(entries, app_id)
        for index, entry in enumerate(entries):
            resolved_id = existing_silos.get(entry.name)
            silo_dependencies = self._preview_silo_dependencies(entry)
            silo_previews.append(AgentSiloPreviewSchema(
                index=index,
                name=entry.name,
                bundled=entry.silo is not None,
                resolved_id=resolved_id,
                can_get_files=entry.can_get_files,
                dependencies=silo_dependencies,
            ))
            dependencies.append(DependencyInfo(
                source_type="agent",
                source_name=export_data.agent.name,
                depends_on_type="silo",
                depends_on_name=entry.name,
                mandatory=False,
                bundled=entry.silo is not None,
            ))
        global_warnings.extend(self._fixed_filter_warnings(export_data, existing_agent))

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

        return AgentImportPreviewSchema(
            valid=True,
            export_version=(
                export_data.metadata.export_version
            ),
            agent=agent_preview,
            ai_service=ai_service_preview,
            silos=silo_previews,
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

    def _silo_ids_by_name(self, entries: List[AgentSiloEntry], app_id: int) -> Dict[str, int]:
        names = [entry.name for entry in entries if entry.name]
        return SiloRepository.get_visible_ids_by_names(names, app_id, self.session) if names else {}

    @staticmethod
    def _fixed_filter_warnings(export_data: AgentExportFileSchema, existing_agent: Optional[Agent]) -> List[str]:
        """Before an import, when its conflict mode is not known yet: what the fixed filters of the file mean."""
        warnings = []
        agent = export_data.agent
        if agent.has_fixed_filters and existing_agent is not None and existing_agent.rag_fixed_filters:
            warnings.append(
                f"Agent '{agent.name}' had fixed filters where it was exported. They are not in the file. Imported "
                f"as a new agent it has no access filter: set them again before using it. Overriding the existing "
                f"agent keeps the filters it has, and attaches no silo if they cannot be applied to all of them."
            )
        elif agent.has_fixed_filters:
            warnings.append(fixed_filters_import_warning(agent.name, keeps_own_filters=False))
        # Tool agents are always imported as new ones.
        warnings.extend(
            fixed_filters_import_warning(tool.name, keeps_own_filters=False)
            for tool in export_data.agent_tools
            if tool.has_fixed_filters
        )
        return warnings

    @staticmethod
    def _preview_silo_dependencies(entry: AgentSiloEntry) -> List[ComponentPreviewItem]:
        """The embedding service and metadata definition of a bundled silo definition."""
        if entry.silo is None:
            return []
        items = []
        for component_type, referenced_name, bundled in (
            (ComponentType.EMBEDDING_SERVICE, entry.silo.embedding_service_name, entry.embedding_service),
            (ComponentType.OUTPUT_PARSER, entry.silo.metadata_definition_name, entry.output_parser),
        ):
            if bundled is None and not referenced_name:
                continue
            is_service = component_type == ComponentType.EMBEDDING_SERVICE
            items.append(ComponentPreviewItem(
                component_type=component_type,
                component_name=bundled.name if bundled is not None else referenced_name,
                bundled=bundled is not None,
                needs_api_key=is_service and bundled is not None,
                provider=bundled.provider if is_service and bundled is not None else None,
            ))
        return items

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
        import_bundled_a2a_connections: bool = True,
        a2a_connection_id_map: Optional[Dict[str, int]] = None,
        silo_selection: Optional[Dict[int, int]] = None,
        silo_id_map: Optional[Dict[str, int]] = None,
    ) -> ImportSummarySchema:
        """Import Agent configuration.

        Important: Conversation history is NOT imported.

        Dependencies:
        - AI service (mandatory): Must be bundled or selected
        - Silos (optional): Selected, bundled, or existing, each one on its own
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
            selected_silo_id: User-selected ID for the first silo (optional; ignored
                when the file bundles that silo)
            selected_output_parser_id: User-selected parser ID (optional)
            ai_service_id_map: Mapping of original AI service names to new IDs
                (from full app import)
            silo_selection: Position of a silo in the file -> user-selected silo ID,
                used instead of the silo of the file
            silo_id_map: Mapping of original silo names to new IDs (from full app
                import); when given, silos are not looked up by name

        Returns:
            ImportSummarySchema: Import result

        Raises:
            ValueError: If validation fails or mandatory dependencies missing
        """
        warnings = []

        # Validate version
        validate_export_version(export_data.metadata.export_version)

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

        # A new agent may not take a platform tool's name; an override keeps the name of its agent.
        reserved_name = None
        keeps_name = existing_agent is not None and conflict_mode == ConflictMode.OVERRIDE
        if not keeps_name and is_platform_tool_name(agent_name):
            if agent_name == new_name:
                raise ValueError(platform_name_message(agent_name))
            reserved_name, agent_name = agent_name, self._free_agent_name(agent_name, app_id)
            warnings.append(_reserved_name_warning(reserved_name, agent_name, "was"))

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

        # Step 2: Import or resolve the Silos (OPTIONAL)
        entries = silo_entries(export_data)
        selections = dict(silo_selection or {})
        overriding = existing_agent is not None and conflict_mode == ConflictMode.OVERRIDE
        is_ocr = isinstance(existing_agent, OCRAgent) if overriding else is_ocr_export(export_data.agent)
        silos: Dict[int, Optional[bool]] = {}
        created_silos: Dict[int, str] = {}
        if not is_ocr:
            warnings.extend(silo_list_warnings(export_data))
            silos = self.agent_silos.resolve(
                entries,
                export_data.metadata,
                app_id,
                agent_name,
                warnings,
                selections,
                first_silo_id=selected_silo_id,
                import_bundled=import_bundled_silo,
                silo_id_map=silo_id_map,
                created=created_silos,
            )
        elif entries or selections or selected_silo_id:
            warnings.append("OCR agents have no silos; the agent was imported without them.")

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
                logger.warning("Failed to import bundled parser: %s", type(e).__name__)
                warnings.append(f"Failed to import bundled parser: {safe_reason(e)}")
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
                logger.warning("Failed to import MCP config: %s", type(e).__name__)
                warnings.append(f"Failed to import MCP config: {safe_reason(e)}")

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
                logger.warning("Failed to import tool agent: %s", type(e).__name__)
                warnings.append(f"Failed to import tool agent '{tool_agent.name}': {safe_reason(e)}")

        # Step 5b: Middlewares (imported with the full app, or bundled with the agent).
        # Approval rules follow tool agents that were renamed on import.
        middleware_ids = self._resolve_middlewares(
            export_data, app_id, middleware_id_map, ai_service_id_map, tool_renames, warnings
        )

        # Step 6: Handle existing agent (name already resolved in Step 0)
        if export_data.agent.has_fixed_filters:
            warnings.append(fixed_filters_import_warning(
                agent_name, keeps_own_filters=overriding and bool(existing_agent.rag_fixed_filters)
            ))
        if existing_agent and conflict_mode == ConflictMode.RENAME:
            warnings.append(
                f"Agent renamed to '{agent_name}' to avoid conflict"
            )
        
        if existing_agent and conflict_mode == ConflictMode.OVERRIDE:
                # Update existing agent configuration
                # Same lock as a save of the agent: the stored fixed filters must fit the silos it ends with.
                AgentRepository.lock_for_update(self.session, existing_agent)
                silos = keep_fixed_filters_applicable(
                    self.session, existing_agent, silos, warnings, created_silos
                )
                existing_agent.description = export_data.agent.description
                existing_agent.system_prompt = (
                    export_data.agent.system_prompt
                )
                existing_agent.prompt_template = (
                    export_data.agent.prompt_template
                )
                existing_agent.service_id = service_id
                attach_silos(existing_agent, silos, warnings)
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
                previous_tools = [
                    assoc.tool
                    for assoc in AgentRepository.get_agent_tool_associations(self.session, existing_agent.agent_id)
                    if assoc.tool
                ]
                tool_ids = self._update_agent_tools(
                    existing_agent.agent_id,
                    export_data.agent.agent_tool_refs,
                    imported_tool_ids,
                    app_id,
                )
                self._warn_replaced_filtered_tools(agent_name, previous_tools, tool_ids, warnings)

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
                is_tool=bool(export_data.agent.is_tool),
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
                is_tool=bool(export_data.agent.is_tool),
                type="agent",
                # A2A fields restored (FR-24, AC-39) via the shared helper;
                # a2a_enabled is always forced to False there.
                **_a2a_import_fields(export_data.agent),
            )

        attach_silos(new_agent, silos, warnings)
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

        if reserved_name:
            self._renamed_reserved[(app_id, reserved_name)] = new_agent.agent_id
            if middleware_id_map is not None:  # a full App import: its rules came first, with the file's names
                from services.middleware_service import MiddlewareService

                MiddlewareService.rename_tool_in_approval_rules(
                    self.session, app_id, sanitize_identifier(reserved_name), sanitize_identifier(agent_name),
                    only_ids=set(middleware_id_map.values()),  # the imported rules: not those of other agents
                )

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
    ) -> List[int]:
        """Update agent tool associations; returns the ids of the linked tool agents."""
        # Remove existing associations
        existing_assocs = AgentRepository.get_agent_tool_associations(
            self.session, agent_id
        )
        for assoc in existing_assocs:
            AgentRepository.delete_agent_tool_association(
                self.session, assoc
            )

        # Create new associations
        tool_ids = []
        for tool_ref in tool_refs:
            tool_id = None

            # Check if tool was imported
            if tool_ref.tool_agent_name in imported_tool_ids:
                tool_id = imported_tool_ids[tool_ref.tool_agent_name]
            elif (app_id, tool_ref.tool_agent_name) in self._renamed_reserved:
                tool_id = self._renamed_reserved[(app_id, tool_ref.tool_agent_name)]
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
                tool_ids.append(tool_id)
        return tool_ids

    def _warn_replaced_filtered_tools(
        self, agent_name: str, previous_tools: List[Agent], tool_ids: List[int], warnings: List[str]
    ) -> None:
        """An override links copies of the tool agents. A copy has none of the stored fixed filters, and its "get files"
        settings are those of the file."""
        previous_ids = {tool.agent_id for tool in previous_tools}
        added = [self.session.get(Agent, tool_id) for tool_id in tool_ids if tool_id not in previous_ids]
        for tool in previous_tools:
            if tool.agent_id in tool_ids:
                continue
            turned_off = {link.silo_id for link in tool.silo_associations if not link.can_get_files}
            warnings.extend(
                f"Agent '{agent_name}' no longer uses agent '{tool.name}'. It now uses '{copy.name}', which can get "
                f"files from silo '{link.silo.name}', turned off in '{tool.name}'."
                for copy in added for link in copy.silo_associations
                if link.can_get_files and link.silo_id in turned_off
            )
        unfiltered = ", ".join(f"'{tool.name}'" for tool in added if not tool.rag_fixed_filters)
        if not unfiltered:
            return
        warnings.extend(
            f"Agent '{agent_name}' no longer uses agent '{tool.name}', which has fixed filters. It now uses "
            f"{unfiltered}, without them: set them there or link '{tool.name}' again."
            for tool in previous_tools
            if tool.rag_fixed_filters and tool.agent_id not in tool_ids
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
