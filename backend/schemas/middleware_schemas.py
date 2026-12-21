from datetime import datetime
import json
import re
import unicodedata
from typing import TYPE_CHECKING, Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    PrivateAttr,
    StrictBool,
    StrictInt,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

from models.middleware import MiddlewareType
from utils.config import Config
from utils.tool_policy_errors import ToolPolicyConfigError

if TYPE_CHECKING:  # pragma: no cover
    from tools.middleware.tool_policy import CompiledPolicy

# ==================== PER-TYPE CONFIG ====================
#
# Each middleware type has a strict config model. Configs are validated on write
# (CreateUpdateMiddlewareSchema) and re-validated when the agent chain is built, so
# a malformed stored config can never reach a LangChain middleware constructor.

AI_SERVICE_PATTERN = r"^(agent_llm|ai_service:\d+)$"
# Detectors built into langchain's PIIMiddleware (no custom detector needed).
BuiltinPIIType = Literal["email", "credit_card", "ip", "mac_address", "url"]
HITLDecision = Literal["approve", "edit", "reject"]
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 3600
MIN_APPROVAL_TIMEOUT_SECONDS = 60
# Upper bound for any middleware's approval timeout (env, default 7 days).
MAX_APPROVAL_TIMEOUT_SECONDS: int = Config.get_int_env_var("HITL_MAX_APPROVAL_TTL_SECONDS", default=604_800)


class _StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SummarizationConfig(_StrictConfig):
    summarization_model: str = Field("agent_llm", pattern=AI_SERVICE_PATTERN)
    # None = derived from the agent model's context window (see tools/middleware/factory.py).
    trigger_tokens: Optional[int] = Field(None, ge=500, le=1_000_000)
    keep_messages: int = Field(20, ge=1, le=500)
    # None = bounded by the summary model's context window (minus a prompt overhead) and never trimmed
    # for a conversation that stayed on one model; the earlier summary is kept when trimming (tools/middleware/factory.py).
    trim_tokens: Optional[int] = Field(None, ge=500, le=1_000_000)


class CallLimitConfig(_StrictConfig):
    max_calls: int = Field(..., ge=1, le=10_000)


class LLMDetectorConfig(_StrictConfig):
    enabled: bool = False
    ai_service: str = Field("agent_llm", pattern=AI_SERVICE_PATTERN)
    extra_entities: List[str] = Field(default_factory=list, max_length=20)

    @field_validator("extra_entities")
    @classmethod
    def _clean_entities(cls, v: List[str]) -> List[str]:
        cleaned = list(dict.fromkeys(e.strip() for e in v if e and e.strip()))
        if any(len(e) > 50 for e in cleaned):
            raise ValueError("each extra entity must be at most 50 characters")
        return cleaned


class PIIConfig(_StrictConfig):
    pii_types: List[BuiltinPIIType] = Field(..., min_length=1)
    strategy: Literal["redact", "mask", "hash", "block"] = "redact"
    apply_to_input: bool = True
    apply_to_output: bool = True
    apply_to_tool_results: bool = True
    llm_detector: Optional[LLMDetectorConfig] = None

    @model_validator(mode="after")
    def _check(self) -> "PIIConfig":
        self.pii_types = list(dict.fromkeys(self.pii_types))
        if not (self.apply_to_input or self.apply_to_output or self.apply_to_tool_results):
            raise ValueError("enable at least one of apply_to_input, apply_to_output or apply_to_tool_results")
        return self


class HITLToolConfig(_StrictConfig):
    allowed_decisions: List[HITLDecision] = Field(..., min_length=1)

    @field_validator("allowed_decisions")
    @classmethod
    def _dedupe(cls, v: List[str]) -> List[str]:
        return list(dict.fromkeys(v))


class HITLConfig(_StrictConfig):
    interrupt_on: Dict[str, HITLToolConfig] = Field(..., min_length=1)
    description_prefix: str = Field("Tool execution requires approval", max_length=500)
    # An unanswered approval is rejected after this long (never approved).
    approval_timeout_seconds: int = Field(DEFAULT_APPROVAL_TIMEOUT_SECONDS, ge=MIN_APPROVAL_TIMEOUT_SECONDS)

    @field_validator("approval_timeout_seconds")
    @classmethod
    def _cap_timeout(cls, v: int) -> int:
        if v > MAX_APPROVAL_TIMEOUT_SECONDS:
            raise ValueError(f"approval_timeout_seconds must be at most {MAX_APPROVAL_TIMEOUT_SECONDS}")
        return v

    @field_validator("interrupt_on")
    @classmethod
    def _tool_names(cls, v: Dict[str, HITLToolConfig]) -> Dict[str, HITLToolConfig]:
        for name in v:
            if not name or len(name) > 128:
                raise ValueError("tool names must be 1-128 characters")
        return v


class GuardrailsInput(_StrictConfig):
    block_malicious_prompts: bool = True
    block_jailbreak: bool = True


class GuardrailsOutput(_StrictConfig):
    prevent_pii_leakage: bool = True
    block_toxic_biased: bool = True
    enforce_business_facts: bool = True


class GuardrailsConfig(_StrictConfig):
    input: GuardrailsInput = Field(default_factory=GuardrailsInput)
    output: GuardrailsOutput = Field(default_factory=GuardrailsOutput)
    custom_prompt: str = Field("", max_length=4000)


# ---- tool_authorization ----
# Structural validation only; compilation into engine constraints is done by tools/middleware/tool_policy.py.
# Error paths reported to clients have the form ``tools.<tool>.args.<arg>[.<field>]`` (see
# ``tool_policy_error_loc``); the frontend relies on this format.


def _scalar_tag(v: Any) -> Optional[str]:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    return None


def _number_tag(v: Any) -> Optional[str]:
    tag = _scalar_tag(v)
    return tag if tag in ("int", "float") else None


_FiniteFloat = Annotated[float, Field(strict=True, allow_inf_nan=False)]

JsonScalar = Annotated[
    Union[
        Annotated[StrictBool, Tag("bool")],
        Annotated[StrictInt, Tag("int")],
        Annotated[_FiniteFloat, Tag("float")],
        Annotated[str, Field(strict=True, max_length=1000), Tag("str")],
    ],
    Discriminator(_scalar_tag, custom_error_type="json_scalar",
                  custom_error_message="must be a string (max 1000 characters), number or boolean"),
]
JsonNumber = Annotated[
    Union[Annotated[StrictInt, Tag("int")], Annotated[_FiniteFloat, Tag("float")]],
    Discriminator(_number_tag, custom_error_type="json_number", custom_error_message="must be a finite number"),
]

ARG_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_\-]*")
SERVER_TOOL_PREFIX = "server:"
SERVER_TOOL_KEY_PATTERN = re.compile(r"server:[a-z0-9_]+")
# Each regex/pattern/url_pattern costs real memory and CPU in the engine when compiled (tens of ms and MBs for a
# large regex), so the number per policy is capped.
MAX_PATTERN_RULES = 32
_PATTERN_RULE_TYPES = frozenset({"regex", "pattern", "url_pattern"})
MAX_TOOL_RULES = 500
MAX_ARGS_PER_TOOL = 50
MAX_POLICY_BYTES = 256 * 1024
MAX_TOTAL_ARG_RULES = 2000
MAX_TOTAL_LIST_VALUES = 10_000
_RULE_TAGS = frozenset({
    "any", "exact", "one_of", "not_one_of", "pattern", "regex", "range", "subpath", "url_safe", "url_pattern",
    "cidr", "shlex",
})
_UNION_TAGS = frozenset({"bool", "int", "float", "str"})


def tool_policy_error_loc(loc: tuple) -> str:
    """Render a pydantic error ``loc`` as ``tools.<tool>.args.<arg>[.<field>]``.

    Drops the discriminator segments (rule type tag and scalar union tags) that pydantic inserts.
    """
    parts = list(loc)
    head, rest = parts[:4], parts[4:]
    if len(head) == 4 and head[0] == "tools" and head[2] == "args":
        if rest and rest[0] in _RULE_TAGS:
            rest = rest[1:]
        while rest and rest[-1] in _UNION_TAGS:
            rest = rest[:-1]
        parts = head + rest
    return ".".join(str(p) for p in parts)


class ArgRuleAny(_StrictConfig):
    type: Literal["any"]


class ArgRuleExact(_StrictConfig):
    type: Literal["exact"]
    value: JsonScalar


class _ScalarListRule(_StrictConfig):
    values: List[JsonScalar] = Field(..., min_length=1, max_length=200)


class ArgRuleOneOf(_ScalarListRule):
    type: Literal["one_of"]


class ArgRuleNotOneOf(_ScalarListRule):
    type: Literal["not_one_of"]


class ArgRulePattern(_StrictConfig):
    type: Literal["pattern"]
    pattern: str = Field(..., min_length=1, max_length=500)


class ArgRuleRegex(_StrictConfig):
    type: Literal["regex"]
    pattern: str = Field(..., min_length=1, max_length=500)


class ArgRuleRange(_StrictConfig):
    type: Literal["range"]
    min: Optional[JsonNumber] = None
    max: Optional[JsonNumber] = None

    @model_validator(mode="after")
    def _check(self) -> "ArgRuleRange":
        if self.min is None and self.max is None:
            raise ValueError("range needs at least one of min or max")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must be <= max")
        return self


class ArgRuleSubpath(_StrictConfig):
    type: Literal["subpath"]
    root: str = Field(..., min_length=1, max_length=1000)


class ArgRuleUrlSafe(_StrictConfig):
    type: Literal["url_safe"]
    allow_domains: List[Annotated[str, Field(min_length=1, max_length=253)]] = Field(
        ..., min_length=1, max_length=100)


class ArgRuleUrlPattern(_StrictConfig):
    type: Literal["url_pattern"]
    pattern: str = Field(..., min_length=1, max_length=1000)


class ArgRuleCidr(_StrictConfig):
    type: Literal["cidr"]
    cidr: str = Field(..., min_length=1, max_length=64)


class ArgRuleShlex(_StrictConfig):
    type: Literal["shlex"]
    allow: List[Annotated[str, Field(min_length=1, max_length=200)]] = Field(..., min_length=1, max_length=100)


ArgRule = Annotated[
    Union[
        ArgRuleAny, ArgRuleExact, ArgRuleOneOf, ArgRuleNotOneOf, ArgRulePattern, ArgRuleRegex,
        ArgRuleRange, ArgRuleSubpath, ArgRuleUrlSafe, ArgRuleUrlPattern, ArgRuleCidr, ArgRuleShlex,
    ],
    Field(discriminator="type"),
]


def _check_key(name: str, what: str) -> None:
    if not 1 <= len(name) <= 128:
        raise ValueError(f"{what} must be 1-128 characters")
    if name != name.strip():
        raise ValueError(f"{what} must not start or end with whitespace")
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in name):
        raise ValueError(f"{what} must not contain control or format characters")
    if "*" in name:  # a capability named "*" would match every tool in the engine
        raise ValueError(f"{what} must not contain '*'")


class ToolRule(_StrictConfig):
    """Rules of one tool. An empty ``args`` allows the tool with any arguments, and then ``allow_unknown_args``
    has no effect (it only matters when at least one argument has a rule)."""
    args: Dict[str, ArgRule] = Field(default_factory=dict, max_length=MAX_ARGS_PER_TOOL)
    allow_unknown_args: bool = False

    @field_validator("args")
    @classmethod
    def _arg_names(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        for name in v:
            if not 1 <= len(name) <= 128 or not ARG_NAME_PATTERN.fullmatch(name):
                raise ValueError("argument names must be 1-128 characters: letters, digits, '_' or '-'")
        return v


class ToolAuthorizationConfig(_StrictConfig):
    default: Literal["deny", "allow"] = "deny"
    mode: Literal["enforce", "observe"] = "observe"
    tools: Dict[str, ToolRule] = Field(default_factory=dict, max_length=MAX_TOOL_RULES)

    # Filled by the policy translator on validation; typed as ``CompiledPolicy`` there. Never serialized.
    _compiled: Any = PrivateAttr(default=None)

    @property
    def compiled(self) -> Optional["CompiledPolicy"]:
        """Compiled policy (set by the ``_compile`` validator, so it is present on every validated config)."""
        return self._compiled

    @model_validator(mode="before")
    @classmethod
    def _bounded_size(cls, data: Any) -> Any:
        if isinstance(data, dict):
            try:
                size = len(json.dumps(data))
            except (TypeError, ValueError):
                return data
            if size > MAX_POLICY_BYTES:
                raise ValueError("tool policy is too large (max 256 KiB)")
        return data

    @field_validator("tools")
    @classmethod
    def _tool_keys(cls, v: Dict[str, ToolRule]) -> Dict[str, ToolRule]:
        for name, rule in v.items():
            _check_key(name, "tool names")
            if name.lower().startswith(SERVER_TOOL_PREFIX):
                if not SERVER_TOOL_KEY_PATTERN.fullmatch(name):
                    raise ValueError("server tool names must match server:[a-z0-9_]+")
                if rule.args:
                    raise ValueError("server tools only accept allow/deny (no argument rules)")
        return v

    @model_validator(mode="after")
    def _check(self) -> "ToolAuthorizationConfig":
        if self.default == "deny" and self.mode == "enforce" and not self.tools:
            raise ValueError(
                "default=deny with no tools would block every tool call; add tools or use mode=observe"
            )
        rules = [r for t in self.tools.values() for r in t.args.values()]
        if len(rules) > MAX_TOTAL_ARG_RULES:
            raise ValueError(f"tool policy has too many argument rules (max {MAX_TOTAL_ARG_RULES})")
        if sum(1 for r in rules if r.type in _PATTERN_RULE_TYPES) > MAX_PATTERN_RULES:
            raise ToolPolicyConfigError("tools", "too many pattern rules")
        if sum(len(r.values) for r in rules if isinstance(r, _ScalarListRule)) > MAX_TOTAL_LIST_VALUES:
            raise ValueError(f"tool policy has too many one_of/not_one_of values (max {MAX_TOTAL_LIST_VALUES})")
        return self

    @model_validator(mode="after")
    def _compile(self) -> "ToolAuthorizationConfig":
        # Local import: tools.middleware.tool_policy imports this module (schemas <-> tools cycle).
        from tools.middleware.tool_policy import compile_policy

        # ToolPolicyConfigError (path + fixed reason) is a ValueError: pydantic keeps the instance in the error
        # ``ctx`` and CreateUpdateMiddlewareSchema renders it. ToolPolicyError (engine unavailable) is not a
        # ValueError, so pydantic lets it propagate.
        self._compiled = compile_policy(self)
        return self


CONFIG_MODELS: Dict[MiddlewareType, type[BaseModel]] = {
    MiddlewareType.SUMMARIZATION: SummarizationConfig,
    MiddlewareType.MODEL_CALL_LIMIT: CallLimitConfig,
    MiddlewareType.TOOL_CALL_LIMIT: CallLimitConfig,
    MiddlewareType.PII: PIIConfig,
    MiddlewareType.HUMAN_IN_THE_LOOP: HITLConfig,
    MiddlewareType.GUARDRAILS: GuardrailsConfig,
    MiddlewareType.TOOL_AUTHORIZATION: ToolAuthorizationConfig,
}


def parse_middleware_config(middleware_type: MiddlewareType, config: Optional[Dict[str, Any]]) -> BaseModel:
    """Validate a raw config dict for the given type. Raises pydantic.ValidationError."""
    return CONFIG_MODELS[middleware_type].model_validate(config or {})


# The only types whose config can reference an AI service (see ``referenced_ai_service_ids``).
AI_SERVICE_REFERENCING_TYPES = frozenset({MiddlewareType.SUMMARIZATION, MiddlewareType.PII})


def referenced_ai_service_ids(config: BaseModel) -> List[int]:
    """AIService ids referenced by a validated config (``ai_service:<id>`` values)."""
    refs: List[str] = []
    if isinstance(config, SummarizationConfig):
        refs.append(config.summarization_model)
    elif isinstance(config, PIIConfig) and config.llm_detector and config.llm_detector.enabled:
        refs.append(config.llm_detector.ai_service)
    return [int(r.split(":", 1)[1]) for r in refs if r.startswith("ai_service:")]


# ==================== API SCHEMAS ====================

class MiddlewareListItemSchema(BaseModel):
    """Schema for middleware list items"""
    middleware_id: int
    name: str
    description: Optional[str] = ""
    middleware_type: str
    config: Optional[Dict[str, Any]] = None
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class MiddlewareDetailSchema(MiddlewareListItemSchema):
    """Schema for detailed middleware information"""


class CreateUpdateMiddlewareSchema(BaseModel):
    """Create/update payload. ``config`` is validated against ``middleware_type``."""
    name: str = Field(..., min_length=1, max_length=100)
    description: Optional[str] = Field("", max_length=1000)
    middleware_type: MiddlewareType
    config: Optional[Dict[str, Any]] = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be blank")
        return v

    @field_validator("middleware_type", mode="before")
    @classmethod
    def _type_from_value(cls, v: Any) -> Any:
        # Accept the public value ("pii"), as the API always has.
        if isinstance(v, str):
            try:
                return MiddlewareType(v)
            except ValueError:
                valid = ", ".join(t.value for t in MiddlewareType)
                raise ValueError(f"must be one of: {valid}") from None
        return v

    @model_validator(mode="after")
    def _validate_config(self) -> "CreateUpdateMiddlewareSchema":
        try:
            parsed = parse_middleware_config(self.middleware_type, self.config)
        except ValidationError as exc:
            first = exc.errors()[0]
            msg = first["msg"]
            if self.middleware_type == MiddlewareType.TOOL_AUTHORIZATION:
                loc = tool_policy_error_loc(first["loc"]) or "config"
                if first["type"] == "union_tag_invalid":
                    msg = "unknown rule type"  # pydantic would echo the submitted tag
                cause = (first.get("ctx") or {}).get("error")
                if isinstance(cause, ToolPolicyConfigError):
                    loc, msg = cause.path, cause.reason
            else:
                loc = ".".join(str(p) for p in first["loc"]) or "config"
            raise ValueError(f"invalid config for {self.middleware_type.value} ({loc}): {msg}") from None
        self.config = parsed.model_dump()
        return self
