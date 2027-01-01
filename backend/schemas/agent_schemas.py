import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing import ClassVar, Literal, Optional, List, Dict, Any
from datetime import datetime
from models.agent import DEFAULT_AGENT_TEMPERATURE, DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
from schemas.service_lifecycle_schemas import ServiceLifecycleWarningSchema

_VALID_RAG_SEARCH_TYPES = {"similarity", "mmr", "similarity_score_threshold"}

_A2A_NAME_MAX_LEN = 255
_A2A_DESCRIPTION_MAX_LEN = 1000
_A2A_MAX_TAGS = 20
_A2A_TAG_MAX_LEN = 50
_A2A_MAX_EXAMPLES = 20
_A2A_EXAMPLE_MAX_LEN = 500
# Raw-list caps applied before dedupe/trim, so a caller can't force an expensive
# per-item normalization pass with an oversized payload. The user-facing cap
# (post-dedupe) stays 20; this is only a cheap upfront guard.
_A2A_RAW_LIST_MAX_LEN = 100
_VALID_A2A_CARD_VISIBILITY = {"public", "api_key"}

# The public API validates the body before the API key, so its lists need a limit. Also caps import files
# (export_schemas), where each silo entry costs queries and may create a silo.
_MAX_AGENT_SILOS = 100

_SILO_ID_REJECTED = "silo_id is no longer accepted: use silo_ids (a list of silo ids)"
_OCR_SILO_ID_REJECTED = "OCR agents have no silos: remove silo_id"

# Unicode categories rejected by clean_a2a_text: Cc (control) and Cf (format,
# e.g. zero-width/bidi-override characters). NUL (U+0000) is category Cc and is
# always rejected. \n and \t are Cc too, so they're allowed explicitly where the
# caller opts in via allow_newline/allow_tab.
_REJECTED_UNICODE_CATEGORIES = {"Cc", "Cf"}


def clean_a2a_text(value: str, *, allow_newline: bool = False, allow_tab: bool = False) -> str:
    """Reject NUL and other Unicode control/format characters from free text.

    Shared by every A2A text field (name/description overrides, each skill tag,
    each example) so the hygiene rule is defined exactly once. Exported for
    step_010's export/import validators to reuse rather than duplicate.

    Args:
        value: The already-stripped string to check.
        allow_newline: When True, ``\\n`` is not rejected (used by descriptions
            and examples, never by the single-line name override or tags).
        allow_tab: When True, ``\\t`` is not rejected.

    Returns:
        The input string, unchanged, if it contains no disallowed character.

    Raises:
        ValueError: If the string contains NUL or another Cc/Cf character not
            explicitly allowed.
    """
    for ch in value:
        if ch == "\n" and allow_newline:
            continue
        if ch == "\t" and allow_tab:
            continue
        if unicodedata.category(ch) in _REJECTED_UNICODE_CATEGORIES:
            raise ValueError("must not contain control or non-printable characters")
    return value


class A2AAgentFieldsMixin(BaseModel):
    """Shared A2A (Agent2Agent protocol) per-agent fields + validators (step_009, FR-3).

    Mixed into the agent create/update and read schemas so the field set, caps and
    normalization are defined exactly once. Not exposed on the public API schemas
    (``PublicAgentSchema``, ``PublicAgentDetailSchema``): A2A config is edited only
    through the internal agent API.

    Also mixed into ``schemas.export_schemas.ExportAgentSchema`` (step_010, FR-24,
    AC-39), so export/import reuse these exact caps and validators instead of
    duplicating them. Import treats the file as untrusted input and always forces
    ``a2a_enabled=False`` after validation, but that forcing happens in
    ``AgentImportService`` (see ``_a2a_import_fields``), never in this mixin or in
    ``ExportAgentSchema`` itself, so the schema stays a faithful round-trip of
    whatever the file actually contains.

    ``a2a_enabled`` and ``a2a_card_visibility`` are intentionally **not** ``Optional``:
    there is no "unset" meaning for either (FR-3 defines them as bool / a 2-value
    enum with a default), so an explicit JSON ``null`` must be a 422, never silently
    coerced to the default. Omitting the key entirely (vs. sending it) is handled by
    the router via ``model_fields_set``, so a partial update that never mentions A2A
    fields leaves the persisted values untouched instead of resetting them.
    """
    a2a_enabled: bool = False
    a2a_card_visibility: Literal["public", "api_key"] = "public"
    a2a_name_override: Optional[str] = None
    a2a_description_override: Optional[str] = None
    a2a_skill_tags: Optional[List[str]] = Field(default_factory=list, max_length=_A2A_RAW_LIST_MAX_LEN)
    a2a_examples: Optional[List[str]] = Field(default_factory=list, max_length=_A2A_RAW_LIST_MAX_LEN)

    @field_validator("a2a_name_override")
    @classmethod
    def _validate_a2a_name_override(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > _A2A_NAME_MAX_LEN:
            raise ValueError(f"a2a_name_override must be at most {_A2A_NAME_MAX_LEN} characters")
        return clean_a2a_text(v)

    @field_validator("a2a_description_override")
    @classmethod
    def _validate_a2a_description_override(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > _A2A_DESCRIPTION_MAX_LEN:
            raise ValueError(
                f"a2a_description_override must be at most {_A2A_DESCRIPTION_MAX_LEN} characters"
            )
        return clean_a2a_text(v, allow_newline=True, allow_tab=True)

    @field_validator("a2a_skill_tags")
    @classmethod
    def _validate_a2a_skill_tags(cls, v: Optional[List[str]]) -> List[str]:
        if not v:
            return []
        seen: set = set()
        result: List[str] = []
        for raw in v:
            tag = (raw or "").strip()
            if not tag:
                continue
            key = tag.lower()
            if key in seen:
                continue
            seen.add(key)
            result.append(clean_a2a_text(tag))
        if len(result) > _A2A_MAX_TAGS:
            raise ValueError(f"a2a_skill_tags must have at most {_A2A_MAX_TAGS} items")
        for tag in result:
            if len(tag) > _A2A_TAG_MAX_LEN:
                raise ValueError(f"each a2a_skill_tags item must be at most {_A2A_TAG_MAX_LEN} characters")
        return result

    @field_validator("a2a_examples")
    @classmethod
    def _validate_a2a_examples(cls, v: Optional[List[str]]) -> List[str]:
        if not v:
            return []
        result = [
            clean_a2a_text(ex.strip(), allow_newline=True, allow_tab=True)
            for ex in v if ex and ex.strip()
        ]
        if len(result) > _A2A_MAX_EXAMPLES:
            raise ValueError(f"a2a_examples must have at most {_A2A_MAX_EXAMPLES} items")
        for example in result:
            if len(example) > _A2A_EXAMPLE_MAX_LEN:
                raise ValueError(
                    f"each a2a_examples item must be at most {_A2A_EXAMPLE_MAX_LEN} characters"
                )
        return result


def _reject_repeated_ids(ids: List[int], field: str) -> None:
    if len(set(ids)) != len(ids):
        raise ValueError(f"{field} has repeated silo ids")


class SiloIdsMixin(BaseModel):
    """``silo_ids`` of the agent create/update requests of both APIs.

    Omitted leaves the silos unchanged (see ``model_fields_set``), ``[]`` detaches all, ``null`` is rejected. The
    former ``silo_id`` is rejected whatever its value, so it is never silently ignored.
    """
    ocr_only: ClassVar[bool] = False

    silo_ids: List[int] = Field(
        default_factory=list, max_length=_MAX_AGENT_SILOS, description="Attached silos, in order"
    )

    @model_validator(mode="before")
    @classmethod
    def reject_silo_id(cls, data: Any) -> Any:
        if isinstance(data, dict) and "silo_id" in data:
            is_ocr = cls.ocr_only or data.get("type") == "ocr_agent"
            raise ValueError(_OCR_SILO_ID_REJECTED if is_ocr else _SILO_ID_REJECTED)
        return data

    @field_validator("silo_ids")
    @classmethod
    def validate_silo_ids(cls, v: List[int]) -> List[int]:
        _reject_repeated_ids(v, "silo_ids")
        return v


class AgentSiloSettingSchema(BaseModel):
    """Settings of one attached silo (internal API only). Each one is optional: omitted = unchanged."""
    silo_id: int
    can_get_files: Optional[bool] = None
    can_save_files: Optional[bool] = None

    @field_validator("can_get_files", "can_save_files")
    @classmethod
    def reject_null(cls, v: Optional[bool]) -> bool:
        if v is None:  # Only reached by an explicit null: defaults are not validated
            raise ValueError("a silo setting is true or false; omit it to leave it unchanged")
        return v


class AttachedSiloSchema(BaseModel):
    """One silo attached to an agent, as returned by the internal agent detail."""
    model_config = ConfigDict(from_attributes=True)

    silo_id: int
    name: Optional[str] = None
    vector_db_type: Optional[str] = None
    has_repository: bool
    can_get_files: bool
    can_save_files: bool
    metadata_definition: Optional[Dict[str, Any]] = None  # {"fields": [...]}


class RagConfigFieldsMixin(BaseModel):
    """Shared per-agent RAG retrieval-config fields + validators (step_008).

    Mixed into the agent create/update request schemas so the field set and the
    validation bounds are defined exactly once. Values are persisted on the Agent
    model; precedence (caller > agent > system) is resolved at execution time by
    ``resolve_search_params``.
    """
    rag_k: Optional[int] = None
    rag_search_type: Optional[str] = None
    rag_score_threshold: Optional[float] = None
    rag_max_retrieval_calls: Optional[int] = None
    rag_fixed_filters: Optional[List[dict]] = None

    @field_validator("rag_k")
    @classmethod
    def validate_rag_k(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (1 <= v <= 100):
            raise ValueError("rag_k must be between 1 and 100")
        return v

    @field_validator("rag_search_type")
    @classmethod
    def validate_rag_search_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_RAG_SEARCH_TYPES:
            raise ValueError(f"rag_search_type must be one of {sorted(_VALID_RAG_SEARCH_TYPES)}")
        return v

    @field_validator("rag_score_threshold")
    @classmethod
    def validate_rag_score_threshold(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("rag_score_threshold must be between 0 and 1")
        return v

    @field_validator("rag_max_retrieval_calls")
    @classmethod
    def validate_rag_max_retrieval_calls(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (1 <= v <= 20):
            raise ValueError("rag_max_retrieval_calls must be between 1 and 20")
        return v

    @field_validator("rag_fixed_filters")
    @classmethod
    def validate_rag_fixed_filters(cls, v: Optional[List[dict]]) -> Optional[List[dict]]:
        if v is None:
            return v
        from tools.vector_stores.metadata_filters import MetadataFilterClause
        validated: List[dict] = []
        for elem in v:
            clause = MetadataFilterClause(**elem)
            validated.append(clause.model_dump())
        return validated


class ExposedChatFiltersMixin(BaseModel):
    """Shared ``exposed_chat_filters`` field + validator.

    Agent-level (not silo-scoped): a whitelist of metadata field NAMES the
    designer allows end users to pick a value for as chat-time dropdown
    filters. Distinct from ``rag_fixed_filters`` (admin-pinned, always
    applied on every retrieval) — this is just a whitelist of names the
    Playground/Marketplace chat UI may surface as end-user-selectable
    dropdowns. Doesn't require a silo since an orchestrator often has none
    of its own — its candidate fields are unioned from its attached
    subagents' silos too.
    """
    exposed_chat_filters: Optional[List[str]] = []

    @field_validator("exposed_chat_filters")
    @classmethod
    def validate_exposed_chat_filters(cls, v: Optional[List[str]]) -> List[str]:
        if not v:
            return []
        return list(dict.fromkeys(s.strip() for s in v if isinstance(s, str) and s.strip()))


class RuntimeSearchParamsSchema(BaseModel):
    """Bounds for caller-supplied runtime search params on the public chat API.

    Acts as a validation gate only: a DoS guard so an API-key holder cannot force a
    huge retrieval (k/fetch_k) per turn. Tuning fields share the agent-config bounds;
    `filter` values are whitelisted later in the retrieval pipeline. Unknown keys are
    ignored here (they are dropped by ``resolve_search_params`` anyway).
    """
    k: Optional[int] = None
    search_type: Optional[str] = None
    score_threshold: Optional[float] = None
    fetch_k: Optional[int] = None
    lambda_mult: Optional[float] = None
    filter: Optional[Dict[str, Any]] = None

    @field_validator("k", "fetch_k")
    @classmethod
    def validate_positive_k(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not (1 <= v <= 100):
            raise ValueError("must be between 1 and 100")
        return v

    @field_validator("search_type")
    @classmethod
    def validate_search_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_RAG_SEARCH_TYPES:
            raise ValueError(f"must be one of {sorted(_VALID_RAG_SEARCH_TYPES)}")
        return v

    @field_validator("score_threshold", "lambda_mult")
    @classmethod
    def validate_unit_interval(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and not (0.0 <= v <= 1.0):
            raise ValueError("must be between 0 and 1")
        return v

# ==================== AGENT SCHEMAS ====================

class AgentListItemSchema(BaseModel):
    """Schema for agent list items"""
    agent_id: int
    name: str
    description: Optional[str] = None
    type: str  # "agent", "ocr_agent", etc.
    is_tool: bool
    created_at: Optional[datetime] = None
    last_used_date: Optional[datetime] = None
    request_count: int
    service_id: Optional[int] = None
    ai_service: Optional[Dict[str, Any]] = None  # AI service details
    silo_ids: List[int] = []  # attached silos, in order
    marketplace_visibility: Optional[str] = None
    is_frozen: bool = False
    a2a_enabled: bool = False
    lifecycle_warnings: List[ServiceLifecycleWarningSchema] = []

    model_config = ConfigDict(from_attributes=True)


class AgentDetailSchema(BaseModel):
    """Schema for detailed agent information"""
    agent_id: int
    name: str
    description: str
    system_prompt: str
    prompt_template: str
    type: str
    is_tool: bool
    has_memory: bool
    enable_code_interpreter: bool = False
    skill_router_enabled: bool = False
    server_tools: List[str] = []
    memory_max_messages: int = 20
    memory_max_tokens: Optional[int] = 4000
    memory_summarize_threshold: int = DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
    service_id: Optional[int] = None
    sandbox_service_id: Optional[int] = None
    silo_ids: List[int] = []
    attached_silos: List[AttachedSiloSchema] = []  # same order as silo_ids
    output_parser_id: Optional[int] = None
    temperature: float = DEFAULT_AGENT_TEMPERATURE
    tool_ids: List[int] = []
    mcp_config_ids: List[int] = []
    a2a_connection_ids: List[int] = []
    skill_ids: List[int] = []
    middleware_ids: List[int] = []
    created_at: Optional[datetime] = None
    last_used_date: Optional[datetime] = None
    request_count: int
    # OCR-specific fields
    vision_service_id: Optional[int] = None
    vision_system_prompt: Optional[str] = None
    text_system_prompt: Optional[str] = None
    # Media processing configuration (playground media upload)
    transcription_service_id: Optional[int] = None
    video_ai_service_id: Optional[int] = None
    media_embedding_service_id: Optional[int] = None
    media_forced_language: Optional[str] = None
    media_chunk_min_duration: int = 30
    media_chunk_max_duration: int = 120
    media_chunk_overlap: int = 5
    # Output parser information for playground
    output_parser: Optional[Dict[str, Any]] = None
    # Form data for editing
    ai_services: List[Dict[str, Any]]
    sandbox_services: List[Dict[str, Any]]
    silos: List[Dict[str, Any]]
    output_parsers: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]
    mcp_configs: List[Dict[str, Any]]
    skills: List[Dict[str, Any]]
    middlewares: List[Dict[str, Any]] = []
    marketplace_visibility: Optional[str] = None
    marketplace_profile: Optional[Dict[str, Any]] = None
    is_frozen: bool = False
    # RAG retrieval config (step_008)
    rag_k: Optional[int] = None
    rag_search_type: Optional[str] = None
    rag_score_threshold: Optional[float] = None
    rag_max_retrieval_calls: Optional[int] = None
    rag_fixed_filters: Optional[List[dict]] = None
    exposed_chat_filters: List[str] = []
    # A2A (Agent2Agent protocol) configuration (step_009, FR-3)
    a2a_enabled: bool = False
    a2a_card_visibility: Literal["public", "api_key"] = "public"
    a2a_name_override: Optional[str] = None
    a2a_description_override: Optional[str] = None
    a2a_skill_tags: List[str] = []
    a2a_examples: List[str] = []
    a2a_card_url: Optional[str] = None
    a2a_rpc_url: Optional[str] = None
    lifecycle_warnings: List[ServiceLifecycleWarningSchema] = []

    model_config = ConfigDict(from_attributes=True)


class CreateUpdateAgentSchema(SiloIdsMixin, RagConfigFieldsMixin, ExposedChatFiltersMixin, A2AAgentFieldsMixin):
    """Schema for creating or updating an agent"""
    name: str
    description: Optional[str] = ""
    system_prompt: Optional[str] = ""
    prompt_template: Optional[str] = ""
    type: str = "agent"  # "agent", "ocr_agent"
    is_tool: bool = False
    has_memory: bool = False
    enable_code_interpreter: bool = False
    skill_router_enabled: bool = False
    server_tools: Optional[List[str]] = []
    memory_max_messages: Optional[int] = 20
    memory_max_tokens: Optional[int] = 4000
    memory_summarize_threshold: Optional[int] = DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
    service_id: Optional[int] = None
    sandbox_service_id: Optional[int] = None
    # Only the listed silos change; omitted = unchanged.
    silo_settings: List[AgentSiloSettingSchema] = Field(default_factory=list, max_length=_MAX_AGENT_SILOS)
    output_parser_id: Optional[int] = None
    temperature: Optional[float] = DEFAULT_AGENT_TEMPERATURE
    tool_ids: Optional[List[int]] = []
    mcp_config_ids: Optional[List[int]] = []
    # None = leave the agent's A2A connection links untouched; a list replaces them.
    a2a_connection_ids: Optional[List[int]] = Field(default=None, max_length=100)
    skill_ids: Optional[List[int]] = []
    # None = leave the agent's middlewares untouched; a list replaces them (order = chain order).
    middleware_ids: Optional[List[int]] = None
    # OCR-specific fields
    vision_service_id: Optional[int] = None
    vision_system_prompt: Optional[str] = None
    text_system_prompt: Optional[str] = None
    # Media processing configuration (playground media upload)
    transcription_service_id: Optional[int] = None
    video_ai_service_id: Optional[int] = None
    # Embedding service used to vectorize media/documents into the session's
    # temp playground silo. Required for conversational agents (has_memory),
    # which rely on that silo to recall documents across turns.
    media_embedding_service_id: Optional[int] = None
    media_forced_language: Optional[str] = None
    media_chunk_min_duration: Optional[int] = Field(default=30, ge=1, le=3600)
    media_chunk_max_duration: Optional[int] = Field(default=120, ge=1, le=3600)
    media_chunk_overlap: Optional[int] = Field(default=5, ge=0, le=600)

    @field_validator("silo_settings")
    @classmethod
    def validate_silo_settings(cls, v: List[AgentSiloSettingSchema]) -> List[AgentSiloSettingSchema]:
        _reject_repeated_ids([setting.silo_id for setting in v], "silo_settings")
        return v

    @model_validator(mode="after")
    def _validate_media_config(self) -> "CreateUpdateAgentSchema":
        mn = self.media_chunk_min_duration
        mx = self.media_chunk_max_duration
        ov = self.media_chunk_overlap
        if mn is not None and mx is not None and mn > mx:
            raise ValueError(
                "media_chunk_min_duration must not exceed media_chunk_max_duration"
            )
        if ov is not None and mx is not None and ov >= mx:
            raise ValueError(
                "media_chunk_overlap must be smaller than media_chunk_max_duration"
            )
        if self.type == "agent" and self.has_memory and not self.media_embedding_service_id:
            raise ValueError(
                "media_embedding_service_id is required for conversational agents (has_memory)"
            )
        return self


class UpdatePromptSchema(BaseModel):
    """Schema for updating agent prompts"""
    type: str  # "system" or "template"
    prompt: str


# ==================== PUBLIC API SCHEMAS ====================

class PublicAgentSchema(BaseModel):
    """Public agent schema for API responses"""
    model_config = ConfigDict(from_attributes=True)
    
    agent_id: int
    name: str
    description: Optional[str] = None
    type: str
    status: Optional[str] = None
    is_tool: bool
    has_memory: Optional[bool] = None
    create_date: Optional[datetime] = None
    request_count: int
    silo_ids: List[int] = []


class PublicAgentDetailSchema(BaseModel):
    """Detailed public agent schema for API responses"""
    model_config = ConfigDict(from_attributes=True)

    agent_id: int
    name: str
    description: Optional[str] = None
    type: str
    status: Optional[str] = None
    is_tool: bool
    has_memory: Optional[bool] = None
    memory_max_messages: Optional[int] = 20
    memory_max_tokens: Optional[int] = 4000
    memory_summarize_threshold: Optional[int] = DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
    system_prompt: Optional[str] = None
    prompt_template: Optional[str] = None
    create_date: Optional[datetime] = None
    request_count: int
    service_id: Optional[int] = None
    silo_ids: List[int] = []
    output_parser_id: Optional[int] = None
    temperature: Optional[float] = DEFAULT_AGENT_TEMPERATURE
    # OCR-specific fields
    vision_service_id: Optional[int] = None
    vision_system_prompt: Optional[str] = None
    text_system_prompt: Optional[str] = None
    # RAG retrieval config (step_008)
    rag_k: Optional[int] = None
    rag_search_type: Optional[str] = None
    rag_score_threshold: Optional[float] = None
    rag_max_retrieval_calls: Optional[int] = None
    rag_fixed_filters: Optional[List[dict]] = None


class CreateAgentRequestSchema(SiloIdsMixin, RagConfigFieldsMixin):
    """Schema for creating a new agent via public API"""
    name: str
    description: Optional[str] = ""
    type: Literal["agent"] = "agent"
    is_tool: bool = False
    has_memory: bool = False
    memory_max_messages: Optional[int] = 20
    memory_max_tokens: Optional[int] = 4000
    memory_summarize_threshold: Optional[int] = DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
    system_prompt: Optional[str] = ""
    prompt_template: Optional[str] = ""
    service_id: Optional[int] = None
    output_parser_id: Optional[int] = None
    temperature: Optional[float] = DEFAULT_AGENT_TEMPERATURE
    tool_ids: Optional[List[int]] = []
    mcp_config_ids: Optional[List[int]] = []
    a2a_connection_ids: Optional[List[int]] = Field(default=None, max_length=100)
    skill_ids: Optional[List[int]] = []


class CreateOCRAgentRequestSchema(SiloIdsMixin):
    """Schema for creating a new OCR agent via public API"""
    ocr_only: ClassVar[bool] = True

    name: str
    description: Optional[str] = ""
    is_tool: bool = False
    has_memory: bool = False
    memory_max_messages: Optional[int] = 20
    memory_max_tokens: Optional[int] = 4000
    memory_summarize_threshold: Optional[int] = DEFAULT_MEMORY_SUMMARIZE_THRESHOLD
    service_id: Optional[int] = None
    vision_service_id: Optional[int] = None
    vision_system_prompt: Optional[str] = ""
    text_system_prompt: Optional[str] = ""
    output_parser_id: Optional[int] = None
    temperature: Optional[float] = DEFAULT_AGENT_TEMPERATURE
    tool_ids: Optional[List[int]] = []
    mcp_config_ids: Optional[List[int]] = []
    a2a_connection_ids: Optional[List[int]] = Field(default=None, max_length=100)
    skill_ids: Optional[List[int]] = []


class UpdateAgentRequestSchema(SiloIdsMixin, RagConfigFieldsMixin):
    """Schema for updating an existing agent via public API"""
    name: Optional[str] = None
    description: Optional[str] = None
    is_tool: Optional[bool] = None
    has_memory: Optional[bool] = None
    memory_max_messages: Optional[int] = None
    memory_max_tokens: Optional[int] = None
    memory_summarize_threshold: Optional[int] = None
    system_prompt: Optional[str] = None
    prompt_template: Optional[str] = None
    service_id: Optional[int] = None
    output_parser_id: Optional[int] = None
    temperature: Optional[float] = None
    tool_ids: Optional[List[int]] = None
    mcp_config_ids: Optional[List[int]] = None
    a2a_connection_ids: Optional[List[int]] = Field(default=None, max_length=100)
    skill_ids: Optional[List[int]] = None


class UpdateOCRAgentRequestSchema(SiloIdsMixin):
    """Schema for updating an existing OCR agent via public API"""
    ocr_only: ClassVar[bool] = True

    name: Optional[str] = None
    description: Optional[str] = None
    is_tool: Optional[bool] = None
    has_memory: Optional[bool] = None
    memory_max_messages: Optional[int] = None
    memory_max_tokens: Optional[int] = None
    memory_summarize_threshold: Optional[int] = None
    service_id: Optional[int] = None
    vision_service_id: Optional[int] = None
    vision_system_prompt: Optional[str] = None
    text_system_prompt: Optional[str] = None
    output_parser_id: Optional[int] = None
    temperature: Optional[float] = None
    tool_ids: Optional[List[int]] = None
    mcp_config_ids: Optional[List[int]] = None
    a2a_connection_ids: Optional[List[int]] = Field(default=None, max_length=100)
    skill_ids: Optional[List[int]] = None


class PublicAgentsResponseSchema(BaseModel):
    """Multiple agents response for public API"""
    agents: List[PublicAgentSchema]


class PublicAgentResponseSchema(BaseModel):
    """Single agent response for public API"""
    agent: PublicAgentDetailSchema


class PublicChatFilterFieldSchema(BaseModel):
    """Distinct values for one chat-time metadata filter field, public API."""
    field_name: str
    values: List[str]
