"""Translator between Mattin tool policies and the Tenuo engine (compile, issue, evaluate).

This is the ONLY backend module that imports ``tenuo`` and it does so lazily (``_tenuo()``), so the library is
never loaded unless a tool-authorization policy is validated, minted or evaluated. Callers get a closed
vocabulary (``ERROR_TYPES``), never Tenuo types, messages or ``EnforcementResult`` objects.

Security properties kept here (see the plan's AD-1..AD-4, AD-7, AD-10, AD-16, AD-17):

* Only the explicit, in-process Tenuo primitives are used: constraint constructors, ``SigningKey``,
  ``Warrant.mint_builder`` and ``enforce_tool_call(_async)``. No Tenuo framework adapter, global
  configuration, key registry, cloud client or audit logger is ever touched.
* Environment variables that could make Tenuo phone home or change its global mode are removed before the first
  import, and the ``tenuo`` logger is pinned to WARNING.
* Tenuo's observe mode flips every denial into ``allowed=True, observed=True`` process-wide (a fail-open switch).
  Before minting and before every evaluation we fail closed unless the engine is in ENFORCE mode with no runtime
  installed, ``trusted_roots`` is always passed explicitly, and ``observed`` results count as denials.
* Nothing derived from tool arguments is ever logged or returned: Tenuo's ``denial_reason``, ``arguments`` and
  exception messages echo user input, so decisions carry only closed-vocabulary codes, an argument *name*
  (``field``, and only when it is one of the evaluated argument names) and the warrant id.
* Tenuo's built-in ``TOOL_SCHEMAS`` risk table (critical tools such as ``run_code`` / ``execute_sql`` are denied
  unless they carry "recommended" constraints) is disabled on every call: only our policy decides.
* Regular expressions / globs from a policy are validated through Tenuo's own constructors and evaluated only by
  Tenuo's engine (never Python ``re`` / ``fnmatch`` against LLM-controlled arguments).

An argument-less tool rule allows any arguments, so ``allow_unknown_args`` only matters when the rule has at least
one argument rule.

``TurnWarrant`` holds a ``BoundWarrant`` that can be neither pickled nor deep-copied. It must live only in the
middleware instance of the turn (closure / attribute) and NEVER in LangGraph state, the checkpoint or the DB.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import os
import posixpath
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

from schemas.middleware_schemas import SERVER_TOOL_KEY_PATTERN, SERVER_TOOL_PREFIX
from utils.logger import get_logger
from utils.tool_policy_errors import TOOL_POLICY_RETRY_AFTER_S, ToolPolicyConfigError, ToolPolicyError

if TYPE_CHECKING:  # pragma: no cover - the schema imports this module lazily (no import cycle at runtime)
    from schemas.middleware_schemas import ToolAuthorizationConfig

logger = get_logger(__name__)

MAX_WARRANT_TTL_SECS = 7_776_000
MAX_SAFE_INT = 2**53
# Static regex budget (checked before the engine builds anything): see ``_check_regex_static``.
MAX_REGEX_LENGTH = 512
MAX_REGEX_REPEAT = 50
# Expanded-size budget of a regex (see ``_regex_cost``). Calibrated against the real engine on Linux/x86-64
# (tenuo 0.3.11): one cost unit of a Unicode class (\\w, \\p{..}) is 64 weight and ~0.19 ms / ~0.06 MB to build;
# a unit of "." or a negated class is 4 weight (measured ~0.003 ms and negligible memory). Therefore:
#   per pattern  1600 = 25 Unicode-class units -> ~4.5 ms, ~1.5 MB;
#   per policy  16000 = 250 units             -> ~48 ms,  ~15 MB in total.
WEIGHT_LITERAL = 1
WEIGHT_WIDE = 4
WEIGHT_UNICODE = 64
PATTERN_COST_CAP = 1600
POLICY_COST_CAP = 16000
# The compiled-policy cache is bounded by weight (1 + pattern cost + list values // VALUES_PER_WEIGHT per entry):
# a retained Unicode-heavy unit costs ~0.001 MB and a list value ~0.000074 MB (measured ~0.74 MB per 10k one_of
# values), i.e. one weight unit ~0.001 MB for both, so this budget keeps the cache under ~64 MB in the worst case.
POLICY_CACHE_WEIGHT_BUDGET = 64_000
VALUES_PER_WEIGHT = 10
ERROR_TYPES = (
    "tool_not_allowed",
    "constraint_violation",
    "missing_argument",
    "expired",
    "invalid_arguments",
    "evaluation_error",
    "policy_denied",
)
# Outcomes Tenuo reports for malformed input (non-JSON values, internal faults): never a policy verdict.
_TENUO_FAULT_TYPES = frozenset({"tenuo_error", "internal_error"})

# Variables that would connect Tenuo to a control plane, load keys or flip its global mode.
_SCRUBBED_ENV_VARS = (
    "TENUO_CONNECT_TOKEN",
    "TENUO_CONTROL_PLANE_URL",
    "TENUO_API_KEY",
    "TENUO_AUTHORIZER_NAME",
    "TENUO_SIGNING_KEY",
    "TENUO_MODE",
    "TENUO_TRUSTED_ROOTS",
    "TENUO_ISSUER_KEY",
    "TENUO_ROOT_KEY",
)


# ==================== lazy engine import ====================

@dataclass(frozen=True)
class _Engine:
    """The few Tenuo names the translator uses, resolved once."""
    Wildcard: Any
    Exact: Any
    OneOf: Any
    NotOneOf: Any
    Pattern: Any
    Regex: Any
    Range: Any
    Subpath: Any
    UrlSafe: Any
    UrlPattern: Any
    Cidr: Any
    Shlex: Any
    SigningKey: Any
    Warrant: Any
    enforce_tool_call: Any
    enforce_tool_call_async: Any
    enforce_mode: Any
    get_config: Any
    get_runtime: Any


class _NoSchemas:
    """Truthy, always-empty stand-in for Tenuo's ``TOOL_SCHEMAS``.

    ``enforce_tool_call(_async)`` does ``schemas or TOOL_SCHEMAS``: an empty dict falls back to the built-in risk
    table (which denies tools such as ``run_code`` / ``execute_sql`` regardless of our policy), so we pass an
    object that is truthy but knows no tool.
    """

    def __bool__(self) -> bool:
        return True

    def get(self, _name: Any, default: Any = None) -> Any:
        return default


_NO_SCHEMAS = _NoSchemas()

_engine: Optional[_Engine] = None
_engine_lock = threading.Lock()
_import_failure_logged = False
_engine_retry_at = 0.0  # monotonic time before which a failed import is not retried
ENGINE_RETRY_BACKOFF_S = float(TOOL_POLICY_RETRY_AFTER_S)
ENGINE_LOCK_TIMEOUT_S = 5.0


def scrub_environment() -> None:
    """Remove the unsupported ``TENUO_*`` variables from the environment (names only are logged). Call at process
    start; the lazy call in ``_tenuo()`` stays as backup. Never imports Tenuo."""
    removed = [name for name in _SCRUBBED_ENV_VARS if name in os.environ]
    for name in removed:
        os.environ.pop(name, None)
    if removed:
        # Names only: never the values.
        logger.warning("Removed Tenuo environment variables that are not supported by this deployment: %s",
                       ", ".join(removed))


def warm_engine() -> None:
    """Load the engine now (blocking: ~0.3-0.6 s the first time). Run it in a thread from async code.
    Raises ``ToolPolicyError(engine_unavailable)``."""
    _tenuo()


def _tenuo() -> _Engine:
    """Import Tenuo once (lazy, thread-safe). Any failure -> ``ToolPolicyError(reason="engine_unavailable")``.

    A failed import is remembered for ``ENGINE_RETRY_BACKOFF_S`` (monotonic clock): calls in that window fail at once
    instead of repeating the expensive import, and the import is retried afterwards (a transient failure heals).
    """
    global _engine
    engine = _engine
    if engine is not None:
        return engine
    # Bounded wait: another thread may be importing (slow disk). Timing out is not an import failure: no back-off.
    if not _engine_lock.acquire(timeout=ENGINE_LOCK_TIMEOUT_S):
        raise ToolPolicyError(reason="engine_unavailable")
    try:
        return _import_engine_locked()
    finally:
        _engine_lock.release()


def _import_engine_locked() -> _Engine:
    """Import body of ``_tenuo`` (``_engine_lock`` held)."""
    global _engine, _import_failure_logged, _engine_retry_at
    if _engine is not None:
        return _engine
    if time.monotonic() < _engine_retry_at:
        raise ToolPolicyError(reason="engine_unavailable")
    try:
        scrub_environment()
        logging.getLogger("tenuo").setLevel(logging.ERROR)
        import tenuo  # noqa: PLC0415 - the one and only import of the library
        import tenuo.config  # noqa: PLC0415
        import tenuo.runtime  # noqa: PLC0415

        logging.getLogger("tenuo").setLevel(logging.ERROR)
        _engine = _Engine(
            Wildcard=tenuo.Wildcard, Exact=tenuo.Exact, OneOf=tenuo.OneOf, NotOneOf=tenuo.NotOneOf,
            Pattern=tenuo.Pattern, Regex=tenuo.Regex, Range=tenuo.Range, Subpath=tenuo.Subpath,
            UrlSafe=tenuo.UrlSafe, UrlPattern=tenuo.UrlPattern, Cidr=tenuo.Cidr, Shlex=tenuo.Shlex,
            SigningKey=tenuo.SigningKey, Warrant=tenuo.Warrant,
            enforce_tool_call=tenuo.enforce_tool_call,
            enforce_tool_call_async=tenuo.enforce_tool_call_async,
            enforce_mode=tenuo.config.EnforcementMode.ENFORCE,
            get_config=tenuo.config.get_config,
            get_runtime=tenuo.runtime.get_runtime,
        )
    except Exception as exc:  # noqa: BLE001 - any import/attribute failure means "no engine"
        _engine_retry_at = time.monotonic() + ENGINE_RETRY_BACKOFF_S
        if not _import_failure_logged:
            _import_failure_logged = True
            logger.warning("tool_policy engine unavailable (%s)", type(exc).__name__)
        raise ToolPolicyError(reason="engine_unavailable") from None
    _import_failure_logged = False  # a later failure after recovery is logged again
    return _engine


_unsafe_logged = False
_mint_unsafe_logged = False


def _engine_state(engine: _Engine) -> tuple[bool, bool]:
    """(mode_enforce, runtime_installed); an unreadable state counts as unsafe."""
    try:
        return engine.get_config().mode is engine.enforce_mode, engine.get_runtime() is not None
    except Exception:  # noqa: BLE001
        return False, True


def _engine_is_unsafe(engine: _Engine) -> bool:
    mode_enforce, runtime_installed = _engine_state(engine)
    return (not mode_enforce) or runtime_installed


def _log_engine_unsafe(engine: _Engine, *, at_mint: bool) -> None:
    """Once per process (closed values only): Tenuo's global state is a fail-open switch."""
    global _unsafe_logged, _mint_unsafe_logged
    mode_enforce, runtime_installed = _engine_state(engine)
    with _engine_lock:
        already = _mint_unsafe_logged if at_mint else _unsafe_logged
        if at_mint:
            _mint_unsafe_logged = True
        else:
            _unsafe_logged = True
    if not already:
        log = logger.warning if at_mint else logger.error
        log("tool_policy engine state is unsafe (%s) mode_enforce=%s runtime_installed=%s",
            "mint refused" if at_mint else "calls denied", mode_enforce, runtime_installed)


def _assert_engine_pristine(engine: _Engine) -> None:
    """Build-time guard: fail closed if Tenuo is in observe mode or has a runtime installed."""
    if _engine_is_unsafe(engine):
        _log_engine_unsafe(engine, at_mint=True)
        raise ToolPolicyError(reason="engine_unavailable")


# ==================== vocabulary ====================

def map_error_type(tenuo_error_type: Optional[str]) -> str:
    """Map a Tenuo ``error_type`` into the closed vocabulary (unknown -> ``policy_denied``)."""
    if isinstance(tenuo_error_type, str):
        if tenuo_error_type in ERROR_TYPES:
            return tenuo_error_type
        if tenuo_error_type in _TENUO_FAULT_TYPES:
            return "evaluation_error"
    return "policy_denied"


# ==================== compiled model ====================

@dataclass(frozen=True, slots=True)
class CompiledRule:
    constraints: Mapping[str, Any]
    ruled_args: frozenset[str]
    required_args: frozenset[str]  # ruled args whose rule is not "any"
    allow_unknown_args: bool


@dataclass(frozen=True, slots=True)
class CompiledPolicy:
    mode: str
    default: str
    rules: Mapping[str, CompiledRule]
    server_allowed: frozenset[str]
    pattern_count: int = 0  # regex/pattern/url_pattern constraints
    pattern_cost: int = 0  # summed regex cost (``_regex_cost``): what the engine retains for this policy
    value_count: int = 0  # total one_of/not_one_of/url_safe/shlex list entries: retained by the compiled constraints


def is_offered(policy: CompiledPolicy, name: str) -> bool:
    """Whether the tool is shown to the model at all (no engine involved)."""
    return name in policy.rules or name in policy.server_allowed or policy.default == "allow"


# ==================== semantic validation helpers ====================

_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SHLEX_COMMAND = re.compile(r"[A-Za-z0-9_./+:@-]+")


def _is_plain_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_ints(values: Iterable[Any], reason: str, path: str) -> None:
    for v in values:
        if _is_plain_int(v) and abs(v) > MAX_SAFE_INT:
            raise ToolPolicyConfigError(path, reason)


def _normalize_domain(raw: str) -> str:
    """Validate one ``allow_domains`` entry and return its lowercase ASCII (IDNA) form; raises ValueError."""
    host = raw
    wildcard = host.startswith("*.")
    if wildcard:
        host = host[2:]
    if not host or "*" in host or host.startswith(".") or host.endswith(".") or host != host.strip():
        raise ValueError
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError from None
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253:  # a lone TLD (or "*.tld") would allow a whole zone
        raise ValueError
    if not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError
    if labels[-1].isdigit():  # IP literals / numeric TLDs are not domains
        raise ValueError
    return ("*." if wildcard else "") + host


def _normalize_subpath(root: str) -> str:
    if "\x00" in root or not root.startswith("/"):
        raise ValueError
    if ".." in root.split("/"):
        raise ValueError
    if posixpath.normpath(root) != root:
        raise ValueError
    return root


try:  # Python 3.11+ moved the regex parser
    import re._parser as _re_parser  # noqa: PLC0415
except ImportError:  # pragma: no cover
    import sre_parse as _re_parser  # type: ignore[no-redef]  # noqa: PLC0415

_UNBOUNDED = getattr(_re_parser, "MAXREPEAT", 2**32 - 1)
_REPEAT_OPS = tuple(
    getattr(_re_parser, n) for n in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT") if hasattr(_re_parser, n)
)

_INLINE_FLAGS = re.compile(r"\(\?([A-Za-z-]*)[:)]")
# Whitespace or "#" inside a counted quantifier: Rust ignores it (in verbose mode), Python reads a literal.
_SPACED_QUANTIFIER = re.compile(r"\{[0-9,\s#]*[\s#][0-9,\s#]*\}")
_SET_OPERATORS = frozenset({"&&", "--", "~~", "||"})


def _normalize_regex(pattern: str) -> str:
    """Return a Python-parsable stand-in for ``pattern`` or raise ValueError.

    Anything the Python parser would read differently from Rust's is rejected here, so the cost computed on the
    Python tree is the cost the engine pays: the verbose flag ``x`` in any inline-flag group (Rust then ignores
    whitespace inside ``{}``), whitespace or ``#`` inside a ``{..}`` quantifier, nested classes and class set
    operators (``[a&&b]``, ``[a--b]``, ``[[:alpha:]]``). ``\\p{..}`` / ``\\pL`` / ``\\P..`` (Rust only) are
    replaced by ``\\w``, a class of the same (Unicode) weight. Constructs Python cannot parse (``\\Q..\\E``,
    ``\\x{..}``, ``(?<name>..)``, unknown inline flags such as ``(?U)``, ``(?R)``) are rejected by its parser.
    """
    out: list[str] = []
    n = len(pattern)
    i = 0
    in_class = False
    while i < n:
        c = pattern[i]
        if c == "\\":
            if i + 1 >= n:
                raise ValueError
            nxt = pattern[i + 1]
            if nxt in "pP":
                if i + 2 >= n:
                    raise ValueError
                if pattern[i + 2] == "{":
                    end = pattern.find("}", i + 3)
                    if end < 0 or end - i > 80:
                        raise ValueError
                    i = end + 1
                elif pattern[i + 2].isalpha():
                    i += 3
                else:
                    raise ValueError
                out.append("\\w")
                continue
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if in_class:
            if c == "[" or pattern[i:i + 2] in _SET_OPERATORS:
                raise ValueError
            if c == "]":
                in_class = False
        elif c == "[":
            in_class = True
            out.append(c)
            i += 1
            if i < n and pattern[i] == "^":
                out.append("^")
                i += 1
            if i < n and pattern[i] == "]":  # a leading "]" is a literal in both engines
                out.append("\\]")
                i += 1
            continue
        elif c == "(":
            m = _INLINE_FLAGS.match(pattern, i)
            if m and "x" in m.group(1).lower():
                raise ValueError
        elif c == "{" and _SPACED_QUANTIFIER.match(pattern, i):
            raise ValueError
        out.append(c)
        i += 1
    if in_class:
        raise ValueError
    return "".join(out)


def _class_weight(items: Any) -> int:
    """Weight of ONE position matched by a ``[...]`` class (ASCII-only positive classes are cheap)."""
    weight = WEIGHT_LITERAL
    negated = False
    for op, av in items:
        if op == _re_parser.NEGATE:
            negated = True
        elif op == _re_parser.CATEGORY:
            return WEIGHT_UNICODE
        elif op == _re_parser.LITERAL:
            if av > 127:
                weight = WEIGHT_WIDE
        elif op == _re_parser.RANGE:
            if av[1] > 127:
                weight = WEIGHT_WIDE
        else:
            weight = WEIGHT_WIDE
    return WEIGHT_WIDE if negated else weight


def _node_cost(nodes: Any) -> int:
    """Expanded size of a parse tree: repeats multiply their body (``{n}`` -> n copies, ``{n,}`` -> n copies and
    a loop, ``*``/``+``/``?`` -> one copy). Raises ValueError on a counted bound above ``MAX_REGEX_REPEAT``."""
    total = 0
    for op, av in nodes:
        if op in _REPEAT_OPS:
            lo, hi, body = av
            if hi == _UNBOUNDED:
                if lo > MAX_REGEX_REPEAT:
                    raise ValueError
                copies = max(lo, 1)
            else:
                if hi > MAX_REGEX_REPEAT:
                    raise ValueError
                copies = max(hi, 1)
            total += copies * max(_node_cost(body), 1)
        elif op == _re_parser.IN:
            total += _class_weight(av)
        elif op in (_re_parser.ANY, _re_parser.NOT_LITERAL):
            total += WEIGHT_WIDE
        elif op == _re_parser.CATEGORY:
            total += WEIGHT_UNICODE
        elif op == _re_parser.SUBPATTERN:
            total += _node_cost(av[-1])
        elif op == _re_parser.BRANCH:
            total += sum(_node_cost(branch) for branch in av[1])
        elif op in (_re_parser.ASSERT, _re_parser.ASSERT_NOT):
            total += _node_cost(av[1])
        elif op == getattr(_re_parser, "ATOMIC_GROUP", object()):
            total += _node_cost(av)
        elif op == _re_parser.GROUPREF_EXISTS:
            total += sum(_node_cost(x) for x in av[1:] if x is not None)
        else:
            total += WEIGHT_LITERAL
    return total


def _regex_cost(pattern: str) -> int:
    """Static cost of a regex, computed BEFORE the engine builds it; parse only, nothing is ever matched.

    Raises ValueError if the pattern is longer than ``MAX_REGEX_LENGTH``, uses a construct read differently by
    the two engines, has a counted bound above ``MAX_REGEX_REPEAT``, or costs more than ``PATTERN_COST_CAP``.
    Any parser failure (including recursion limits) is a rejection.
    """
    if len(pattern) > MAX_REGEX_LENGTH:
        raise ValueError
    try:
        cost = _node_cost(_re_parser.parse(_normalize_regex(pattern)))
    except ValueError:
        raise
    except Exception:  # noqa: BLE001 - re.error, RecursionError, OverflowError, ...
        raise ValueError from None
    if cost > PATTERN_COST_CAP:
        raise ValueError
    return cost


def _check_regex_static(pattern: str) -> int:
    """Validate a regex statically and return its cost (see ``_regex_cost``)."""
    return _regex_cost(pattern)


def _build_constraint(engine: _Engine, rule: Any) -> Any:
    """Build the Tenuo constraint for one validated rule model. Raises ValueError(<fixed reason>)."""
    rtype = rule.type
    if rtype == "any":
        return engine.Wildcard()
    if rtype == "exact":
        _check_ints([rule.value], "invalid value", "")
        return engine.Exact(rule.value)
    if rtype in ("one_of", "not_one_of"):
        values = list(rule.values)
        _check_ints(values, "invalid value", "")
        has_bool = any(isinstance(v, bool) for v in values)
        has_number = any(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values)
        if has_bool and has_number:
            raise ValueError("mixed boolean and number values")
        return (engine.OneOf if rtype == "one_of" else engine.NotOneOf)(values)
    if rtype == "pattern":
        return engine.Pattern(rule.pattern)
    if rtype == "regex":
        _check_regex_static(rule.pattern)
        return engine.Regex(rule.pattern)
    if rtype == "range":
        _check_ints([rule.min, rule.max], "invalid range", "")
        kwargs = {k: v for k, v in (("min", rule.min), ("max", rule.max)) if v is not None}
        return engine.Range(**kwargs)
    if rtype == "subpath":
        return engine.Subpath(_normalize_subpath(rule.root))
    if rtype == "url_safe":
        return engine.UrlSafe(allow_domains=[_normalize_domain(d) for d in rule.allow_domains])
    if rtype == "url_pattern":
        return engine.UrlPattern(rule.pattern)
    if rtype == "cidr":
        return engine.Cidr(str(ipaddress.ip_network(rule.cidr, strict=True)))
    if rtype == "shlex":
        if not all(_SHLEX_COMMAND.fullmatch(c) for c in rule.allow):
            raise ValueError
        return engine.Shlex(allow=list(rule.allow))
    raise ValueError  # unreachable: the schema discriminates on ``type``


_FIXED_REASONS = {
    "exact": "invalid value", "one_of": "invalid value", "not_one_of": "invalid value",
    "pattern": "invalid glob pattern", "regex": "invalid regular expression", "range": "invalid range",
    "subpath": "invalid path", "url_safe": "invalid domain list", "url_pattern": "invalid URL pattern",
    "cidr": "invalid CIDR", "shlex": "invalid command list",
}
_KNOWN_FIXED = frozenset({"invalid value", "invalid range", "mixed boolean and number values"})


def _compile_rule(engine: _Engine, path: str, rule: Any) -> Any:
    try:
        return _build_constraint(engine, rule)
    except ToolPolicyConfigError as exc:
        raise ToolPolicyConfigError(path, exc.reason) from None
    except ValueError as exc:
        # Only our own fixed texts may pass through; anything else (Tenuo / stdlib wording) is replaced.
        text = str(exc) if str(exc) in _KNOWN_FIXED else _FIXED_REASONS.get(rule.type, "invalid value")
        raise ToolPolicyConfigError(path, text) from None
    except Exception:  # noqa: BLE001 - engine constructor errors, OverflowError, ...
        raise ToolPolicyConfigError(path, _FIXED_REASONS.get(rule.type, "invalid value")) from None


# ==================== compilation (+ cache) ====================

def _precheck_regex_costs(cfg: "ToolAuthorizationConfig") -> int:
    """Static pass over every regex rule BEFORE the engine builds anything; returns the policy's total cost."""
    total = 0
    for tool, tool_rule in cfg.tools.items():
        for arg, arg_rule in tool_rule.args.items():
            if arg_rule.type == "regex":
                try:
                    total += _regex_cost(arg_rule.pattern)
                except ValueError:
                    raise ToolPolicyConfigError(f"tools.{tool}.args.{arg}", _FIXED_REASONS["regex"]) from None
                if total > POLICY_COST_CAP:
                    raise ToolPolicyConfigError("tools", "too many pattern rules")
    return total


def _compile(cfg: "ToolAuthorizationConfig") -> CompiledPolicy:
    engine = _tenuo()
    pattern_cost = _precheck_regex_costs(cfg)
    rules: dict[str, CompiledRule] = {}
    server_allowed: set[str] = set()
    pattern_count = 0
    value_count = 0
    for tool, tool_rule in cfg.tools.items():
        if tool.lower().startswith(SERVER_TOOL_PREFIX):
            if SERVER_TOOL_KEY_PATTERN.fullmatch(tool):
                server_allowed.add(tool)
            continue
        constraints: dict[str, Any] = {}
        for arg, arg_rule in tool_rule.args.items():
            constraints[arg] = _compile_rule(engine, f"tools.{tool}.args.{arg}", arg_rule)
            if arg_rule.type in ("regex", "pattern", "url_pattern"):
                pattern_count += 1
            for attr in ("values", "allow", "allow_domains"):
                items = getattr(arg_rule, attr, None)
                if isinstance(items, list):
                    value_count += len(items)
        rules[tool] = CompiledRule(
            constraints=MappingProxyType(constraints),
            ruled_args=frozenset(constraints),
            required_args=frozenset(a for a, r in tool_rule.args.items() if r.type != "any"),
            allow_unknown_args=tool_rule.allow_unknown_args,
        )
    return CompiledPolicy(
        mode=cfg.mode, default=cfg.default, rules=MappingProxyType(rules), server_allowed=frozenset(server_allowed),
        pattern_count=pattern_count, pattern_cost=pattern_cost, value_count=value_count,
    )


# Module-level containers: every one must be listed in the allowlist of
# tests/integration/tool_authorization/test_isolation.py (no per-turn / per-agent state may live here).
_POLICY_CACHE_MAX = 128
_policy_cache: "OrderedDict[str, CompiledPolicy]" = OrderedDict()
_policy_cache_weight = 0
_policy_cache_lock = threading.Lock()


def _content_key(cfg: "ToolAuthorizationConfig") -> str:
    canonical = json.dumps(cfg.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _weight(policy: CompiledPolicy) -> int:
    return 1 + policy.pattern_cost + policy.value_count // VALUES_PER_WEIGHT


def _cache_put(key: str, compiled: CompiledPolicy) -> None:
    """Insert under the cache lock; evict least-recently-used entries over the count or weight budget."""
    global _policy_cache_weight
    old = _policy_cache.pop(key, None)
    if old is not None:
        _policy_cache_weight -= _weight(old)
    _policy_cache[key] = compiled
    _policy_cache_weight += _weight(compiled)
    while len(_policy_cache) > 1 and (
            len(_policy_cache) > _POLICY_CACHE_MAX or _policy_cache_weight > POLICY_CACHE_WEIGHT_BUDGET):
        _, evicted = _policy_cache.popitem(last=False)
        _policy_cache_weight -= _weight(evicted)


def compile_policy(cfg: "ToolAuthorizationConfig") -> CompiledPolicy:
    """Compile a validated config into Tenuo constraints (cached by content, bounded LRU, thread-safe).

    Raises ``ToolPolicyConfigError`` (path + fixed reason) for a semantically invalid rule and
    ``ToolPolicyError(engine_unavailable)`` if the engine cannot be loaded.
    """
    key = _content_key(cfg)
    with _policy_cache_lock:
        cached = _policy_cache.get(key)
        if cached is not None:
            _policy_cache.move_to_end(key)
            return cached
    compiled = _compile(cfg)  # outside the lock: compilation can take a while and is idempotent
    with _policy_cache_lock:
        _cache_put(key, compiled)
    return compiled


def reset_for_tests() -> None:
    """Forget the cached engine, issuer key, once-only log flags and compiled policies (tests only)."""
    global _engine, _import_failure_logged, _engine_retry_at, _issuer_key
    global _unsafe_logged, _mint_unsafe_logged, _policy_cache_weight
    with _engine_lock:
        _engine = None
        _import_failure_logged = False
        _engine_retry_at = 0.0
        _unsafe_logged = False
        _mint_unsafe_logged = False
    with _issuer_lock:
        _issuer_key = None
    with _policy_cache_lock:
        _policy_cache.clear()
        _policy_cache_weight = 0


# ==================== issuer + warrant ====================

_issuer_key: Any = None
_issuer_lock = threading.Lock()


def _issuer() -> Any:
    """Per-process ephemeral issuer key, generated on first use (never read from env, never persisted)."""
    global _issuer_key
    key = _issuer_key
    if key is not None:
        return key
    engine = _tenuo()
    with _issuer_lock:
        if _issuer_key is None:
            _issuer_key = engine.SigningKey.generate()
        return _issuer_key


@dataclass(frozen=True)
class TurnWarrant:
    """Per-turn authority for one agent build.

    ``bound`` is a Tenuo ``BoundWarrant``: it can be neither pickled nor deep-copied, so a ``TurnWarrant`` must
    only live in the middleware instance (closure / attribute) and must NEVER be stored in LangGraph state, the
    checkpointer or the database. ``bound`` is ``None`` when the policy grants no capability at all (every
    evaluation is then ``tool_not_allowed`` without calling the engine).
    """
    bound: Any = None
    issuer_public_key: Any = None
    warrant_id: Optional[str] = None
    mode: str = "observe"
    policy: Optional[CompiledPolicy] = None

    def __repr__(self) -> str:  # never render key material or the warrant
        return f"TurnWarrant(warrant_id={self.warrant_id!r}, mode={self.mode!r})"

    def __reduce__(self):
        raise TypeError("TurnWarrant cannot be serialized or copied")


def _default_ttl_seconds() -> int:
    """Warrant lifetime when the caller gives none.

    Minting happens when the agent is built, before the run timeout starts, and non-interactive channels reuse
    the chain under a second run window (up to 3 resumes), so a single ``AGENT_RUN_TIMEOUT_SECONDS`` would let
    the warrant expire mid-turn. The warrant never leaves the process, so a generous margin costs nothing.
    """
    from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS  # noqa: PLC0415 - heavy module, only needed here

    return 4 * int(AGENT_RUN_TIMEOUT_SECONDS) + 300


def mint_turn_warrant(policy: CompiledPolicy, built_tool_names: Iterable[str],
                      ttl_seconds: Optional[int] = None) -> TurnWarrant:
    """Mint and bind the warrant of one turn (AD-3 / AD-4). Raises ``ToolPolicyError`` (fail-closed).

    ``ttl_seconds`` is clamped to ``[1, MAX_WARRANT_TTL_SECS]``; ``None`` uses ``_default_ttl_seconds()``.
    """
    engine = _tenuo()
    _assert_engine_pristine(engine)
    try:
        # A capability named "*" matches every tool in the engine: such names never get one.
        capabilities: dict[str, Mapping[str, Any]] = {
            name: rule.constraints for name, rule in policy.rules.items() if "*" not in name}
        if policy.default == "allow":
            for name in built_tool_names:
                if isinstance(name, str) and "*" not in name and not name.lower().startswith(SERVER_TOOL_PREFIX):
                    capabilities.setdefault(name, {})
        if not capabilities:
            return TurnWarrant(None, None, None, policy.mode, policy)
        issuer = _issuer()
        holder = engine.SigningKey.generate()
        builder = engine.Warrant.mint_builder()
        for name, constraints in capabilities.items():
            # Dict form: argument names such as "tool"/"self"/"constraints" would collide with the kwargs form.
            builder = builder.capability(name, dict(constraints))
        ttl = _default_ttl_seconds() if ttl_seconds is None else int(ttl_seconds)
        ttl = max(1, min(ttl, MAX_WARRANT_TTL_SECS))
        warrant = builder.holder(holder.public_key).ttl(ttl).mint(issuer)
        return TurnWarrant(
            bound=warrant.bind(holder), issuer_public_key=issuer.public_key, warrant_id=str(warrant.id),
            mode=policy.mode, policy=policy,
        )
    except ToolPolicyError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("tool_policy mint failed (%s)", type(exc).__name__)
        raise ToolPolicyError(reason="mint_failed") from None


# ==================== evaluation ====================

@dataclass(frozen=True)
class Decision:
    allowed: bool
    error_type: Optional[str] = None
    field: Optional[str] = None
    warrant_id: Optional[str] = None
    # True when the engine's global state (observe mode / installed runtime) makes any verdict untrustworthy.
    # The middleware MUST deny the call in BOTH modes (enforce and observe) and never pass it through.
    engine_unsafe: bool = False
    # Exception class name of an unexpected evaluation failure (log only; never a message or argument value).
    exc_class: Optional[str] = None


_MAX_JSON_DEPTH = 32


def _is_json_value(value: Any, depth: int = 0) -> bool:
    """True for plain JSON data (None/bool/int/float/str, lists, str-keyed dicts) of bounded depth.

    Checked before the engine so malformed input never reaches Tenuo (which logs its own error text for it).
    """
    if depth > _MAX_JSON_DEPTH:
        return False
    if value is None or isinstance(value, (bool, str)):
        return True
    if isinstance(value, int):
        return abs(value) <= MAX_SAFE_INT
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, (list, tuple)):
        return all(_is_json_value(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json_value(v, depth + 1) for k, v in value.items())
    return False


def _prepare(tw: TurnWarrant, tool_name: str, args: Mapping[str, Any]) -> tuple[Optional[Decision], dict[str, Any]]:
    """Pre-engine checks (AD-10). Returns (decision to return now | None, arguments for the engine)."""
    if tw.bound is None:
        return Decision(False, "tool_not_allowed", None, tw.warrant_id), {}
    if not isinstance(args, Mapping) or not _is_json_value(dict(args)):
        return Decision(False, "evaluation_error", None, tw.warrant_id), {}
    rule = tw.policy.rules.get(tool_name) if tw.policy is not None else None
    if rule is None:
        if tw.policy is None or tw.policy.default != "allow":
            return Decision(False, "tool_not_allowed", None, tw.warrant_id), {}  # never ask the engine
        # The capability of an unlisted tool under default=allow has no constraints: the arguments are irrelevant
        # to the verdict, so they never reach the engine (no multi-MB payloads through Rust on the event loop).
        return None, {}
    for arg in sorted(rule.required_args):
        if args.get(arg) is None:
            return Decision(False, "missing_argument", arg, tw.warrant_id), {}
    if rule.allow_unknown_args:
        eval_args = {k: args[k] for k in rule.ruled_args if k in args}
    else:
        eval_args = dict(args)
    # An "any" rule admits absence, but Tenuo denies a missing/None value even for Wildcard: feed a neutral
    # constant (never user data) so the rule stays "no restriction".
    for arg in rule.ruled_args - rule.required_args:
        if eval_args.get(arg) is None:
            eval_args[arg] = ""
    return None, eval_args


def _to_decision(tw: TurnWarrant, result: Any, ruled_args: frozenset = frozenset()) -> Decision:
    allowed = getattr(result, "allowed", None) is True
    # Observe mode turns denials into allowed=True/observed=True: that is a denial for us.
    if getattr(result, "observed", False) or not allowed:
        error_type = map_error_type(getattr(result, "error_type", None))
        violated = getattr(result, "constraint_violated", None)
        # Only names defined by the policy: an argument name invented by the model never leaves this module.
        field = violated if isinstance(violated, str) and violated in ruled_args else None
        wid = getattr(result, "warrant_id", None)
        return Decision(False, error_type, field, wid if isinstance(wid, str) else tw.warrant_id)
    return Decision(True, None, None, tw.warrant_id)


def _evaluation_failed(tw: TurnWarrant, exc: Exception) -> Decision:
    logger.debug("tool_policy evaluation failed (%s)", type(exc).__name__)
    return Decision(False, "evaluation_error", None, tw.warrant_id, exc_class=type(exc).__name__)


def _unsafe_decision(tw: TurnWarrant, engine: _Engine) -> Decision:
    _log_engine_unsafe(engine, at_mint=False)
    return Decision(False, "evaluation_error", None, tw.warrant_id, engine_unsafe=True)


def _ruled_args(tw: TurnWarrant, tool_name: str) -> frozenset:
    rule = tw.policy.rules.get(tool_name) if tw.policy is not None else None
    return rule.ruled_args if rule is not None else frozenset()


def evaluate(tw: TurnWarrant, tool_name: str, args: Mapping[str, Any]) -> Decision:
    """Decide one tool call.

    If Tenuo's global state is unsafe (observe mode / installed runtime) the result is
    ``Decision(False, "evaluation_error", engine_unsafe=True)``: the caller MUST deny in BOTH modes (enforce and
    observe) and never pass the call through. Any other failure is ``Decision(False, "evaluation_error")``.
    Raises ``ToolPolicyError(engine_unavailable)`` only if the engine cannot be loaded at all.
    """
    engine = _tenuo()
    if _engine_is_unsafe(engine):
        return _unsafe_decision(tw, engine)
    try:
        early, eval_args = _prepare(tw, tool_name, args)
        if early is not None:
            return early
        result = engine.enforce_tool_call(
            tool_name, eval_args, tw.bound, trusted_roots=[tw.issuer_public_key], schemas=_NO_SCHEMAS)
        return _to_decision(tw, result, _ruled_args(tw, tool_name))
    except Exception as exc:  # noqa: BLE001
        return _evaluation_failed(tw, exc)


async def aevaluate(tw: TurnWarrant, tool_name: str, args: Mapping[str, Any]) -> Decision:
    """Async twin of :func:`evaluate` (same ``engine_unsafe`` contract)."""
    engine = _tenuo()
    if _engine_is_unsafe(engine):
        return _unsafe_decision(tw, engine)
    try:
        early, eval_args = _prepare(tw, tool_name, args)
        if early is not None:
            return early
        result = await engine.enforce_tool_call_async(
            tool_name, eval_args, tw.bound, trusted_roots=[tw.issuer_public_key], schemas=_NO_SCHEMAS)
        return _to_decision(tw, result, _ruled_args(tw, tool_name))
    except Exception as exc:  # noqa: BLE001
        return _evaluation_failed(tw, exc)
