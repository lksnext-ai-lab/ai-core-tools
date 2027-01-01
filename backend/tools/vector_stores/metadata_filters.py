"""
Metadata-aware filter construction for vector store retrieval.

Self-contained: no imports from ``tools.agentTools`` or ``services.silo_service``
to avoid circular import cycles.

Neither store's translation layer handles ``$and`` as a top-level key, so
``merge_filters_and`` combines filters field-by-field.  When the same (field, op)
pair appears in two dicts with different values the *first* dict wins (pinned /
agent-configured filters take priority over LLM-inferred ones).  Conflicts are
logged as WARNING without logging actual values (injection guard).

Security note: ``sanitize_metadata_value`` must NOT be applied to filter values —
filter values must match stored metadata exactly and are passed as SQL bind
parameters.  It is reserved for descriptions and enum labels embedded in LLM tool
definitions.  Applying it to filter values would silently corrupt matches.
"""

import math
import logging
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator

logger = logging.getLogger(__name__)


PGVECTOR_OPS: frozenset[str] = frozenset({"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in"})
QDRANT_OPS: frozenset[str] = frozenset({"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in"})

MAX_ENUM_VALUES: int = 25
MAX_EXAMPLE_VALUES: int = 10
MAX_FLAT_FILTER_IN_VALUES: int = 50

# Fields written during indexation that are always filterable regardless of metadata_definition.
SYSTEM_METADATA_FIELDS: frozenset[str] = frozenset({"page", "name", "url", "file_type"})

_SYSTEM_FIELD_TYPES: dict[str, str] = {
    "page": "int",
    "name": "str",
    "url": "str",
    "file_type": "str",
}

RANGE_OPS: frozenset[str] = frozenset({"$gt", "$gte", "$lt", "$lte"})
_NUMERIC_TYPES: frozenset[str] = frozenset({"int", "float"})
# Declared types whose range filters compare dates, when the bound is one.
_DATE_TYPES: frozenset[str] = frozenset({"date", "str"})

# ISO 8601 dates and datetimes. One definition for Python and PostgreSQL: only real calendar dates match, so
# PostgreSQL can cast whatever matches without raising.
_ISO_DATE = (
    r"(?!0000)([0-9]{4}-(0[13578]|1[02])-(0[1-9]|[12][0-9]|3[01])"
    r"|[0-9]{4}-(0[469]|11)-(0[1-9]|[12][0-9]|30)"
    r"|[0-9]{4}-02-(0[1-9]|1[0-9]|2[0-8])"
    r"|([0-9]{2}(0[48]|[2468][048]|[13579][26])|([02468][048]|[13579][26])00)-02-29)"
)
_ISO_TIME = r"[T ]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9](\.[0-9]{1,9})?)?"
_ISO_OFFSET = r"(Z|[+-](0[0-9]|1[0-4]):?[0-5][0-9])"
ISO_NAIVE_PATTERN: str = f"^{_ISO_DATE}({_ISO_TIME})?$"
ISO_AWARE_PATTERN: str = f"^{_ISO_DATE}{_ISO_TIME}{_ISO_OFFSET}$"

# Text that may be how a number or a boolean was stored. Whole numbers may be long ids; the bounds keep hostile
# digit strings cheap and within what int() and float() take.
_NUMBER_TEXT = re.compile(r"-?([0-9]{1,15}\.[0-9]{1,15}|[0-9]{1,40})")
_BOOL_TEXTS: dict[str, bool] = {"true": True, "True": True, "false": False, "False": False}

# Qdrant reads these in a field name as a path into nested values.
_QDRANT_PATH_CHARS = '.[]"\\'  # a backslash makes the server refuse the whole request
# A filter on these keys alone is taken as a Qdrant native filter, not as fields.
QDRANT_CLAUSE_NAMES: frozenset[str] = frozenset({"must", "should", "must_not", "min_should"})

# Other spellings a metadata definition may use for the types that are converted.
_TYPE_ALIASES: dict[str, str] = {"integer": "int", "number": "float", "boolean": "bool"}

_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous\s+)?instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+.*?instructions?", re.IGNORECASE),
    re.compile(r"system\s*prompt", re.IGNORECASE),
    re.compile(r"forget\s+(?:all\s+)?(?:previous\s+)?instructions?", re.IGNORECASE),
    re.compile(r"you\s+are\s+(?:now\s+)?", re.IGNORECASE),
    re.compile(r"act\s+as\s+", re.IGNORECASE),
    re.compile(r"jailbreak", re.IGNORECASE),
    re.compile(r"prompt\s+injection", re.IGNORECASE),
]


class MetadataFilterClause(BaseModel):
    """A single metadata filter predicate.

    For ``$in`` the value must be a list.  Field and op are validated at
    construction; ``validate_clauses`` applies per-backend operator whitelisting
    at runtime.
    """

    model_config = ConfigDict(arbitrary_types_allowed=False)

    field: str
    op: str
    value: Any

    @field_validator("field")
    @classmethod
    def field_must_be_non_empty(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("MetadataFilterClause.field must be a non-empty string")
        return stripped

    @field_validator("op")
    @classmethod
    def op_must_be_known(cls, v: str) -> str:
        all_ops = PGVECTOR_OPS | QDRANT_OPS
        if v not in all_ops:
            raise ValueError(
                f"MetadataFilterClause.op '{v}' is not in the known operator set "
                f"{sorted(all_ops)}"
            )
        return v


def flat_filter_clause(field: str, value: Any) -> "MetadataFilterClause | None":
    """Build the clause for one entry of a flat ``{field: value}`` caller filter.

    A list/tuple means "any of" (``$in``): scalar items only, de-duplicated in
    order and capped at ``MAX_FLAT_FILTER_IN_VALUES``.  Anything else is ``$eq``.
    Returns ``None`` when a list has no usable items.  Never raises.
    """
    if isinstance(value, (list, tuple)):
        items = [v for v in value if isinstance(v, (str, int, float, bool))]
        unique = list(dict.fromkeys(items))[:MAX_FLAT_FILTER_IN_VALUES]
        if not unique:
            return None
        try:
            return MetadataFilterClause(field=field, op="$in", value=unique)
        except ValueError:
            return None
    try:
        return MetadataFilterClause(field=field, op="$eq", value=value)
    except ValueError:
        return None


def ops_for_backend(vector_db_type: str) -> frozenset[str]:
    """Return the operator whitelist for the given backend. Defaults to QDRANT_OPS for unknowns."""
    if (vector_db_type or "").upper() == "PGVECTOR":
        return PGVECTOR_OPS
    return QDRANT_OPS


def parse_iso_datetime(value: Any) -> datetime | None:
    """The instant an ISO 8601 date or datetime string stands for (no offset: UTC), or None for anything else."""
    if not isinstance(value, str):
        return None
    if not (re.fullmatch(ISO_NAIVE_PATTERN, value) or re.fullmatch(ISO_AWARE_PATTERN, value)):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def equivalent_values(value: Any, *, excluding: bool = False) -> list[Any]:
    """The stored scalars a filter value is equal to, whatever JSON type they were stored with.

    This is what ``$eq``, ``$in`` and (negated, with ``excluding``) ``$ne`` mean in both stores, for a field or any
    element of a list field.

    A number or a boolean equals itself and its usual spellings as text: 5 and 5.0 equal "5" and "5.0", true equals
    "true" and "True". A text equals that exact text and the number or boolean it spells, not another spelling: "1.0"
    finds "1.0" and 1, never "1". ``excluding`` is wider, so that no spelling of the excluded value is left in: "1.0"
    then also leaves out "1".

    Text only spells a number or a boolean in the usual way, so these are just text: "007", "+5", "5.00", "1.50",
    "1e3", "-0", " 5", "TRUE", "yes". Nothing equals null, a list or a dict.

    Qdrant cannot tell the type of a stored value: its ``$ne`` still returns objects and nested lists.
    """
    if isinstance(value, bool):
        return [value, str(value).lower(), str(value)]
    if isinstance(value, str):
        if value in _BOOL_TEXTS:
            spelled: Any = _BOOL_TEXTS[value]
        elif _NUMBER_TEXT.fullmatch(value):
            spelled = float(value) if "." in value else int(value)
            if str(spelled) != value:
                return [value]
            if isinstance(spelled, float) and spelled.is_integer():
                spelled = int(spelled)
        else:
            return [value]
        if not excluding:
            return [value, spelled]
        return [value, *(same for same in equivalent_values(spelled) if same != value)]
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        whole = int(value)
        return [whole, str(whole), f"{whole}.0"]
    if isinstance(value, float) and math.isfinite(value):
        return [value, repr(value)]
    return []


def declared_field_types(metadata_definition: Any | None) -> dict[str, str]:
    """``{name: type}`` of the fields a filter can use: the declared ones plus the system fields, whose type wins."""
    fields = (metadata_definition.fields or []) if metadata_definition is not None else []
    declared = {f["name"]: f.get("type", "str") for f in fields if isinstance(f, dict) and f.get("name")}
    return {**declared, **_SYSTEM_FIELD_TYPES}


def validate_clauses(
    clauses: list[MetadataFilterClause],
    metadata_definition: Any | None,
    backend_ops: frozenset[str],
) -> list[MetadataFilterClause]:
    """Discard clauses that reference unknown fields or unsupported operators.

    When ``metadata_definition`` is None only ``SYSTEM_METADATA_FIELDS`` are
    allowed.  Rejected clauses are logged as WARNING without values.  Never raises.
    """
    allowed_fields = declared_field_types(metadata_definition)

    valid: list[MetadataFilterClause] = []
    for clause in clauses:
        if clause.field not in allowed_fields:
            logger.warning(
                "metadata_filters.validate_clauses: field '%s' not in allowed fields; clause discarded",
                clause.field,
            )
            continue
        if clause.op not in backend_ops:
            logger.warning(
                "metadata_filters.validate_clauses: op '%s' on field '%s' not in backend whitelist; clause discarded",
                clause.op,
                clause.field,
            )
            continue
        valid.append(clause)
    return valid


def _as_float(value: Any) -> int | float:
    """``value`` as a float, or as an integer when it is a whole number that a float would round (from 2^53 on).

    Raises:
        ValueError, TypeError, OverflowError: ``value`` is not a finite number.
    """
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Not a finite number")
    if isinstance(value, (str, int)) and abs(number) >= 2 ** 53:
        exact = Decimal(value)  # compares with a float exactly
        if exact == exact.to_integral_value() and exact != number:
            return int(exact)
    return number


def _convert_single_value(value: Any, field_type: str, field: str) -> tuple[Any, bool]:
    """Coerce *value* to *field_type*. Returns ``(converted, ok)``; ok=False on failure."""
    if value is None:
        logger.warning(
            "metadata_filters.convert_clause_types: None value for field '%s'; clause discarded",
            field,
        )
        return None, False

    try:
        if field_type == "int":
            return int(value), True
        if field_type == "float":
            return _as_float(value), True
        if field_type == "bool":
            if isinstance(value, bool):
                return value, True
            as_str = str(value).strip().lower()
            if as_str in {"true", "1", "yes"}:
                return True, True
            if as_str in {"false", "0", "no"}:
                return False, True
            raise ValueError(f"Cannot convert {value!r} to bool")
        return str(value) if not isinstance(value, str) else value, True
    except (ValueError, TypeError, OverflowError):  # OverflowError: int(infinity)
        logger.warning(
            "metadata_filters.convert_clause_types: cannot convert value for field '%s' to type '%s'; clause discarded",
            field,
            field_type,
        )
        return None, False


def convert_clause_types(
    clauses: list[MetadataFilterClause],
    metadata_definition: Any | None,
) -> list[MetadataFilterClause]:
    """Coerce clause values to the declared Python type for each field.

    System fields use ``_SYSTEM_FIELD_TYPES``; unknown types default to ``str``.
    For ``$in``, every element is converted individually — any failure discards
    the whole clause.  Failed conversions are logged as WARNING (no values).
    Never raises.
    """
    effective_type_map = declared_field_types(metadata_definition)

    result: list[MetadataFilterClause] = []
    for clause in clauses:
        field_type = effective_type_map.get(clause.field, "str")

        if clause.op == "$in":
            if not isinstance(clause.value, list):
                logger.warning(
                    "metadata_filters.convert_clause_types: $in value for field '%s' is not a list; clause discarded",
                    clause.field,
                )
                continue

            converted_list: list[Any] = []
            ok = True
            for item in clause.value:
                converted, item_ok = _convert_single_value(item, field_type, clause.field)
                if not item_ok:
                    ok = False
                    break
                converted_list.append(converted)

            if not ok:
                continue
            if not converted_list:
                logger.warning(
                    "metadata_filters.convert_clause_types: $in list for field '%s' is empty after conversion; clause discarded",
                    clause.field,
                )
                continue
            result.append(MetadataFilterClause(field=clause.field, op=clause.op, value=converted_list))
        else:
            converted, ok = _convert_single_value(clause.value, field_type, clause.field)
            if not ok:
                continue
            result.append(MetadataFilterClause(field=clause.field, op=clause.op, value=converted))

    return result


def to_backend_filter(clauses: list[MetadataFilterClause]) -> dict[str, Any]:
    """Translate clauses to a ``{field: {op: value}}`` dict accepted by both stores.

    Multiple clauses on the same field are merged into one field dict
    (AND at field level).  Duplicate (field, op) pairs keep the first value
    and log a WARNING.
    """
    result: dict[str, Any] = {}
    for clause in clauses:
        if clause.field not in result:
            result[clause.field] = {}
        if clause.op in result[clause.field]:
            if result[clause.field][clause.op] != clause.value:
                logger.warning(
                    "metadata_filters.to_backend_filter: duplicate (field='%s', op='%s'); keeping first value",
                    clause.field,
                    clause.op,
                )
        else:
            result[clause.field][clause.op] = clause.value
    return result


class FixedFilterError(ValueError):
    """The fixed filters of an agent cannot all be applied to a silo.

    ``problems`` holds ``(field, reason)`` pairs and never a filter value.
    """

    def __init__(self, problems: list[tuple[str, str]]):
        self.problems = problems
        self.fields = sorted({field for field, _ in problems})
        super().__init__("; ".join(reason for _, reason in problems))


def _exact_value(value: Any, field_type: str, field: str) -> tuple[Any, bool]:
    """``_convert_single_value`` without any conversion that would change what the filter means."""
    if not isinstance(value, (str, int, float, bool)):
        return None, False
    if isinstance(value, bool) and field_type != "bool":
        return None, False
    if field_type == "int" and isinstance(value, float) and not value.is_integer():
        return None, False  # int() would truncate: "< 5.5" would become "< 5"
    return _convert_single_value(value, field_type, field)


def _field_name_problem(field: str, vector_db_type: str) -> str | None:
    """Why the store would read a field name as something else than a field, or None."""
    if (vector_db_type or "").upper() == "PGVECTOR":
        if field.startswith("$"):
            return f"cannot filter by the field '{field}': a name starting with $ is read as an operator"
        return None
    if any(char in field for char in _QDRANT_PATH_CHARS):
        return f"cannot filter by the field '{field}' on Qdrant: its name has . [ ] \\ or \""
    if field in QDRANT_CLAUSE_NAMES:
        return f"cannot filter by the field '{field}' on Qdrant: the name is one of its filter clauses"
    return None


def _field_type(types: dict[str, str], field: str) -> str:
    """The declared type of a field, under its usual spelling."""
    field_type = str(types[field] or "str").strip().lower()
    return _TYPE_ALIASES.get(field_type, field_type)


def _is_true_or_false(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "false")


def loose_boolean_fields(fixed_filters: Any, metadata_definition: Any | None) -> set[str]:
    """Boolean fields with a saved fixed filter written as something else than true or false (yes, 1...).

    Only filters saved before saving required true or false; they still apply.
    """
    if not isinstance(fixed_filters, list) or not fixed_filters:
        return set()
    types = declared_field_types(metadata_definition)
    fields: set[str] = set()
    for item in fixed_filters:
        field = item.get("field") if isinstance(item, dict) else None
        if not isinstance(field, str) or field not in types:
            continue
        value = item.get("value")
        values = value if isinstance(value, list) else [value]
        if _field_type(types, field) == "bool" and not all(_is_true_or_false(v) for v in values):
            fields.add(field)
    return fields


def build_fixed_filter(
    fixed_filters: Any,
    metadata_definition: Any | None,
    vector_db_type: str,
    *,
    saving: bool = False,
) -> dict[str, Any]:
    """Backend filter of an agent's fixed filters for one silo: applied completely or not at all.

    A fixed filter may be what restricts access, so unlike ``build_filter_dict`` nothing is discarded.

    ``saving`` is set when the filters are being configured: a boolean then has to be written as true or false.
    Filters saved before keep the other spellings (yes, 1...).

    Raises:
        FixedFilterError: An unknown field or operator; on Qdrant, a field name it would read as a path; a range
            that is neither on a numeric field nor an ISO 8601 date on a ``date`` or ``str`` field; a value that cannot
            be converted exactly; a list without ``$in``; two different values for one field and operator; or a
            malformed entry.
    """
    if not fixed_filters:
        return {}
    if not isinstance(fixed_filters, list):
        raise FixedFilterError([("?", "has fixed filters that are not a list")])

    types = declared_field_types(metadata_definition)
    operators = ops_for_backend(vector_db_type)
    result: dict[str, Any] = {}
    problems: list[tuple[str, str]] = []
    for item in fixed_filters:
        try:
            clause = item if isinstance(item, MetadataFilterClause) else MetadataFilterClause(**item)
        except (TypeError, ValueError):
            field = str((item.get("field") if isinstance(item, dict) else None) or "?")
            problems.append((field, f"has a malformed filter on the field '{field}'"))
            continue
        field, op = clause.field, clause.op
        if field not in types:
            problems.append((field, f"does not declare the field '{field}'"))
            continue
        field_type = _field_type(types, field)
        if op not in operators:
            problems.append((field, f"does not support '{op}' on the field '{field}'"))
            continue
        name_problem = _field_name_problem(field, vector_db_type)
        if name_problem:
            problems.append((field, name_problem))
            continue
        if op in RANGE_OPS and field_type not in _NUMERIC_TYPES:
            if field_type not in _DATE_TYPES or parse_iso_datetime(clause.value) is None:
                problems.append((field, f"needs a number or an ISO 8601 date for '{op}' on the field '{field}'"))
                continue
        if op == "$in":
            values = clause.value if isinstance(clause.value, list) else []
        else:
            values = [clause.value]
        if saving and field_type == "bool" and not all(_is_true_or_false(v) for v in values):
            problems.append((field, f"needs true or false for the field '{field}'"))
            continue
        converted = [_exact_value(value, field_type, field) for value in values]
        if not converted or not all(ok for _, ok in converted):
            problems.append((field, f"cannot use the value given for the field '{field}'"))
            continue
        value = [v for v, _ in converted] if op == "$in" else converted[0][0]
        if result.setdefault(field, {}).setdefault(op, value) != value:
            problems.append((field, f"has two different values for the field '{field}' and '{op}'"))

    if problems:
        raise FixedFilterError(problems)
    return result


def describe_filter(filter_metadata: Any) -> str:
    """The fields and operators of a filter, for logs: never its values."""
    if not isinstance(filter_metadata, dict) or not filter_metadata:
        return "no filter"
    parts = []
    for field, spec in filter_metadata.items():
        if isinstance(spec, dict):
            operators = ",".join(op for op in spec if op in PGVECTOR_OPS | QDRANT_OPS) or "?"
        else:  # plain equality, or the list of a native filter clause
            operators = "..." if isinstance(spec, list) else "$eq"
        parts.append(f"{field!r} {operators}")
    return ", ".join(parts)


def merge_filters_and(*filter_dicts: dict[str, Any]) -> dict[str, Any]:
    """Merge Mongo-style filter dicts with AND semantics.

    Neither store supports a ``$and`` top-level key, so merging is done at the
    field / operator level.  The first dict wins on (field, op) conflicts —
    pinned / agent-level filters always beat LLM-inferred ones when passed first.
    Conflicts are logged as WARNING without logging actual values.
    """
    merged: dict[str, Any] = {}

    for filter_dict in filter_dicts:
        for field, spec in filter_dict.items():
            if field not in merged:
                merged[field] = dict(spec) if isinstance(spec, dict) else spec
                continue

            if not isinstance(spec, dict):
                if merged[field] != spec:
                    logger.warning(
                        "metadata_filters.merge_filters_and: conflict on field '%s'; keeping first value",
                        field,
                    )
                continue

            if not isinstance(merged[field], dict):
                logger.warning(
                    "metadata_filters.merge_filters_and: conflict on field '%s' (plain vs op dict); keeping first value",
                    field,
                )
                continue

            for op, value in spec.items():
                if op in merged[field]:
                    if merged[field][op] != value:
                        logger.warning(
                            "metadata_filters.merge_filters_and: conflict on field '%s' op '%s'; keeping first value",
                            field,
                            op,
                        )
                else:
                    merged[field][op] = value

    return merged


def sanitize_metadata_value(value: str, max_len: int = 80) -> str:
    """Sanitize a string for safe embedding in LLM tool definitions.

    Must NOT be applied to filter values — filter values must match stored
    metadata exactly and are passed as SQL bind parameters.  Applying this
    function to filter values would silently corrupt matches.

    Applies in order: NFKC normalization, removal of invisible format characters (Unicode Cf, which can hide or
    split an instruction), whitespace collapse, removal of
    injection-facilitating punctuation (`` ` <>{} ``), neutralization of
    known prompt-injection patterns, re-collapse, truncation to *max_len*.
    Never raises.
    """
    if not isinstance(value, str):
        return value  # type: ignore[return-value]

    sanitized = unicodedata.normalize("NFKC", value)
    sanitized = "".join(char for char in sanitized if unicodedata.category(char) != "Cf")
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    sanitized = sanitized.translate(str.maketrans("", "", "`<>{}"))

    for pattern in _INJECTION_PATTERNS:
        sanitized = pattern.sub("", sanitized)

    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    return sanitized[:max_len]


def build_filter_dict(
    clauses: list[MetadataFilterClause],
    metadata_definition: Any | None,
    vector_db_type: str,
) -> dict[str, Any]:
    """Build a backend-ready filter dict from a list of clauses.

    Runs the full pipeline: ``ops_for_backend`` → ``validate_clauses`` →
    ``convert_clause_types`` → ``to_backend_filter``.  Invalid clauses are
    discarded with WARNING log entries (no values logged).  Never raises.
    """
    backend_ops = ops_for_backend(vector_db_type)
    valid = validate_clauses(clauses, metadata_definition, backend_ops)
    typed = convert_clause_types(valid, metadata_definition)
    return to_backend_filter(typed)
