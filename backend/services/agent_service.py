from typing import Union, List, Dict, Any, Optional, Set, Tuple
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session
from models.agent import Agent, DEFAULT_AGENT_TEMPERATURE, DEFAULT_MEMORY_SUMMARIZE_THRESHOLD, DEFAULT_PROMPT_TEMPLATE
from models.ocr_agent import OCRAgent
from models.system_one_agent import SystemOneAgent
from schemas.agent_schemas import AgentListItemSchema, AgentDetailSchema
from repositories.agent_repository import AgentRepository
from repositories.skill_repository import SkillRepository
from services.metadata_values_cache_service import MetadataValuesCacheService
from repositories.middleware_repository import MiddlewareRepository
from models.middleware import AgentMiddleware, MiddlewareType
from repositories.app_repository import AppRepository
from services.a2a_server.lifecycle_service import schedule_owner_purge
from services.service_lifecycle_service import ServiceLifecycleService
from utils import a2a_config
from repositories.system_one_service_repository import SystemOneServiceRepository
from schemas.system_one_schemas import DEFAULT_MAX_STATE_CHARS, MAX_STATE_CHARS_ERROR, MIN_MAX_STATE_CHARS, QuestionList, questions_error_message
from services.system_one_state import MIN_TEXT_ROOM_CHARS, question_overhead_chars
from utils.logger import get_logger
from types import SimpleNamespace

logger = get_logger(__name__)


def _typed_attr(obj, name: str, expected_type, default=None):
    """Read an optional ORM attribute without leaking dynamic mock values."""
    value = getattr(obj, name, None)
    if value is None:
        return default
    return value if isinstance(value, expected_type) else default


def _build_a2a_urls(app_slug: Optional[str], agent_id: int) -> tuple[Optional[str], Optional[str]]:
    """Return (card_url, rpc_url) for the agent, or (None, None) if the app has no slug.

    Uses the no-request public base URL fallback (FR-11): the ``A2A_PUBLIC_BASE_URL``
    env var, else ``FRONTEND_URL``. The internal agent API has no inbound A2A request
    to fall back to, unlike the A2A router itself.

    ``app_slug``/``agent_id`` are validated with ``isinstance`` (not just truthiness)
    so a non-string/non-int value — e.g. a ``MagicMock`` attribute in a unit test
    that doesn't stub the App lookup — is treated as "no slug" instead of being
    passed into ``urllib.parse.quote``, which only accepts str/bytes.
    """
    if not isinstance(app_slug, str) or not app_slug:
        return None, None
    if not isinstance(agent_id, int) or not agent_id:
        return None, None
    base = a2a_config.public_base_url()
    if not base:
        return None, None
    return (
        a2a_config.agent_card_url(base, app_slug, agent_id),
        a2a_config.agent_rpc_url(base, app_slug, agent_id),
    )


def _serialize_marketplace_profile(profile) -> Optional[Dict[str, Any]]:
    """Serialize an AgentMarketplaceProfile to a dict for schema response."""
    if not profile:
        return None
    published_at = profile.published_at.isoformat() if profile.published_at else None
    updated_at = profile.updated_at.isoformat() if profile.updated_at else None
    return {
        "id": profile.id,
        "agent_id": profile.agent_id,
        "display_name": profile.display_name,
        "short_description": profile.short_description,
        "long_description": profile.long_description,
        "category": profile.category,
        "tags": profile.tags,
        "icon_url": profile.icon_url,
        "cover_image_url": profile.cover_image_url,
        "published_at": published_at,
        "updated_at": updated_at,
    }

class AgentService:

    def get_agents_list(self, db: Session, app_id: int) -> List[AgentListItemSchema]:
        """Get list of agents with AI service details for display"""
        agents = AgentRepository.get_by_app_id(db, app_id, with_subclasses=True)
        
        # Get AI services for this app
        ai_services_dict = AgentRepository.get_ai_services_dict_by_app_id(db, app_id)

        # Dependency warnings: one lookup context for the whole list, never per agent.
        lifecycle_ctx = ServiceLifecycleService.build_context(db, app_id, all_agents=True)

        result = []
        for agent in agents:
            # Get AI service details if agent has one
            ai_service_info = None
            if hasattr(agent, 'service_id') and agent.service_id and agent.service_id in ai_services_dict:
                ai_service_info = ai_services_dict[agent.service_id]
            
            s1_info = None
            s1 = getattr(agent, 'system_one_service', None) if agent.type == 'system_one_agent' else None
            if s1 is not None:
                s1_info = {"service_id": s1.service_id, "name": s1.name, "model": s1.description or ""}

            result.append(AgentListItemSchema(
                agent_id=agent.agent_id,
                name=agent.name,
                description=getattr(agent, 'description', None),
                type=agent.type or "agent",
                is_tool=agent.is_tool or False,
                created_at=agent.create_date,
                last_used_date=getattr(agent, 'last_used_date', None),
                request_count=agent.request_count or 0,
                service_id=getattr(agent, 'service_id', None),
                ai_service=ai_service_info,
                system_one_service=s1_info,
                marketplace_visibility=(
                    agent.marketplace_visibility.value
                    if hasattr(agent, 'marketplace_visibility') and agent.marketplace_visibility
                    else None
                ),
                a2a_enabled=bool(_typed_attr(agent, 'a2a_enabled', bool, False)),
                lifecycle_warnings=ServiceLifecycleService.warnings_for_agent(
                    lifecycle_ctx.agent_refs.get(agent.agent_id), lifecycle_ctx
                ),
            ))

        return result

    def get_agents(self, db: Session, app_id: int) -> List[Agent]:
        """Get raw agent objects"""
        return AgentRepository.get_by_app_id(db, app_id)

    def get_tool_agents(self, db: Session, app_id: int, exclude_agent_id: int = None) -> List[Agent]:
        """Get agents that are marked as tools"""
        return AgentRepository.get_tool_agents_by_app_id(db, app_id, exclude_agent_id)

    def get_agent_detail(self, db: Session, app_id: int, agent_id: int) -> Optional[AgentDetailSchema]:
        """Get detailed agent information with form data for editing"""

        # Get agent details, scoped to this app (defense in depth: the router already
        # checks app ownership, but the service must never leak another tenant's agent).
        agent = self._get_agent_for_detail(db, agent_id, app_id)
        if agent_id != 0 and not agent:
            return None
        
        # Get form data for dropdowns
        form_data = self._get_form_data(db, app_id, agent_id)

        # Lifecycle: status of every offered AI service and the agent's dependency warnings, computed
        # from one warning-days read and one lookup context.
        lifecycle_ctx = ServiceLifecycleService.build_context(db, app_id, [agent_id] if agent_id != 0 else [])
        ai_service_options = [
            {**option, **ServiceLifecycleService.option_fields(
                SimpleNamespace(**option), lifecycle_ctx.warning_days)}
            for option in form_data['ai_services']
        ]
        sandbox_service_options = [
            {**option, **ServiceLifecycleService.option_fields(
                SimpleNamespace(**option), lifecycle_ctx.warning_days)}
            for option in form_data['sandbox_services']
        ]
        system_one_service_options = [
            {**option, **ServiceLifecycleService.option_fields(
                SimpleNamespace(**option), lifecycle_ctx.warning_days)}
            for option in form_data.get('system_one_services', [])
        ]
        lifecycle_warnings = (
            ServiceLifecycleService.warnings_for_agent(lifecycle_ctx.agent_refs.get(agent_id), lifecycle_ctx)
            if agent_id != 0 else []
        )
        
        # Get agent associations
        associations = self._get_agent_associations(db, agent_id)
        
        # Get related information
        silo_info = self._get_silo_info(db, agent) if agent_id != 0 else None
        output_parser_info = self._get_output_parser_info(db, agent) if agent_id != 0 else None

        media_transcription_service_id = _typed_attr(
            agent, "transcription_service_id", int
        )
        media_video_ai_service_id = _typed_attr(agent, "video_ai_service_id", int)
        media_embedding_service_id = _typed_attr(
            agent, "media_embedding_service_id", int
        )
        media_forced_language = _typed_attr(agent, "media_forced_language", str)
        media_chunk_min_duration = _typed_attr(
            agent, "media_chunk_min_duration", int, 30
        )
        media_chunk_max_duration = _typed_attr(
            agent, "media_chunk_max_duration", int, 120
        )
        media_chunk_overlap = _typed_attr(agent, "media_chunk_overlap", int, 5)

        a2a_card_url: Optional[str] = None
        a2a_rpc_url: Optional[str] = None
        if agent_id != 0:
            # Slug-only projection (AppRepository.get_slug_by_id): building the A2A
            # URLs needs nothing else from App, so avoid fetching the full row.
            app_slug = AppRepository(db).get_slug_by_id(app_id)
            a2a_card_url, a2a_rpc_url = _build_a2a_urls(
                app_slug if isinstance(app_slug, str) else None,
                _typed_attr(agent, 'agent_id', int),
            )

        return AgentDetailSchema(
            agent_id=agent.agent_id,
            name=agent.name or "",
            description=getattr(agent, 'description', '') or "",
            system_prompt=getattr(agent, 'system_prompt', '') or "",
            prompt_template=getattr(agent, 'prompt_template', '') or "",
            type=agent.type or "agent",
            is_tool=agent.is_tool or False,
            has_memory=getattr(agent, 'has_memory', False) or False,
            enable_code_interpreter=getattr(agent, 'enable_code_interpreter', False) or False,
            skill_router_enabled=getattr(agent, 'skill_router_enabled', False) or False,
            server_tools=getattr(agent, 'server_tools', None) or [],
            memory_max_messages=getattr(agent, 'memory_max_messages', 20) or 20,
            memory_max_tokens=getattr(agent, 'memory_max_tokens', 4000),
            memory_summarize_threshold=getattr(agent, 'memory_summarize_threshold', DEFAULT_MEMORY_SUMMARIZE_THRESHOLD) or DEFAULT_MEMORY_SUMMARIZE_THRESHOLD,
            service_id=getattr(agent, 'service_id', None),
            sandbox_service_id=getattr(agent, 'sandbox_service_id', None),
            silo_id=getattr(agent, 'silo_id', None),
            output_parser_id=getattr(agent, 'output_parser_id', None),
            temperature=agent.temperature if agent.temperature is not None else DEFAULT_AGENT_TEMPERATURE,
            tool_ids=associations['tool_ids'],
            mcp_config_ids=associations['mcp_ids'],
            a2a_connection_ids=associations['a2a_connection_ids'],
            skill_ids=associations['skill_ids'],
            middleware_ids=associations['middleware_ids'],
            created_at=agent.create_date,
            last_used_date=getattr(agent, 'last_used_date', None),
            request_count=getattr(agent, 'request_count', 0) or 0,
            # OCR-specific fields
            vision_service_id=getattr(agent, 'vision_service_id', None),
            system_one_service_id=getattr(agent, 'system_one_service_id', None),
            questions=getattr(agent, 'questions', None),
            summarization_service_id=getattr(agent, 'summarization_service_id', None),
            max_state_chars=getattr(agent, 'max_state_chars', None),
            vision_system_prompt=getattr(agent, 'vision_system_prompt', None),
            text_system_prompt=getattr(agent, 'text_system_prompt', None),
            # Media processing configuration
            transcription_service_id=media_transcription_service_id,
            video_ai_service_id=media_video_ai_service_id,
            media_embedding_service_id=media_embedding_service_id,
            media_forced_language=media_forced_language,
            media_chunk_min_duration=media_chunk_min_duration,
            media_chunk_max_duration=media_chunk_max_duration,
            media_chunk_overlap=media_chunk_overlap,
            # Related information
            silo=silo_info,
            output_parser=output_parser_info,
            # Form data
            ai_services=ai_service_options,
            sandbox_services=sandbox_service_options,
            system_one_services=system_one_service_options,
            silos=form_data['silos'],
            output_parsers=form_data['output_parsers'],
            tools=form_data['tools'],
            mcp_configs=form_data['mcp_configs'],
            skills=form_data['skills'],
            middlewares=form_data.get('middlewares', []),
            # Marketplace
            marketplace_visibility=(
                agent.marketplace_visibility.value
                if hasattr(agent, 'marketplace_visibility') and agent.marketplace_visibility
                else None
            ),
            marketplace_profile=_serialize_marketplace_profile(
                getattr(agent, 'marketplace_profile', None)
            ),
            # RAG retrieval config (step_008)
            rag_k=getattr(agent, 'rag_k', None) if isinstance(getattr(agent, 'rag_k', None), (int, type(None))) else None,
            rag_search_type=getattr(agent, 'rag_search_type', None) if isinstance(getattr(agent, 'rag_search_type', None), (str, type(None))) else None,
            rag_score_threshold=getattr(agent, 'rag_score_threshold', None) if isinstance(getattr(agent, 'rag_score_threshold', None), (float, int, type(None))) else None,
            rag_max_retrieval_calls=getattr(agent, 'rag_max_retrieval_calls', None) if isinstance(getattr(agent, 'rag_max_retrieval_calls', None), (int, type(None))) else None,
            rag_fixed_filters=getattr(agent, 'rag_fixed_filters', None) if isinstance(getattr(agent, 'rag_fixed_filters', None), (list, type(None))) else None,
            exposed_chat_filters=getattr(agent, 'exposed_chat_filters', None) or [],
            # A2A (Agent2Agent protocol) configuration (step_009, FR-3)
            a2a_enabled=bool(_typed_attr(agent, 'a2a_enabled', bool, False)),
            a2a_card_visibility=_typed_attr(agent, 'a2a_card_visibility', str, 'public') or 'public',
            a2a_name_override=_typed_attr(agent, 'a2a_name_override', str),
            a2a_description_override=_typed_attr(agent, 'a2a_description_override', str),
            a2a_skill_tags=_typed_attr(agent, 'a2a_skill_tags', list, []) or [],
            a2a_examples=_typed_attr(agent, 'a2a_examples', list, []) or [],
            a2a_card_url=a2a_card_url,
            a2a_rpc_url=a2a_rpc_url,
            lifecycle_warnings=lifecycle_warnings,
        )

    def _get_agent_for_detail(self, db: Session, agent_id: int, app_id: Optional[int] = None):
        """Get agent for detail view, optionally scoped to ``app_id``.

        When ``app_id`` is provided, an agent that exists but belongs to a different
        app is treated as not found (returns ``None``) rather than leaking it.
        """
        if agent_id == 0:
            # New agent
            return type('Agent', (), {
                'agent_id': 0, 'name': '', 'system_prompt': '', 'prompt_template': DEFAULT_PROMPT_TEMPLATE,
                'type': 'agent', 'is_tool': False, 'create_date': None, 'request_count': 0,
                'temperature': DEFAULT_AGENT_TEMPERATURE
            })()
        else:
            # Existing agent - determine if it's OCR agent or regular agent
            agent = self.get_agent(db, agent_id)
            if not agent:
                return None
            if app_id is not None and agent.app_id != app_id:
                return None

            # If it's an OCR agent, get the OCR-specific data
            if agent.type == 'ocr_agent':
                agent = self.get_agent(db, agent_id, 'ocr')
            elif agent.type == 'system_one_agent':
                agent = self.get_agent(db, agent_id, 'system_one_agent')
            return agent

    def _get_form_data(self, db: Session, app_id: int, agent_id: int) -> Dict[str, List]:
        """Get form data for dropdowns"""
        return AgentRepository.get_form_data_for_agent(db, app_id, agent_id)

    def _get_agent_associations(self, db: Session, agent_id: int) -> Dict[str, List]:
        """Get agent's current associations"""
        return AgentRepository.get_agent_associations_dict(db, agent_id)

    def _get_silo_info(self, db: Session, agent) -> Optional[Dict[str, Any]]:
        """Get silo information if agent has one"""
        if not hasattr(agent, 'silo_id') or not agent.silo_id:
            return None
        
        return AgentRepository.get_silo_with_metadata_definition(db, agent.silo_id)

    def _get_output_parser_info(self, db: Session, agent) -> Optional[Dict[str, Any]]:
        """Get output parser information if agent has one"""
        if not hasattr(agent, 'output_parser_id') or not agent.output_parser_id:
            return None
        
        return AgentRepository.get_output_parser_info(db, agent.output_parser_id)

    def get_agent(
        self, db: Session, agent_id: int, agent_type: str = 'basic', include_internal: bool = False
    ) -> Union[Agent, OCRAgent]:
        """Get agent by ID and type.

        The hidden internal chat agent is treated as not found unless ``include_internal`` is True
        (reserved for the execution choke point).
        """
        return AgentRepository.get_agent_by_id_and_type(db, agent_id, agent_type, include_internal=include_internal)

    @staticmethod
    def _ensure_not_internal(agent) -> None:
        """Raise ``ValueError("Agent not found")`` if ``agent`` is the hidden internal chat agent.

        Same message as a missing agent so the internal agent is indistinguishable from one that does not exist.
        """
        if agent is not None and agent.is_internal_chat:
            raise ValueError("Agent not found")

    def get_available_chat_filter_fields(
        self, db: Session, tool_ids: List[int], own_silo_id: Optional[int] = None,
        app_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Get the union of metadata filter fields available for chat-time exposure.

        Aggregates ``{name, type, description}`` entries from the metadata
        definitions of the given candidate subagent silos plus the orchestrator's
        own silo (if any). Accepts raw candidate ``tool_ids``/``own_silo_id``
        (not persisted ``AgentTool`` associations) so it works mid-edit, before
        the agent (or its subagent associations) has actually been saved.

        On a name collision across silos the first-seen ``type`` wins. Never
        raises: a broken or missing metadata_definition for one silo simply
        contributes nothing to the union.

        Args:
            db: Database session.
            tool_ids: Candidate subagent agent_ids (may include non-tool agents;
                any without a silo are skipped).
            own_silo_id: The orchestrator's own silo_id, if any.
            app_id: When given (the HTTP endpoint), only agents and silos of this App count: ids of another App and
                the hidden temp silo of a conversation are ignored.

        Returns:
            List of ``{"name": str, "type": str, "description": Optional[str]}``
            dicts, sorted by name.
        """
        silo_ids: set = set()
        if own_silo_id:
            silo_ids.add(own_silo_id)

        if tool_ids:
            query = db.query(Agent.agent_id, Agent.silo_id).filter(Agent.agent_id.in_(tool_ids))
            if app_id is not None:
                query = query.filter(Agent.app_id == app_id)
            for _, silo_id in query.all():
                if silo_id:
                    silo_ids.add(silo_id)

        if app_id is not None and silo_ids:
            from models.silo import Silo
            from repositories.silo_repository import SiloRepository
            silo_ids = {
                sid for (sid,) in db.query(Silo.silo_id).filter(
                    Silo.silo_id.in_(silo_ids), Silo.app_id == app_id, SiloRepository.visible_clause()
                ).all()
            }

        fields_by_name: Dict[str, Dict[str, Any]] = {}
        for silo_id in silo_ids:
            for field in self._load_declared_metadata_fields(db, silo_id):
                fields_by_name.setdefault(field['name'], {
                    'name': field['name'],
                    'type': field.get('type', 'str'),
                    'description': field.get('description'),
                })

        return sorted(fields_by_name.values(), key=lambda f: f['name'])

    def _load_declared_metadata_fields(self, db: Session, silo_id: int) -> List[Dict[str, Any]]:
        """Named field entries of a silo's metadata definition.

        Never raises: a broken or missing metadata_definition is logged and
        contributes no fields.
        """
        try:
            silo_info = AgentRepository.get_silo_with_metadata_definition(db, silo_id)
        except Exception as exc:
            logger.warning(f"Failed to load metadata definition for silo {silo_id}: {exc}")
            return []
        metadata_def = silo_info.get('metadata_definition') if silo_info else None
        fields = metadata_def.get('fields') if isinstance(metadata_def, dict) else None
        if not isinstance(fields, list):
            return []
        return [field for field in fields if isinstance(field, dict) and field.get('name')]

    def _get_silo_ids_by_metadata_field(self, db: Session, silo_ids: Set[int]) -> Dict[str, Set[int]]:
        """Map each declared metadata field name to the silo_ids that declare it.

        Reuses the same ``AgentRepository.get_silo_with_metadata_definition``
        lookup as :meth:`get_available_chat_filter_fields`, but keeps the
        silo-to-field association instead of collapsing it to a name union,
        since callers need to know which silo(s) to query for a given field's
        distinct values.

        Never raises: a broken or missing metadata_definition for one silo
        simply contributes nothing.

        Args:
            db: Database session.
            silo_ids: Candidate silo_ids to inspect.

        Returns:
            Dict mapping field name to the set of silo_ids declaring it.
        """
        field_to_silos: Dict[str, Set[int]] = {}
        for silo_id in silo_ids:
            for field in self._load_declared_metadata_fields(db, silo_id):
                field_to_silos.setdefault(field['name'], set()).add(silo_id)
        return field_to_silos

    def _collect_candidate_silo_ids(self, agent: Agent) -> Set[int]:
        """Own silo_id + each direct subagent's silo_id.

        Shared by :meth:`get_chat_filter_values` and
        :meth:`get_chat_filter_field_values` so the traversal logic lives once.
        """
        silo_ids: Set[int] = set()
        own_silo_id = getattr(agent, 'silo_id', None)
        if own_silo_id:
            silo_ids.add(own_silo_id)

        for assoc in getattr(agent, 'tool_associations', None) or []:
            tool = getattr(assoc, 'tool', None)
            tool_silo_id = getattr(tool, 'silo_id', None) if tool else None
            if tool_silo_id:
                silo_ids.add(tool_silo_id)

        return silo_ids

    def _fetch_distinct_values(
        self, db: Session, silo_ids: Set[int], field_name: str
    ) -> Tuple[Set[str], bool]:
        """Union distinct values for *field_name* across *silo_ids*.

        Returns ``(values, truncated)``; ``truncated`` is True when any silo hit
        the cache's sampling cap, i.e. more values may exist than were returned.

        Never raises: a failure fetching values for one silo is logged and
        skipped, never blowing up the aggregation for the others.
        """
        values: Set[str] = set()
        truncated = False
        for silo_id in silo_ids:
            try:
                silo_values = MetadataValuesCacheService.get_distinct_values(silo_id, field_name, db)
            except Exception as exc:
                logger.warning(
                    f"Failed to fetch distinct values for silo {silo_id}, field {field_name!r}: {exc}"
                )
                continue
            values.update(silo_values)
            truncated = truncated or MetadataValuesCacheService.is_truncated(silo_values)
        return values, truncated

    def _search_distinct_values(
        self, db: Session, silo_ids: Set[int], field_name: str, query: str, limit: int
    ) -> List[str]:
        """Union of values containing *query* across *silo_ids*, sorted and capped to *limit*."""
        values: Set[str] = set()
        for silo_id in silo_ids:
            values.update(
                MetadataValuesCacheService.search_values(silo_id, field_name, query, limit, db)
            )
        return sorted(values)[:limit]

    def get_chat_filter_values(self, db: Session, agent: Agent) -> List[Dict[str, Any]]:
        """Get the distinct values for each orchestrator-exposed chat filter field.

        For every field name in ``agent.exposed_chat_filters``, finds every silo
        (the agent's own silo, plus each direct subagent's silo) whose
        ``metadata_definition`` declares that field, then unions the DISTINCT
        values for that field across those silos via
        :meth:`MetadataValuesCacheService.get_distinct_values` (TTL-cached, so
        N-subagent fan-out on every chat page load doesn't hit the vector store
        repeatedly).

        Never raises: a failure fetching values for one silo/field is logged
        and skipped, never blowing up the aggregation for other fields/silos.
        A field is omitted entirely when no silo declares it or the union of
        values is empty.

        Args:
            db: Database session.
            agent: The orchestrator agent (its ``exposed_chat_filters``,
                ``silo_id`` and ``tool_associations`` are read directly).

        Returns:
            List of ``{"field_name": str, "values": List[str]}`` dicts, sorted
            by field_name, with each field's values sorted too.
        """
        exposed_fields = getattr(agent, 'exposed_chat_filters', None) or []
        if not exposed_fields:
            return []

        silo_ids = self._collect_candidate_silo_ids(agent)
        if not silo_ids:
            return []

        field_to_silos = self._get_silo_ids_by_metadata_field(db, silo_ids)

        results: List[Dict[str, Any]] = []
        for field_name in exposed_fields:
            candidate_silo_ids = field_to_silos.get(field_name)
            if not candidate_silo_ids:
                continue

            values, truncated = self._fetch_distinct_values(db, candidate_silo_ids, field_name)
            if not values:
                continue

            entry: Dict[str, Any] = {"field_name": field_name, "values": sorted(values)}
            if truncated:
                entry["has_more"] = True
            results.append(entry)

        return sorted(results, key=lambda r: r['field_name'])

    def get_chat_filter_field_values(
        self,
        db: Session,
        agent: Agent,
        field_name: str,
        query: Optional[str] = None,
        limit: int = 50,
    ) -> Optional[List[str]]:
        """Distinct values for ONE orchestrator-exposed chat filter field.

        Returns ``None`` if *field_name* is not in ``agent.exposed_chat_filters``
        — this is the security boundary: callers may only query fields the
        designer explicitly exposed, never arbitrary internal metadata field
        names (the public router maps ``None`` to a 404).

        Returns ``[]`` (not ``None``) if the field is exposed but no silo
        currently declares it / has values — that's a valid, non-error state.

        Args:
            db: Database session.
            agent: The orchestrator agent.
            field_name: The single filter field to look up.
            query: Optional case-insensitive substring; when set, values are
                searched live (uncached) and capped to *limit*.
            limit: Maximum values returned when *query* is set.

        Returns:
            Sorted list of distinct values, ``[]`` if none, or ``None`` if
            *field_name* isn't one of this agent's exposed filters.
        """
        exposed_fields = getattr(agent, 'exposed_chat_filters', None) or []
        if field_name not in exposed_fields:
            return None

        silo_ids = self._collect_candidate_silo_ids(agent)
        if not silo_ids:
            return []

        field_to_silos = self._get_silo_ids_by_metadata_field(db, silo_ids)
        candidate_silo_ids = field_to_silos.get(field_name)
        if not candidate_silo_ids:
            return []

        if query:
            return self._search_distinct_values(db, candidate_silo_ids, field_name, query, limit)

        values, _ = self._fetch_distinct_values(db, candidate_silo_ids, field_name)
        return sorted(values)

    def create_or_update_agent(self, db: Session, agent_data: dict, agent_type: str, user_id: int = None) -> int:
        """Create or update agent"""
        agent_id = agent_data.get('agent_id')

        # If agent_id is 0, treat it as a new agent
        if agent_id == 0:
            agent_id = None

        # include_internal=True so an internal agent id is detected (and rejected) instead of
        # silently falling through to the "new agent" branch.
        agent = (
            AgentRepository.get_agent_by_id_and_type(db, agent_id, agent_type, include_internal=True)
            if agent_id else None
        )
        self._ensure_not_internal(agent)
        if agent_id:
            self._reject_system_one_type_change(db, agent_id, agent_type)
        previous_name = agent.name if agent else None

        # Defense in depth: never let an update move an existing agent into a different
        # app (the router already verifies ownership, but the service must not silently
        # allow a cross-tenant takeover if ever called without that check upstream).
        # A NULL agent.app_id is also treated as a mismatch (no such thing as a
        # "system" Agent row to legitimately fall through here).
        if agent and agent.app_id != agent_data.get('app_id'):
            raise ValueError(
                f"Agent {agent_id} does not belong to app {agent_data.get('app_id')}"
            )

        is_new_agent = agent is None

        if not agent:
            # Enforce per-app agent limit before creation (SaaS mode only)
            app_id = agent_data.get('app_id')
            if app_id:
                from services.tier_enforcement_service import TierEnforcementService
                TierEnforcementService.check_resource_limit(db, app_id, 'agents')

            # Create the appropriate agent instance based on type
            if agent_type == 'ocr_agent':
                agent = OCRAgent()
            elif agent_type == 'system_one_agent':
                agent = SystemOneAgent()
            else:
                agent = Agent()

        # Reject any referenced resource id (AI service, silo, output parser, media
        # services) that doesn't belong to this app (or isn't a system-wide resource
        # where that's allowed) before persisting anything — otherwise a caller could
        # point an agent at another tenant's resource (IDOR).
        self._validate_referenced_resource_ids(db, agent_data, None if is_new_agent else agent)

        # Validate rag_fixed_filters fields against the silo's metadata_definition.
        # Fixed filters are only meaningful with a silo; reject them otherwise so a
        # caller never persists dead, never-applied scoping config.
        raw_fixed_filters = agent_data.get('rag_fixed_filters')
        if raw_fixed_filters:
            silo_id = agent_data.get('silo_id') or getattr(agent, 'silo_id', None)
            if not silo_id:
                raise ValueError(
                    "rag_fixed_filters can only be set on an agent that has a silo"
                )
            from tools.vector_stores.metadata_filters import SYSTEM_METADATA_FIELDS
            silo_info = AgentRepository.get_silo_with_metadata_definition(db, silo_id)
            metadata_def = silo_info.get('metadata_definition') if silo_info else None
            # With no metadata_definition only the system fields are filterable.
            declared_fields = frozenset(
                f['name'] for f in ((metadata_def or {}).get('fields') or [])
                if isinstance(f, dict) and f.get('name')
            ) | SYSTEM_METADATA_FIELDS
            unknown = [
                c['field'] for c in raw_fixed_filters
                if isinstance(c, dict) and c.get('field') not in declared_fields
            ]
            if unknown:
                raise ValueError(
                    f"rag_fixed_filters references unknown metadata fields: {unknown}. "
                    f"Allowed fields: {sorted(declared_fields)}"
                )

        # Validate exposed_chat_filters against the union of metadata fields available
        # from the agent's own silo + its candidate subagents' silos. Uses the raw
        # incoming tool_ids/silo_id (not persisted associations) so it works mid-edit,
        # before update_agent_tools() reconciles the actual M:N rows (it runs after
        # this method returns).
        raw_exposed_filters = agent_data.get('exposed_chat_filters')
        if raw_exposed_filters:
            candidate_tool_ids = agent_data.get('tool_ids') or []
            candidate_silo_id = agent_data.get('silo_id') or getattr(agent, 'silo_id', None)
            available = self.get_available_chat_filter_fields(db, candidate_tool_ids, candidate_silo_id)
            available_names = {f['name'] for f in available}
            unknown_chat_filters = [name for name in raw_exposed_filters if name not in available_names]
            if unknown_chat_filters:
                raise ValueError(
                    f"exposed_chat_filters references unknown metadata fields: {unknown_chat_filters}. "
                    f"Available fields: {sorted(available_names)}"
                )

        update_method = self._update_normal_agent
        update_method(db, agent, agent_data, is_new_agent=is_new_agent)
        if isinstance(agent, SystemOneAgent):
            self._apply_system_one_fields(db, agent, agent_data)

        # Threshold search needs a threshold value, else it degrades to plain similarity at
        # retrieval. Checked on the merged state (the schema can't see the stored value on a
        # partial update).
        if agent.rag_search_type == 'similarity_score_threshold' and agent.rag_score_threshold is None:
            raise ValueError(
                "rag_score_threshold is required when rag_search_type is "
                "'similarity_score_threshold'"
            )

        # Set type only if it's not already set (OCRAgent sets it in __init__)
        if not hasattr(agent, 'type') or agent.type is None:
            agent.type = agent_type
        
        # Use repository to save the agent
        if agent.agent_id:
            agent = AgentRepository.update(db, agent)
        else:
            agent = AgentRepository.create(db, agent)

        if previous_name and previous_name != agent.name:
            # Approval rules name an agent used as a tool by its tool name.
            from services.middleware_service import MiddlewareService
            from utils.schema_utils import sanitize_identifier
            MiddlewareService.rename_tool_in_approval_rules(
                db, agent.app_id, sanitize_identifier(previous_name), sanitize_identifier(agent.name)
            )

        return agent.agent_id

    @staticmethod
    def _validate_owned_resource(resource, app_id: int, field_name: str, allow_system: bool) -> None:
        """Raise ``ValueError`` unless ``resource`` exists and belongs to ``app_id``.

        When ``allow_system`` is true, a resource with ``app_id is None`` (a
        platform/system-wide resource, e.g. AIService or EmbeddingService) is also
        accepted for any app. The error message is intentionally generic — it never
        reveals whether the id exists under a different app.
        """
        if resource is None:
            raise ValueError(f"{field_name} does not exist or does not belong to this app")
        if resource.app_id == app_id:
            return
        if allow_system and resource.app_id is None:
            return
        raise ValueError(f"{field_name} does not exist or does not belong to this app")

    def _validate_referenced_resource_ids(
        self, db: Session, data: dict, existing_agent: Optional[Agent] = None
    ) -> None:
        """Ensure every foreign-key id referenced by an agent create/update payload
        belongs to ``data['app_id']`` (or is a system-wide resource, where allowed).

        Without this check, an editor of one app could point their agent at another
        tenant's AI service, silo, output parser, or media-processing service (IDOR).
        ``tool_ids`` / ``mcp_config_ids`` are validated in ``update_agent_tools`` /
        ``update_agent_mcps`` respectively (they're only known after this call).

        A retired AI/embedding service cannot be newly assigned: the value must equal the
        one ``existing_agent`` already has (``None`` for a new agent).
        Raises ``RetiredServiceAssignmentError`` (a ``ValueError``).
        """
        from utils.service_lifecycle import (
            ensure_assignable, SERVICE_KIND_AI, SERVICE_KIND_EMBEDDING, SERVICE_KIND_SANDBOX,
        )

        app_id = data['app_id']

        def _current(field_name: str) -> Optional[int]:
            return getattr(existing_agent, field_name, None) if existing_agent is not None else None

        service_id = data.get('service_id') or None
        if service_id:
            from repositories.ai_service_repository import AIServiceRepository
            service = AIServiceRepository.get_by_id(db, service_id)
            self._validate_owned_resource(service, app_id, 'service_id', allow_system=True)
            ensure_assignable(service, _current('service_id'), 'service_id', SERVICE_KIND_AI)

        # A sandbox service of another app would run code against that app's provider credentials/quota.
        sandbox_service_id = data.get('sandbox_service_id') or None
        if sandbox_service_id:
            from repositories.sandbox_service_repository import SandboxServiceRepository
            sandbox_service = SandboxServiceRepository.get_by_id(db, sandbox_service_id)
            self._validate_owned_resource(sandbox_service, app_id, 'sandbox_service_id', allow_system=True)
            ensure_assignable(
                sandbox_service, _current('sandbox_service_id'), 'sandbox_service_id', SERVICE_KIND_SANDBOX
            )

        silo_id = data.get('silo_id') or None
        if silo_id:
            from repositories.silo_repository import SiloRepository
            # One query: the hidden temp silo of a conversation is not selectable (same error as a missing silo).
            silo = SiloRepository.get_visible_by_id(silo_id, db)
            self._validate_owned_resource(silo, app_id, 'silo_id', allow_system=False)

        output_parser_id = data.get('output_parser_id') or None
        if output_parser_id:
            from repositories.output_parser_repository import OutputParserRepository
            parser = OutputParserRepository().get_by_id_and_app_id(db, output_parser_id, app_id)
            self._validate_owned_resource(parser, app_id, 'output_parser_id', allow_system=False)

        # AI-service-backed fields (vision/transcription/video): system-wide services allowed.
        for field_name in ('vision_service_id', 'transcription_service_id', 'video_ai_service_id'):
            value = data.get(field_name) or None
            if value:
                from repositories.ai_service_repository import AIServiceRepository
                service = AIServiceRepository.get_by_id(db, value)
                self._validate_owned_resource(service, app_id, field_name, allow_system=True)
                ensure_assignable(service, _current(field_name), field_name, SERVICE_KIND_AI)

        media_embedding_service_id = data.get('media_embedding_service_id') or None
        if media_embedding_service_id:
            from repositories.embedding_service_repository import EmbeddingServiceRepository
            embedding_service = EmbeddingServiceRepository.get_by_id(db, media_embedding_service_id)
            self._validate_owned_resource(
                embedding_service, app_id, 'media_embedding_service_id', allow_system=True
            )
            ensure_assignable(
                embedding_service, _current('media_embedding_service_id'),
                'media_embedding_service_id', SERVICE_KIND_EMBEDDING,
            )

    @staticmethod
    def _normalized_type(agent_type: Optional[str]) -> str:
        return {'basic': 'agent', 'ocr': 'ocr_agent', 'system_one': 'system_one_agent'}.get(agent_type, agent_type)

    def _reject_system_one_type_change(self, db: Session, agent_id: int, agent_type: str) -> None:
        """A System One agent has its own table: it can neither become another type nor be turned into one."""
        existing = AgentRepository.get_by_id(db, agent_id)
        if existing is None:
            return
        current, requested = existing.type, self._normalized_type(agent_type)
        if 'system_one_agent' in (current, requested) and current != requested:
            raise ValueError("An agent's type cannot be changed once it is created")

    def _apply_system_one_fields(self, db: Session, agent: SystemOneAgent, data: dict) -> None:
        """System One fields (service, questions, summarization LLM, size) and neutral values for the rest.

        A retired System One service or summarization LLM cannot be newly assigned: keeping the one the agent
        already has is allowed (``ensure_assignable``). The current values are read before they are overwritten.
        """
        from utils.service_lifecycle import ensure_assignable, SERVICE_KIND_AI, SERVICE_KIND_SYSTEM_ONE

        app_id = data['app_id']
        creating = agent.agent_id is None
        if data.get('a2a_enabled'):
            # A2A runs every message through the chat pipeline, which a System One agent refuses (it only evaluates).
            raise ValueError("System One agents cannot be exposed through A2A")

        service_id = data.get('system_one_service_id')
        if service_id is not None:
            service = SystemOneServiceRepository.get_by_id_and_app_id(db, service_id, app_id)
            if service is None:
                raise ValueError(
                    f"System One service {service_id} does not exist or does not belong to this app"
                )
            ensure_assignable(
                service, None if creating else agent.system_one_service_id,
                'system_one_service_id', SERVICE_KIND_SYSTEM_ONE,
            )
            agent.system_one_service_id = service_id
        elif creating:
            raise ValueError("system_one_service_id is required for System One agents")

        raw_questions = data.get('questions')
        if raw_questions is not None:
            try:
                questions = TypeAdapter(QuestionList).validate_python(raw_questions)
            except ValidationError as exc:
                raise ValueError(questions_error_message(exc))
            agent.questions = [q.model_dump(mode='json', exclude_none=True) for q in questions]
        elif creating:
            raise ValueError("questions are required for System One agents")

        if 'summarization_service_id' in data:
            summarization_id = data['summarization_service_id'] or None
            if summarization_id is not None:
                # App-level services only: a platform-level LLM would run unmetered (the chat path meters it).
                own = {
                    s.service_id: s for s in AgentRepository.get_ai_services_by_app_id(db, app_id)
                    if s.app_id == app_id
                }
                summarization = own.get(summarization_id)
                if summarization is None:
                    raise ValueError(
                        f"summarization_service_id {summarization_id} does not exist or does not belong to this app"
                    )
                ensure_assignable(
                    summarization, None if creating else agent.summarization_service_id,
                    'summarization_service_id', SERVICE_KIND_AI,
                )
            agent.summarization_service_id = summarization_id

        max_chars = data.get('max_state_chars')
        if max_chars is not None:
            # No upper limit of ours: the server enforces its own prompt budget (and a text over it is shrunk and retried).
            if max_chars < MIN_MAX_STATE_CHARS:
                raise ValueError(MAX_STATE_CHARS_ERROR)
            agent.max_state_chars = max_chars
        elif creating:
            agent.max_state_chars = DEFAULT_MAX_STATE_CHARS

        # The server counts the text PLUS one question in every prompt, and max_state_chars is that per-prompt budget:
        # a question that eats it leaves nothing to evaluate (the length of a question is judged here, not per field).
        overhead = question_overhead_chars(TypeAdapter(QuestionList).validate_python(agent.questions))
        if agent.max_state_chars - overhead < MIN_TEXT_ROOM_CHARS:
            raise ValueError(
                f"The longest question's definition (instructions plus options/levels) is about {overhead} characters. "
                f"Each prompt has {agent.max_state_chars} characters in total, shared with the text to evaluate, and the text "
                f"needs at least {MIN_TEXT_ROOM_CHARS}: shorten the question or raise the maximum text length"
            )

        # Nothing here uses an LLM, memory, a silo, tools or a sandbox: keep those columns neutral.
        agent.service_id = None
        agent.has_memory = False
        agent.silo_id = None
        agent.output_parser_id = None
        agent.enable_code_interpreter = False
        agent.sandbox_service_id = None
        agent.skill_router_enabled = False
        agent.a2a_enabled = False
        agent.server_tools = []

    @staticmethod
    def _resolve_prompt_template(new_value: Optional[str], current_value: Optional[str]) -> str:
        """Never persist an empty prompt template: it would drop the user's message.

        ``None`` (field not sent, e.g. a partial update) keeps the current template;
        an empty/blank value falls back to the default.
        """
        if new_value is None:
            new_value = current_value
        if not new_value or not new_value.strip():
            return DEFAULT_PROMPT_TEMPLATE
        return new_value

    def _update_normal_agent(self, db: Session, agent: Agent, data: dict, is_new_agent: bool = False):
        """Update agent fields.

        ``is_new_agent`` gates ``app_id`` assignment: it is only ever set at creation
        time. An update must never move an existing agent to a different app's
        ``app_id`` (that would allow a cross-tenant takeover of the agent and the
        AI service/silo it references).
        """
        agent.name = data['name']
        agent.description = data.get('description', '')  # Ensure it's not None
        agent.system_prompt = data.get('system_prompt')
        agent.prompt_template = self._resolve_prompt_template(
            data.get('prompt_template'), agent.prompt_template
        )
        agent.status = data.get('status')
        agent.service_id = data.get('service_id') or None

        # Ownership and lifecycle of sandbox_service_id are validated in _validate_referenced_resource_ids.
        sandbox_service_id = data.get('sandbox_service_id') or None
        agent.sandbox_service_id = sandbox_service_id
        if is_new_agent:
            agent.app_id = data['app_id']
        agent.silo_id = data.get('silo_id') or None
        # Handle has_memory field - can be boolean from API or 'on' from form
        has_memory_value = data.get('has_memory')
        if isinstance(has_memory_value, bool):
            agent.has_memory = has_memory_value
        else:
            agent.has_memory = has_memory_value == 'on'

        enable_ci_value = data.get('enable_code_interpreter', False)
        agent.enable_code_interpreter = bool(enable_ci_value)

        # Gated on presence (unlike the sibling enable_code_interpreter field above): the
        # public API route builds its update dict via model_dump(exclude_unset=True), so
        # a partial update that never touches this field must leave the existing value
        # untouched instead of silently resetting it to False.
        if 'skill_router_enabled' in data:
            agent.skill_router_enabled = bool(data['skill_router_enabled'])

        agent.server_tools = data.get('server_tools') or []

        # Memory management fields
        if data.get('memory_max_messages') is not None:
            agent.memory_max_messages = data['memory_max_messages']
        if data.get('memory_max_tokens') is not None:
            agent.memory_max_tokens = data['memory_max_tokens']
        if data.get('memory_summarize_threshold') is not None:
            agent.memory_summarize_threshold = data['memory_summarize_threshold']

        agent.output_parser_id = data.get('output_parser_id') or None

        # Handle temperature field - default to DEFAULT_AGENT_TEMPERATURE if not provided
        agent.temperature = data.get('temperature', DEFAULT_AGENT_TEMPERATURE)

        # OCR-specific fields (only set if the agent is an OCRAgent instance)
        if isinstance(agent, OCRAgent):
            agent.vision_service_id = data.get('vision_service_id')
            agent.vision_system_prompt = data.get('vision_system_prompt')
            agent.text_system_prompt = data.get('text_system_prompt')

        # Media processing configuration (playground media upload). Only touch
        # each field when its key is present in the payload, so callers that
        # build the data dict without media keys don't silently wipe the config.
        if 'transcription_service_id' in data:
            agent.transcription_service_id = data.get('transcription_service_id') or None
        if 'video_ai_service_id' in data:
            agent.video_ai_service_id = data.get('video_ai_service_id') or None
        if 'media_embedding_service_id' in data:
            agent.media_embedding_service_id = data.get('media_embedding_service_id') or None
        if 'media_forced_language' in data:
            agent.media_forced_language = data.get('media_forced_language') or None
        if data.get('media_chunk_min_duration') is not None:
            agent.media_chunk_min_duration = data['media_chunk_min_duration']
        if data.get('media_chunk_max_duration') is not None:
            agent.media_chunk_max_duration = data['media_chunk_max_duration']
        if data.get('media_chunk_overlap') is not None:
            agent.media_chunk_overlap = data['media_chunk_overlap']
        
        # Handle is_tool field - can be boolean from API or 'on' from form
        is_tool_value = data.get('is_tool')
        if isinstance(is_tool_value, bool):
            agent.is_tool = is_tool_value
        else:
            agent.is_tool = is_tool_value == 'on'

        # RAG retrieval config (step_008).
        # New agents: apply opinionated defaults (k=10, max_calls=4) when caller omits the field.
        # Updates: only touch the column when the caller explicitly supplies a value.
        is_new = not getattr(agent, 'agent_id', None)

        if data.get('rag_k') is not None:
            agent.rag_k = data['rag_k']
        elif is_new:
            agent.rag_k = 10

        if data.get('rag_max_retrieval_calls') is not None:
            agent.rag_max_retrieval_calls = data['rag_max_retrieval_calls']
        elif is_new:
            agent.rag_max_retrieval_calls = 4

        if data.get('rag_search_type') is not None:
            agent.rag_search_type = data['rag_search_type']

        # score_threshold and fixed_filters: clear-able via explicit None/empty
        if 'rag_score_threshold' in data:
            agent.rag_score_threshold = data['rag_score_threshold']
        if 'rag_fixed_filters' in data:
            agent.rag_fixed_filters = data['rag_fixed_filters']

        # exposed_chat_filters (orchestrator-level chat dropdown whitelist): the
        # column is NOT NULL, so always coerce to a list, clearing via explicit [].
        if 'exposed_chat_filters' in data:
            agent.exposed_chat_filters = data.get('exposed_chat_filters') or []
        # A2A (Agent2Agent protocol) configuration (step_009, FR-3). Values are already
        # trimmed/capped/deduped by the schema validators; only persist here.
        # Presence-gated (not "truthy"-gated): the schema already validated/normalized
        # each value (including rejecting an explicit null a2a_card_visibility with a
        # 422), so a key present in ``data`` is always safe to assign verbatim. A key
        # the caller never sent is absent from ``data`` entirely (see the router), so
        # it is never touched here — no `or <default>` fallback that could mask an
        # explicit, intentional value.
        if 'a2a_enabled' in data:
            agent.a2a_enabled = bool(data['a2a_enabled'])
        if 'a2a_card_visibility' in data:
            agent.a2a_card_visibility = data['a2a_card_visibility']
        if 'a2a_name_override' in data:
            agent.a2a_name_override = data['a2a_name_override']
        if 'a2a_description_override' in data:
            agent.a2a_description_override = data['a2a_description_override']
        if 'a2a_skill_tags' in data:
            agent.a2a_skill_tags = data['a2a_skill_tags'] or []
        if 'a2a_examples' in data:
            agent.a2a_examples = data['a2a_examples'] or []

    def update_agent_tools(self, db: Session, agent_id: int, tool_ids: list, form_data: dict = None):
        """Update agent tools associations"""
        # Get the agent
        agent = AgentRepository.get_by_id(db, agent_id)
        if not agent:
            return
        self._ensure_not_internal(agent)
        
        # Get existing tool associations
        existing_tools = {assoc.tool_id: assoc for assoc in AgentRepository.get_agent_tool_associations(db, agent_id)}

        # Convert tool_ids to set of integers and filter out non-tool agents and agents
        # belonging to a different app (cross-tenant tool attachment / IDOR).
        valid_tool_ids = set(
            AgentRepository.get_valid_tool_ids(db, [int(id) for id in tool_ids if id], agent.app_id)
        )
        
        # Remove associations that are no longer needed
        for tool_id in existing_tools.keys():
            if tool_id not in valid_tool_ids:
                AgentRepository.delete_agent_tool_association(db, existing_tools[tool_id])
        
        # Update or create associations
        for tool_id in valid_tool_ids:
            description = form_data.get(f'tool_description_{tool_id}') if form_data else None
            
            if tool_id in existing_tools:
                # Update existing association
                existing_tools[tool_id].description = description
                db.add(existing_tools[tool_id])
            else:
                # Create new association
                AgentRepository.create_agent_tool_association(db, agent_id, tool_id, description)
        
        db.commit()
    
    def update_agent_mcps(self, db: Session, agent_id: int, mcp_ids: list, form_data: dict = None):
        """Update agent MCP associations"""
        # Get the agent
        agent = AgentRepository.get_by_id(db, agent_id)
        if not agent:
            return
        self._ensure_not_internal(agent)
        
        # Convert mcp_ids to list if it's not already
        if isinstance(mcp_ids, str):
            mcp_ids = [mcp_ids]
        elif not isinstance(mcp_ids, list):
            mcp_ids = []

        # Get existing MCP associations
        existing_mcps = {assoc.config_id: assoc for assoc in AgentRepository.get_agent_mcp_associations(db, agent_id)}

        # Convert mcp_ids to set of integers, filtered to configs that exist and belong to
        # this agent's app (cross-tenant MCP config attachment / IDOR otherwise).
        from repositories.mcp_config_repository import MCPConfigRepository
        requested_mcp_ids = [int(id) for id in mcp_ids if id]
        valid_mcp_ids = set(
            MCPConfigRepository.get_valid_config_ids_for_app(db, requested_mcp_ids, agent.app_id)
        )
        
        # Remove associations that are no longer needed
        for mcp_id in existing_mcps.keys():
            if mcp_id not in valid_mcp_ids:
                AgentRepository.delete_agent_mcp_association(db, existing_mcps[mcp_id])
        
        # Update or create associations
        for mcp_id in valid_mcp_ids:
            description = form_data.get(f'mcp_description_{mcp_id}') if form_data else None
            
            if mcp_id in existing_mcps:
                # Update existing association
                existing_mcps[mcp_id].description = description
                db.add(existing_mcps[mcp_id])
            else:
                # Create new association
                AgentRepository.create_agent_mcp_association(db, agent_id, mcp_id, description)
        
        db.commit()

    @staticmethod
    def validate_a2a_connection_ids(db: Session, app_id: int, ids: list) -> list[int]:
        """Validate that every id is an A2A connection of ``app_id`` (call before saving the agent).

        Delegates to ``A2AConnectionService.validate_ids``, the single owner of the cross-App rule.

        Raises:
            A2AClientAppError: ``A2A_CONNECTION_NOT_FOUND`` (HTTP 400) for an unknown or foreign id.
        """
        from services.a2a_client.factory import build_offline_a2a_connection_service

        return build_offline_a2a_connection_service(db).validate_ids(app_id, [int(i) for i in ids])

    def update_agent_a2a_connections(self, db: Session, agent_id: int, ids: list) -> list[int]:
        """Replace the agent's A2A connection links (commits). The internal chat agent is never linkable.

        Raises:
            ValueError: the agent does not exist or is the hidden internal chat agent.
            A2AClientAppError: ``A2A_CONNECTION_NOT_FOUND`` for an unknown or foreign id (nothing written).
            ConflictError: ``A2A_LINK_CONFLICT`` when the links were changed concurrently.
        """
        from services.a2a_client.factory import build_offline_a2a_connection_service

        agent = AgentRepository.get_by_id(db, agent_id)
        if agent is None:
            raise ValueError("Agent not found")
        self._ensure_not_internal(agent)
        return build_offline_a2a_connection_service(db).link_to_agent(agent_id, [int(i) for i in ids])

    def save_agent(
        self,
        db: Session,
        app_id: int,
        agent_data: dict,
        agent_type: str,
        *,
        a2a_connection_ids: list[int] | None = None,
    ) -> int:
        """Create or update an agent and its A2A connection links; the single entry point for both routers.

        Unknown or foreign connection ids are rejected before anything is written. ``None`` leaves the links
        unchanged; a list replaces them. Linking commits after the agent save, so it is not atomic with it
        (like the MCP / tool / skill association updates).

        Raises:
            A2AClientAppError: ``A2A_CONNECTION_NOT_FOUND`` (400); nothing is saved.
            ConflictError: ``A2A_LINK_CONFLICT`` (409); the agent itself is already saved.
            ValueError: invalid agent data, or the hidden internal chat agent.
        """
        ids = None
        if a2a_connection_ids is not None:
            ids = self.validate_a2a_connection_ids(db, app_id, a2a_connection_ids)
        agent_id = self.create_or_update_agent(db, agent_data, agent_type)
        if ids is not None:
            self.update_agent_a2a_connections(db, agent_id, ids)
        return agent_id

    def update_agent_skills(self, db: Session, agent_id: int, skill_ids: list, form_data: dict = None):
        """Update agent skill associations.

        New attachments must be the app's own skills or enabled, non-colliding system skills (other apps' ids and
        disabled system skills are silently dropped). Existing associations that the client resubmits are RETAINED
        while the skill is still visible to the app, even if it has since been disabled, so disabling a system
        skill never silently detaches it from agents.
        """
        # Get the agent
        agent = AgentRepository.get_by_id(db, agent_id)
        if not agent:
            return
        self._ensure_not_internal(agent)

        # Convert skill_ids to list if it's not already
        if isinstance(skill_ids, str):
            skill_ids = [skill_ids]
        elif not isinstance(skill_ids, list):
            skill_ids = []

        # Agents without an app can never attach skills (system skills must not be treated as app skills)
        if agent.app_id is None:
            logger.warning("Agent %s has no app_id; skill associations were not updated", agent_id)
            return

        # Get existing skill associations
        existing_skills = {assoc.skill_id: assoc for assoc in AgentRepository.get_agent_skill_associations(db, agent_id)}

        # Convert skill_ids to set of integers
        requested_skill_ids = {int(id) for id in skill_ids if id}

        # NEW attachments must belong to the agent's app or be enabled system skills; ids from other apps and
        # disabled system skills are silently dropped.
        new_ids = requested_skill_ids - set(existing_skills)
        valid_skill_ids = SkillRepository.get_valid_skill_ids_for_app(db, new_ids, agent.app_id)
        # Existing associations that are resubmitted are RETAINED while the skill is still visible to the app,
        # even if it has been disabled since.
        retained_ids = SkillRepository.get_visible_skill_ids_for_app(
            db, requested_skill_ids & set(existing_skills), agent.app_id
        )
        valid_skill_ids = valid_skill_ids | retained_ids

        # Remove associations that are no longer needed
        for skill_id in existing_skills.keys():
            if skill_id not in valid_skill_ids:
                AgentRepository.delete_agent_skill_association(db, existing_skills[skill_id])

        # Update or create associations
        for skill_id in valid_skill_ids:
            description = form_data.get(f'skill_description_{skill_id}') if form_data else None

            if skill_id in existing_skills:
                # Update existing association
                existing_skills[skill_id].description = description
                db.add(existing_skills[skill_id])
            else:
                # Create new association
                AgentRepository.create_agent_skill_association(db, agent_id, skill_id, description)

        db.commit()

    @staticmethod
    def validate_middleware_selection(db: Session, app_id: int, middleware_ids: list, has_memory: bool) -> list:
        """Validate an agent's middleware selection and return the ids in chain order.

        Raises ValueError when the selection references middlewares outside the app,
        repeats a middleware type (LangChain rejects duplicate middleware instances),
        or uses human-in-the-loop without conversation memory (HITL needs the checkpointer
        to pause and resume).
        """
        ordered_ids = list(dict.fromkeys(int(mid) for mid in middleware_ids))
        middlewares = {m.middleware_id: m for m in MiddlewareRepository.get_by_ids_and_app_id(db, ordered_ids, app_id)}
        if len(middlewares) != len(ordered_ids):
            raise ValueError("One or more selected middlewares do not exist in this app")
        seen_types = set()
        for mid in ordered_ids:
            mw_type = middlewares[mid].middleware_type
            if mw_type in seen_types:
                raise ValueError(f"Only one {mw_type.value} middleware can be attached to an agent")
            seen_types.add(mw_type)
        if MiddlewareType.HUMAN_IN_THE_LOOP in seen_types and not has_memory:
            raise ValueError("Human-in-the-loop middlewares require conversation memory to be enabled")
        return ordered_ids

    @staticmethod
    def validate_current_middlewares(db: Session, app_id: int, agent_id: int, has_memory: bool) -> None:
        """Validate the agent's attached middlewares against new settings (e.g. memory turned off)."""
        current_ids = AgentRepository.get_agent_associations_dict(db, agent_id)['middleware_ids']
        AgentService.validate_middleware_selection(db, app_id, current_ids, has_memory)

    def update_agent_middlewares(self, db: Session, agent_id: int, ordered_ids: list):
        """Replace the agent's middleware chain; list position is the execution order."""
        # db.get hits the identity map: no extra round-trip when the caller already loaded the row.
        self._ensure_not_internal(db.get(Agent, agent_id))
        existing = {
            assoc.middleware_id: assoc
            for assoc in db.query(AgentMiddleware).filter(AgentMiddleware.agent_id == agent_id).all()
        }
        hitl_before = {
            mid for mid, assoc in existing.items()
            if assoc.middleware and assoc.middleware.middleware_type == MiddlewareType.HUMAN_IN_THE_LOOP
        }
        if hitl_before and not hitl_before.issubset(ordered_ids):
            from services import hitl_approval_service as approvals
            approvals.cancel_pending_for_agents(db, [agent_id], reason="approval_rules_changed")
        for mid, assoc in existing.items():
            if mid not in ordered_ids:
                db.delete(assoc)
        for position, mid in enumerate(ordered_ids):
            if mid in existing:
                existing[mid].order = position
            else:
                db.add(AgentMiddleware(agent_id=agent_id, middleware_id=mid, order=position))
        db.commit()

    def delete_agent(self, db: Session, agent_id: int) -> bool:
        """Delete agent"""
        # AD-10: capture app_id before deletion (OCRAgent is STI, so get_by_id covers it).
        agent = AgentRepository.get_by_id(db, agent_id)
        a2a_app_id = agent.app_id if agent else None
        # Scheduled tasks own conversations, files, temp silos and DBOS schedules
        # that a plain FK cascade would leave behind.
        try:
            from services.scheduled_task_service import ScheduledTaskService, default_orchestrator
            ScheduledTaskService(db, default_orchestrator()).purge_for_agent(agent_id)
        except Exception as exc:
            db.rollback()
            import logging
            logging.getLogger(__name__).warning(
                "Could not delete scheduled tasks of agent %s: %s", agent_id, exc
            )
        # Destroy all active sandboxes before deletion (IT-1)
        try:
            from services.sandbox_session_service import sandbox_session_service
            sandbox_session_service.destroy_all_for_agent(agent_id)
        except Exception as exc:
            # Sandbox cleanup failure must not block agent deletion
            import logging
            logging.getLogger(__name__).warning(
                "Could not destroy sandboxes for agent %s during deletion: %s",
                agent_id, exc
            )
        # Clear sandbox DB state for all conversations belonging to this agent
        try:
            from models.conversation import Conversation
            db.query(Conversation).filter(
                Conversation.agent_id == agent_id,
                Conversation.sandbox_session_id.isnot(None),
            ).update(
                {"sandbox_session_id": None, "sandbox_state": None},
                synchronize_session=False,
            )
            db.commit()
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                "Could not clear sandbox DB state for agent %s conversations: %s",
                agent_id, exc
            )
        from models.conversation import Conversation
        from services.conversation_service import ConversationService
        from services.file_management_service import FileManagementService

        conversation_ids = [
            row.conversation_id
            for row in db.query(Conversation.conversation_id).filter(Conversation.agent_id == agent_id)
        ]
        threads = ConversationService.release_agent_conversations(db, agent_id)
        if not AgentRepository.delete_by_id(db, agent_id):
            return False
        if a2a_app_id is not None:
            schedule_owner_purge(a2a_app_id, agent_id=agent_id)  # FR-22: sync, never raises
        # Only once the rows are gone: checkpoints and files are not transactional.
        ConversationService.delete_thread_histories_in_background(threads)
        FileManagementService().delete_agent_storage(agent_id, conversation_ids)
        return True

    def _remove_tool_references(self, db: Session, tool_id: int):
        """Remove all tool associations where this agent is used as a tool"""
        AgentRepository.remove_tool_references(db, tool_id)

    def update_agent_prompt(self, db: Session, agent_id: int, prompt_type: str, prompt: str) -> bool:
        """Update agent prompt (system or template)"""
        agent = AgentRepository.get_agent_by_id_and_type(db, agent_id)
        if not agent:
            return False
        
        # Update the appropriate prompt field directly
        if prompt_type == 'system':
            agent.system_prompt = prompt
        elif prompt_type == 'template':
            agent.prompt_template = self._resolve_prompt_template(prompt, None)
        else:
            return False
        
        # Save the changes
        db.commit()
        return True

    def get_agent_playground_data(self, db: Session, agent_id: int) -> Optional[Dict[str, Any]]:
        """Get agent playground data"""
        agent = AgentRepository.get_agent_by_id_and_type(db, agent_id)
        if not agent:
            return None
        
        return {
            "agent_id": agent.agent_id,
            "name": agent.name,
            "type": agent.type,
            "playground_url": f"/playground/{agent_id}"
        }

    def get_agent_analytics(self, db: Session, agent_id: int) -> Optional[Dict[str, Any]]:
        """Get agent analytics data"""
        agent = AgentRepository.get_agent_by_id_and_type(db, agent_id)
        if not agent:
            return None
        
        # Return analytics data with actual implementation placeholder
        return {
            "agent_id": agent.agent_id,
            "name": agent.name,
            "request_count": agent.request_count or 0,
            "analytics_data": "Analytics feature coming soon"
        } 
