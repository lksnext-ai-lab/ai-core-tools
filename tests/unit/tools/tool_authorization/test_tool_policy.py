"""Unit tests for the policy translator ``tools/middleware/tool_policy.py`` (compile, issue, evaluate).

Relies on the verified Tenuo 0.3.11 behaviour pinned in ``test_tenuo_contract.py``. No DB, no network.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import os
import pickle
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from models.middleware import MiddlewareType
from schemas.middleware_schemas import CreateUpdateMiddlewareSchema, ToolAuthorizationConfig
from tools.middleware import tool_policy as tp
from utils.tool_policy_errors import ToolPolicyConfigError, ToolPolicyError

pytestmark = pytest.mark.unit

BACKEND = str(Path(__file__).resolve().parents[4] / "backend")
LENIENT = os.environ.get("CI_PERF_LENIENT") == "1"
PERF_FACTOR = 10.0 if LENIENT else 3.0


@pytest.fixture(autouse=True)
def _clean_engine_state(tool_policy_reset):
    import tenuo.config

    yield
    tenuo.config.reset_config()


class _Records(logging.Handler):
    """Attached straight to the translator's logger (the app logger does not propagate to caplog)."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def tp_logs():
    handler = _Records()
    tp.logger.addHandler(handler)
    try:
        yield handler.records
    finally:
        tp.logger.removeHandler(handler)


def _cfg(tools=None, default="deny", mode="enforce") -> ToolAuthorizationConfig:
    return ToolAuthorizationConfig.model_validate({"default": default, "mode": mode, "tools": tools or {}})


def _tool(**args):
    return {"args": args}


def _turn(tools, names=(), default="deny", mode="enforce"):
    policy = _cfg(tools, default, mode).compiled
    return tp.mint_turn_warrant(policy, list(names) or list(tools))


def _bad(rule) -> str:
    """Message of the ValueError raised when a single rule on search.k is rejected."""
    with pytest.raises(ValueError) as exc:
        ToolAuthorizationConfig.model_validate({"tools": {"search": _tool(k=rule)}})
    # pydantic's str() also renders (a truncated) input_value; the client-facing message is the error ``msg``.
    return exc.value.errors()[0]["msg"]


# ---------------------------------------------------------------------------
# vocabulary
# ---------------------------------------------------------------------------
def test_map_error_type_closed_vocabulary():
    for known in tp.ERROR_TYPES:
        assert tp.map_error_type(known) == known
    assert tp.map_error_type("tenuo_error") == "evaluation_error"
    assert tp.map_error_type("internal_error") == "evaluation_error"
    for other in ("something_new", "", None, 3):
        assert tp.map_error_type(other) == "policy_denied"


def test_is_offered():
    policy = _cfg({"a": {}}, default="deny").compiled
    assert tp.is_offered(policy, "a") and not tp.is_offered(policy, "b")
    assert tp.is_offered(_cfg({"a": {}}, default="allow").compiled, "b")


# ---------------------------------------------------------------------------
# compilation of each rule type (+ evaluation through the engine)
# ---------------------------------------------------------------------------
ALLOW_DENY = [
    ({"type": "any"}, "whatever", None),
    ({"type": "exact", "value": "x"}, "x", "y"),
    ({"type": "exact", "value": 5}, 5, 6),
    ({"type": "one_of", "values": ["a", "b"]}, "b", "c"),
    ({"type": "not_one_of", "values": ["rm"]}, "ls", "rm"),
    ({"type": "pattern", "pattern": "docs/*"}, "docs/a.md", "src/a.md"),
    ({"type": "regex", "pattern": "^[a-z]+$"}, "abc", "ABC1"),
    ({"type": "range", "min": 1, "max": 10}, 5, 11),
    ({"type": "range", "min": 1}, 99, 0),
    ({"type": "range", "max": 2.5}, 2, 3),
    ({"type": "subpath", "root": "/workspace"}, "/workspace/a", "/etc/passwd"),
    ({"type": "url_safe", "allow_domains": ["example.com", "*.docs.org"]}, "https://example.com/x", "https://evil.test/"),
    ({"type": "url_pattern", "pattern": "https://example.com/*"}, "https://example.com/a", "https://other.com/a"),
    ({"type": "cidr", "cidr": "10.0.0.0/8"}, "10.1.2.3", "192.168.0.1"),
    ({"type": "shlex", "allow": ["ls", "cat"]}, "ls -la", "rm -rf /"),
]


@pytest.mark.parametrize("rule,good,bad", ALLOW_DENY, ids=[r["type"] + str(i) for i, (r, _, _) in enumerate(ALLOW_DENY)])
def test_each_rule_type_compiles_and_enforces(rule, good, bad):
    tw = _turn({"search": _tool(k=rule)})
    assert tp.evaluate(tw, "search", {"k": good}).allowed is True
    if bad is not None:
        d = tp.evaluate(tw, "search", {"k": bad})
        assert d.allowed is False
        assert d.error_type == "constraint_violation"
        assert d.field == "k"
        assert d.warrant_id == tw.warrant_id


def test_compiled_structure():
    compiled = _cfg({
        "search": {"args": {"q": {"type": "any"}, "n": {"type": "range", "max": 3}}, "allow_unknown_args": True},
        "server:web_search": {},
    }).compiled
    rule = compiled.rules["search"]
    assert rule.ruled_args == frozenset({"q", "n"})
    assert rule.required_args == frozenset({"n"})  # "any" admits absence
    assert rule.allow_unknown_args is True
    assert set(rule.constraints) == {"q", "n"}
    assert compiled.server_allowed == frozenset({"server:web_search"})
    assert "server:web_search" not in compiled.rules
    with pytest.raises(dataclasses.FrozenInstanceError):
        compiled.mode = "enforce"
    with pytest.raises(TypeError):
        compiled.rules["x"] = None


# ---------------------------------------------------------------------------
# semantic validation (compile time, fixed reasons)
# ---------------------------------------------------------------------------
def test_invalid_regex_reports_path_without_engine_details():
    msg = _bad({"type": "regex", "pattern": "("})
    assert "tools.search.args.k: invalid regular expression" in msg
    assert "InvalidPattern" not in msg and "tenuo" not in msg.lower()


def test_invalid_cidr_reports_path():
    msg = _bad({"type": "cidr", "cidr": "10.0.0.0/99"})
    assert "tools.search.args.k: invalid CIDR" in msg
    assert "ValidationError" not in msg


@pytest.mark.parametrize("cidr", ["10.0.0.1/8", "not-a-cidr", "10.0.0.0/33", "300.0.0.0/8", "::g/64"])
def test_cidr_must_be_strict_network(cidr):
    assert "invalid CIDR" in _bad({"type": "cidr", "cidr": cidr})


def test_cidr_valid_ipv6_and_ipv4():
    for c in ("10.0.0.0/8", "192.168.1.0/24", "fd00::/8", "2001:db8::/32"):
        _cfg({"t": _tool(k={"type": "cidr", "cidr": c})})


@pytest.mark.parametrize("root", [
    "relative/dir", "./x", "/a/../b", "/a/./b", "/a//b", "/a/b/", "/a\x00b", "/..", "C:\\x",
])
def test_subpath_root_must_be_absolute_normalized(root):
    assert "invalid path" in _bad({"type": "subpath", "root": root})


def test_subpath_valid():
    _cfg({"t": _tool(k={"type": "subpath", "root": "/workspace/data"})})
    _cfg({"t": _tool(k={"type": "subpath", "root": "/"})})


@pytest.mark.parametrize("domain", [
    "*", "com", "*.com", "https://example.com", "example.com/path", "example.com:8080", "a*b.example.com",
    "*.*.example.com", "ex ample.com", "example..com", ".example.com", "example.com.", "-bad.example.com",
    "127.0.0.1", "10.0.0.0.1", "foo.123", "exa_mple.com", "*.",
])
def test_url_safe_domains_rejected(domain):
    assert "invalid domain list" in _bad({"type": "url_safe", "allow_domains": [domain]})


def test_url_safe_domains_accepted_and_idna_normalized():
    compiled = _cfg({"t": _tool(k={"type": "url_safe",
                                   "allow_domains": ["Example.COM", "*.docs.example.org", "bücher.de"]})}).compiled
    assert compiled.rules["t"].constraints["k"] is not None
    tw = _turn({"t": _tool(k={"type": "url_safe", "allow_domains": ["bücher.de"]})})
    assert tp.evaluate(tw, "t", {"k": "https://xn--bcher-kva.de/x"}).allowed is True


@pytest.mark.parametrize("cmd", [
    "ls -la", "cat file", "ls;rm", "ls|cat", "a&b", "$(id)", "`id`", "a>b", "a<b", "a b", "a\tb", "a\nb",
    "a*", "a?", "'a'", '"a"', "a\\b", "a(b)", "{a}", "a!b", "a#b", "~a", "a=b",
])
def test_shlex_allow_rejects_whitespace_and_metacharacters(cmd):
    assert "invalid command list" in _bad({"type": "shlex", "allow": [cmd]})


def test_shlex_allow_plain_commands_ok():
    _cfg({"t": _tool(k={"type": "shlex", "allow": ["ls", "git", "python3.11", "/usr/bin/cat", "docker-compose"]})})


def test_one_of_rejects_bool_int_mixing():
    for rtype in ("one_of", "not_one_of"):
        assert "mixed boolean and number values" in _bad({"type": rtype, "values": [True, 1]})
        assert "mixed boolean and number values" in _bad({"type": rtype, "values": [1.5, False, "x"]})
        _cfg({"t": _tool(k={"type": rtype, "values": [True, False, "x"]})})
        _cfg({"t": _tool(k={"type": rtype, "values": [1, 2.5, "x"]})})


@pytest.mark.parametrize("rule", [
    {"type": "exact", "value": 2**53 + 1},
    {"type": "exact", "value": -(2**53) - 1},
    {"type": "one_of", "values": [1, 2**60]},
    {"type": "not_one_of", "values": [10**100]},
    {"type": "range", "min": 0, "max": 2**80},
    {"type": "range", "min": -(10**400)},
])
def test_huge_ints_are_invalid_config_not_overflow(rule):
    msg = _bad(rule)
    assert "tools.search.args.k: invalid" in msg
    assert "Overflow" not in msg


def test_ints_at_the_safe_limit_are_accepted():
    _cfg({"t": _tool(k={"type": "range", "min": -(2**53), "max": 2**53}, e={"type": "exact", "value": 2**53})})


def test_pathological_regex_is_bounded_in_time():
    start = time.perf_counter()
    for pattern in ("(a{100}){100}{100}", "(a+)+$", "(a|aa)+$", "(.*)*x", "((a*)*)*b"):
        try:
            ToolAuthorizationConfig.model_validate({"tools": {"t": _tool(k={"type": "regex", "pattern": pattern})}})
        except ValueError as exc:
            assert "invalid regular expression" in str(exc)
    assert time.perf_counter() - start < 2.0


def test_pathological_regex_evaluation_is_linear():
    tw = _turn({"t": _tool(k={"type": "regex", "pattern": "^(a+)+$"})})
    start = time.perf_counter()
    d = tp.evaluate(tw, "t", {"k": "a" * 5000 + "!"})
    assert time.perf_counter() - start < 2.0
    assert d.allowed is False


@pytest.mark.parametrize("rule", [
    {"type": "pattern", "pattern": "["},
    {"type": "url_pattern", "pattern": "not a url"},
])
def test_invalid_glob_and_url_pattern(rule):
    assert "tools.search.args.k: invalid" in _bad(rule)


def test_python_re_is_never_used_against_arguments():
    import ast

    tree = ast.parse(Path(tp.__file__).read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "fnmatch" not in imported and "glob" not in imported
    # `re` is only used by the two fixed syntax checks (host label, shell command), never on policy patterns
    uses = [n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "re"]
    assert set(uses) == {"compile"}  # only fixed syntax checks, never a policy pattern


def test_unknown_rule_type_message_is_fixed():
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(
            name="p", middleware_type="tool_authorization",
            config={"tools": {"t": {"args": {"k": {"type": "LEAKED"}}}}})
    msg = exc.value.errors()[0]["msg"]
    assert "unknown rule type" in msg
    assert "LEAKED" not in msg


def test_semantic_error_through_create_schema_has_path():
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(
            name="p", middleware_type="tool_authorization",
            config={"tools": {"http_get": _tool(url={"type": "regex", "pattern": "("})}})
    assert "(tools.http_get.args.url): invalid regular expression" in exc.value.errors()[0]["msg"]
    assert "Value error" not in str(exc.value).split("Value error, ", 1)[1]


def test_limits_still_enforced_with_compile_hook():
    with pytest.raises(ValueError, match="too large"):
        ToolAuthorizationConfig.model_validate({"tools": {
            f"t{i}": _tool(a={"type": "exact", "value": "x" * 1000}) for i in range(300)}})
    many = {f"t{i}": _tool(**{f"a{j}": {"type": "any"} for j in range(10)}) for i in range(201)}
    with pytest.raises(ValueError, match="too many argument rules"):
        ToolAuthorizationConfig.model_validate({"tools": many})
    values = {f"t{i}": _tool(a={"type": "one_of", "values": list(range(200))}) for i in range(51)}
    with pytest.raises(ValueError, match="too many one_of/not_one_of values"):
        ToolAuthorizationConfig.model_validate({"tools": values})


def test_a_policy_at_the_rule_limit_compiles():
    tools = {f"t{i}": _tool(**{f"a{j}": {"type": "exact", "value": j} for j in range(10)}) for i in range(200)}
    start = time.perf_counter()
    cfg = ToolAuthorizationConfig.model_validate({"tools": tools})
    assert len(cfg.compiled.rules) == 200
    assert time.perf_counter() - start < 5.0


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------
def test_compiled_policy_is_cached_by_content():
    raw = {"tools": {"t": _tool(k={"type": "regex", "pattern": "^a$"})}}
    first = ToolAuthorizationConfig.model_validate(raw).compiled
    second = ToolAuthorizationConfig.model_validate(dict(raw)).compiled
    assert first is second
    other = ToolAuthorizationConfig.model_validate(
        {"tools": {"t": _tool(k={"type": "regex", "pattern": "^b$"})}}).compiled
    assert other is not first


def test_cache_is_bounded_lru(monkeypatch):
    monkeypatch.setattr(tp, "_POLICY_CACHE_MAX", 3)
    for i in range(6):
        _cfg({f"t{i}": {}})
    assert len(tp._policy_cache) == 3
    assert all(len(k) == 64 for k in tp._policy_cache)  # sha256 content keys, never an App/middleware id


def test_cache_is_thread_safe():
    errors = []

    def work(i):
        try:
            for j in range(30):
                _cfg({f"t{(i + j) % 10}": _tool(k={"type": "exact", "value": j % 3})})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


# ---------------------------------------------------------------------------
# evaluation semantics
# ---------------------------------------------------------------------------
def test_default_allow_unlisted_tool_any_args_and_listed_restricted():  # AC-6
    tools = {"restricted": _tool(n={"type": "range", "max": 5})}
    tw = _turn(tools, names=["restricted", "free_tool"], default="allow")
    assert tp.evaluate(tw, "free_tool", {"anything": [1, {"x": 2}], "n": 99}).allowed is True
    assert tp.evaluate(tw, "restricted", {"n": 3}).allowed is True
    assert tp.evaluate(tw, "restricted", {"n": 9}).error_type == "constraint_violation"
    # a tool that was not built this turn has no capability
    assert tp.evaluate(tw, "ghost", {}).error_type == "tool_not_allowed"


def test_default_deny_unlisted_tool_not_allowed():
    tw = _turn({"a": {}}, names=["a", "b"])
    assert tp.evaluate(tw, "a", {"x": 1}).allowed is True
    d = tp.evaluate(tw, "b", {})
    assert (d.allowed, d.error_type, d.field) == (False, "tool_not_allowed", None)


def test_unknown_args_with_and_without_allow_unknown_args():  # AC-7
    strict = _turn({"t": _tool(n={"type": "range", "max": 5})})
    d = tp.evaluate(strict, "t", {"n": 1, "extra": "x"})
    # "extra" was invented by the model: it is never echoed (only policy-defined names are)
    assert (d.allowed, d.error_type, d.field) == (False, "constraint_violation", None)
    lenient = _turn({"t": {"args": {"n": {"type": "range", "max": 5}}, "allow_unknown_args": True}})
    assert tp.evaluate(lenient, "t", {"n": 1, "extra": "x"}).allowed is True
    assert tp.evaluate(lenient, "t", {"n": 9, "extra": "x"}).field == "n"


def test_field_is_only_an_evaluated_argument_name():
    tw = _turn({"t": _tool(n={"type": "range", "max": 5})})
    d = tp.evaluate(tw, "t", {"n": 9})
    assert d.field == "n"
    result = SimpleNamespace(allowed=False, observed=False, error_type="constraint_violation",
                             constraint_violated="not-an-arg", warrant_id="w1")
    assert tp._to_decision(tw, result, frozenset({"n"})).field is None


def test_invented_argument_name_with_newline_never_becomes_the_field():
    tw = _turn({"t": _tool(n={"type": "range", "max": 5})})
    d = tp.evaluate(tw, "t", {"n": 1, "bad\nname\x1b[31m": "x"})
    assert (d.allowed, d.error_type, d.field) == (False, "constraint_violation", None)
    assert asyncio.run(tp.aevaluate(tw, "t", {"n": 1, "bad\nname": "x"})).field is None


def test_missing_argument_is_enforced_by_us_before_the_engine(monkeypatch):
    tw = _turn({"t": _tool(n={"type": "range", "max": 5}, z={"type": "exact", "value": "x"})})
    monkeypatch.setattr(tp, "_engine", dataclasses.replace(
        tp._tenuo(), enforce_tool_call=lambda *a, **k: pytest.fail("the engine must not be called"),
        enforce_tool_call_async=lambda *a, **k: pytest.fail("the engine must not be called")))
    d = tp.evaluate(tw, "t", {"z": "x"})
    assert (d.allowed, d.error_type, d.field) == (False, "missing_argument", "n")
    assert tp.evaluate(tw, "t", {"n": None, "z": "x"}).error_type == "missing_argument"
    assert asyncio.run(tp.aevaluate(tw, "t", {"z": "x"})).field == "n"


def test_any_rule_admits_absence_and_none():
    tw = _turn({"t": _tool(q={"type": "any"}, n={"type": "range", "max": 5})})
    assert tp.evaluate(tw, "t", {"n": 1}).allowed is True
    assert tp.evaluate(tw, "t", {"n": 1, "q": None}).allowed is True
    assert tp.evaluate(tw, "t", {"n": 1, "q": "x"}).allowed is True


def test_bound_none_when_no_capabilities():
    tw = _turn({}, names=["a"], default="deny", mode="observe")
    assert tw.bound is None and tw.warrant_id is None
    d = tp.evaluate(tw, "a", {})
    assert (d.allowed, d.error_type) == (False, "tool_not_allowed")
    only_server = _turn({"server:web_search": {}}, names=["server:web_search"])
    assert only_server.bound is None


def test_server_tools_never_receive_capabilities():
    tw = _turn({"a": {}, "server:web_search": {}}, names=["a", "server:web_search", "SERVER:Other"], default="allow")
    assert tp.evaluate(tw, "server:web_search", {}).error_type == "tool_not_allowed"
    assert tp.evaluate(tw, "SERVER:Other", {}).error_type == "tool_not_allowed"


def test_non_json_args_become_evaluation_error_without_leaking():
    tw = _turn({"t": {}})
    d = tp.evaluate(tw, "t", {"k": {1, 2}})
    assert (d.allowed, d.error_type) == (False, "evaluation_error")
    for bad in (2**53 + 1, -(2**63) - 1, 2**70, float("nan"), float("inf"), {"a": [2**64]}):
        d = tp.evaluate(tw, "t", {"k": bad})
        assert (d.allowed, d.error_type) == (False, "evaluation_error"), bad


def test_async_and_sync_agree():
    tw = _turn({"t": _tool(n={"type": "range", "max": 5})})
    for args in ({"n": 1}, {"n": 9}, {}, {"n": 1, "x": 2}):
        assert asyncio.run(tp.aevaluate(tw, "t", args)) == tp.evaluate(tw, "t", args)


def test_engine_exception_maps_to_evaluation_error(monkeypatch):
    tw = _turn({"t": {}})
    engine = tp._tenuo()

    def boom(*a, **k):
        raise RuntimeError("SENTINEL-leak")

    monkeypatch.setattr(tp, "_engine", dataclasses.replace(engine, enforce_tool_call=boom))
    d = tp.evaluate(tw, "t", {"a": 1})
    assert (d.allowed, d.error_type) == (False, "evaluation_error")
    assert "SENTINEL" not in repr(d)


# ---------------------------------------------------------------------------
# observe-mode fail-open protections
# ---------------------------------------------------------------------------
def test_observed_result_is_a_deny():
    tw = _turn({"t": _tool(n={"type": "range", "max": 5})})
    flipped = SimpleNamespace(allowed=True, observed=True, error_type="constraint_violation",
                              constraint_violated="n", warrant_id="w9", arguments={"n": 99}, denial_reason="x")
    d = tp._to_decision(tw, flipped, frozenset({"n"}))
    assert (d.allowed, d.error_type, d.field, d.warrant_id) == (False, "constraint_violation", "n", "w9")
    assert tp._to_decision(tw, SimpleNamespace(allowed=None, observed=False)).allowed is False
    assert tp._to_decision(tw, SimpleNamespace(allowed=True, observed=False, warrant_id="w")).allowed is True


def test_observe_mode_globally_configured_denies_calls_and_refuses_mint(tp_logs):
    import tenuo.config

    tw = _turn({"t": _tool(n={"type": "range", "max": 5})})
    policy = tw.policy
    tenuo.config.configure(trusted_roots=[tw.issuer_public_key], mode="observe")
    for call in (lambda: tp.evaluate(tw, "t", {"n": 99}), lambda: asyncio.run(tp.aevaluate(tw, "t", {"n": 1}))):
        d = call()
        # a call that WOULD be allowed is denied too: no verdict is trustworthy
        assert (d.allowed, d.error_type, d.engine_unsafe) == (False, "evaluation_error", True)
        assert d.warrant_id == tw.warrant_id
    with pytest.raises(ToolPolicyError) as exc:
        tp.mint_turn_warrant(policy, ["t"])
    assert exc.value.reason == "engine_unavailable"
    with pytest.raises(ToolPolicyError):
        tp.mint_turn_warrant(policy, ["t"])
    ours = tp_logs
    errors = [r for r in ours if r.levelno == logging.ERROR]
    warns = [r for r in ours if r.levelno == logging.WARNING and "mint refused" in r.getMessage()]
    assert len(errors) == 1 and len(warns) == 1  # once per process each
    assert "mode_enforce=False" in errors[0].getMessage() and "runtime_installed=False" in errors[0].getMessage()
    tenuo.config.reset_config()
    assert tp.evaluate(tw, "t", {"n": 99}).engine_unsafe is False


def test_installed_runtime_is_unsafe(monkeypatch):
    tw = _turn({"t": {}})
    monkeypatch.setattr(tp, "_engine", dataclasses.replace(tp._tenuo(), get_runtime=lambda: object()))
    d = tp.evaluate(tw, "t", {})
    assert (d.allowed, d.engine_unsafe) == (False, True)
    with pytest.raises(ToolPolicyError) as exc:
        tp.mint_turn_warrant(tw.policy, ["t"])
    assert exc.value.reason == "engine_unavailable"


def test_trusted_roots_is_always_explicit(monkeypatch):
    tw = _turn({"t": {}})
    seen = {}
    real = tp._tenuo()

    def spy(name, args, bound, **kwargs):
        seen.update(kwargs)
        return real.enforce_tool_call(name, args, bound, **kwargs)

    monkeypatch.setattr(tp, "_engine", dataclasses.replace(real, enforce_tool_call=spy))
    tp.evaluate(tw, "t", {})
    assert seen["trusted_roots"] == [tw.issuer_public_key]
    assert seen["schemas"] is tp._NO_SCHEMAS


# ---------------------------------------------------------------------------
# warrant / issuer
# ---------------------------------------------------------------------------
def test_turn_warrant_cannot_be_serialized_or_copied():
    tw = _turn({"t": {}})
    for fn in (pickle.dumps, copy.deepcopy, copy.copy):
        with pytest.raises(TypeError):
            fn(tw)
    assert "key" not in repr(tw).lower() and tw.warrant_id in repr(tw)


def test_default_ttl_has_margin_over_the_run_timeout(monkeypatch):
    import tools.stream_guard as sg

    monkeypatch.setattr(sg, "AGENT_RUN_TIMEOUT_SECONDS", 600)
    secs = _turn({"t": {}}).bound.ttl_remaining.total_seconds()
    assert 4 * 600 + 300 - 5 <= secs <= 4 * 600 + 300
    monkeypatch.setattr(sg, "AGENT_RUN_TIMEOUT_SECONDS", 10**9)
    assert _turn({"t": {}}).bound is not None  # clamped to the protocol maximum instead of InvalidTtl


def test_explicit_ttl_is_clamped():
    policy = _cfg({"t": {}}).compiled
    assert tp.mint_turn_warrant(policy, ["t"], ttl_seconds=30).bound.ttl_remaining.total_seconds() <= 30
    assert tp.mint_turn_warrant(policy, ["t"], ttl_seconds=0).bound is not None  # raised to 1 s
    big = tp.mint_turn_warrant(policy, ["t"], ttl_seconds=10**12)
    assert big.bound.ttl_remaining.total_seconds() <= tp.MAX_WARRANT_TTL_SECS


def test_mint_failure_is_fail_closed(monkeypatch):
    policy = _cfg({"t": {}}).compiled
    engine = tp._tenuo()

    class Boom:
        @staticmethod
        def mint_builder():
            raise RuntimeError("SENTINEL")

    monkeypatch.setattr(tp, "_engine", dataclasses.replace(engine, Warrant=Boom))
    with pytest.raises(ToolPolicyError) as exc:
        tp.mint_turn_warrant(policy, ["t"])
    assert exc.value.reason == "mint_failed"
    assert "SENTINEL" not in str(exc.value)


def test_parallel_turns_share_nothing_and_module_has_no_per_app_state():  # AC-23
    async def go():
        async def one(i):
            tw = _turn({f"tool_{i}": _tool(n={"type": "range", "max": i + 1})})
            return tw, await tp.aevaluate(tw, f"tool_{i}", {"n": 1})

        return await asyncio.gather(*(one(i) for i in range(6)))

    results = asyncio.run(go())
    warrants = [tw for tw, _ in results]
    assert all(d.allowed for _, d in results)
    assert len({tw.warrant_id for tw in warrants}) == 6
    assert len({id(tw.bound) for tw in warrants}) == 6
    # tool_0's warrant does not grant tool_1
    assert tp.evaluate(warrants[0], "tool_1", {"n": 1}).error_type == "tool_not_allowed"
    # no module-level container other than the content-keyed policy cache holds anything
    for name, value in vars(tp).items():
        if isinstance(value, (dict, list, set)) and not name.startswith("__"):
            assert value in ({}, [], set()) or name in {"_FIXED_REASONS", "_policy_cache"}, name
    assert all(len(k) == 64 for k in tp._policy_cache)


def test_issuer_is_per_process_and_registry_untouched():
    import tenuo

    reg = tenuo.KeyRegistry.get_instance()
    before = set(reg.list_keys())
    a = tp._issuer()
    assert tp._issuer() is a
    _turn({"t": {}})
    assert set(reg.list_keys()) == before


# ---------------------------------------------------------------------------
# engine availability / environment
# ---------------------------------------------------------------------------
def test_engine_unavailable_when_tenuo_cannot_be_imported(monkeypatch, tp_logs):
    monkeypatch.setitem(sys.modules, "tenuo", None)
    tp.reset_for_tests()
    with pytest.raises(ToolPolicyError) as exc:
        _cfg({"t": {}})
    assert exc.value.reason == "engine_unavailable"
    with pytest.raises(ToolPolicyError):
        _cfg({"t2": {}})
    warnings = [r for r in tp_logs if "engine unavailable" in r.getMessage()]
    assert len(warnings) == 1  # logged once, class name only
    assert "Error" in warnings[0].getMessage() and "tenuo" not in warnings[0].getMessage().replace("tool_policy", "")


def test_tenuo_import_scrubs_env_and_never_connects(tmp_path):
    code = textwrap.dedent(f"""
        import logging, os, sys
        sys.path.insert(0, {BACKEND!r})
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(name)s|%(message)s")
        for name in ("TENUO_CONNECT_TOKEN", "TENUO_CONTROL_PLANE_URL", "TENUO_API_KEY", "TENUO_AUTHORIZER_NAME",
                     "TENUO_SIGNING_KEY", "TENUO_MODE", "TENUO_TRUSTED_ROOTS", "TENUO_ISSUER_KEY"):
            os.environ[name] = "SECRET-VALUE-" + name
        os.environ["TENUO_MODE"] = "observe"
        from tools.middleware import tool_policy as tp
        assert "tenuo" not in sys.modules, "tenuo must be imported lazily"
        eng = tp._tenuo()
        for name in list(os.environ):
            assert not name.startswith("TENUO_"), name
        assert logging.getLogger("tenuo").level == logging.ERROR
        cp = sys.modules.get("tenuo.control_plane")
        if cp is not None:
            assert cp.get_client() is None
        tp._assert_engine_pristine(eng)
        assert logging.getLogger("tenuo").level == logging.ERROR
        print("OK")
    """)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TENUO_")}
    env["LOG_DIR"] = str(tmp_path)
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120,
                          env=env, cwd=str(tmp_path))
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip().endswith("OK")
    assert "SECRET-VALUE" not in output
    warn = [line for line in output.splitlines() if "Removed Tenuo environment variables" in line]
    assert len(warn) == 1
    for name in ("TENUO_CONNECT_TOKEN", "TENUO_CONTROL_PLANE_URL", "TENUO_API_KEY", "TENUO_AUTHORIZER_NAME",
                 "TENUO_SIGNING_KEY", "TENUO_MODE", "TENUO_TRUSTED_ROOTS", "TENUO_ISSUER_KEY"):
        assert name in warn[0]


# ---------------------------------------------------------------------------
# logging hygiene
# ---------------------------------------------------------------------------
SENTINEL = "SENTINEL-s3cr3t-value"


def test_no_argument_value_reaches_logs_or_decisions(caplog):
    tw = _turn({"t": _tool(a={"type": "exact", "value": "ok"})})
    with caplog.at_level(logging.DEBUG):
        decisions = [
            tp.evaluate(tw, "t", {"a": SENTINEL}),
            asyncio.run(tp.aevaluate(tw, "t", {"a": SENTINEL})),
            tp.evaluate(tw, "t", {"a": "ok", "b": SENTINEL}),
            tp.evaluate(tw, "t", {"a": {SENTINEL}}),
        ]
    assert all(not d.allowed for d in decisions)
    for d in decisions:
        assert SENTINEL not in repr(d)
    for rec in caplog.records:
        assert SENTINEL not in rec.getMessage()
        assert SENTINEL not in str(rec.args)
    assert [r for r in caplog.records if r.name.startswith("tenuo")] == []  # logger pinned to WARNING


def test_semantic_errors_never_echo_the_submitted_value():
    for rule in ({"type": "regex", "pattern": "(" + SENTINEL},
                 {"type": "cidr", "cidr": SENTINEL},
                 {"type": "subpath", "root": SENTINEL},
                 {"type": "url_safe", "allow_domains": [SENTINEL + "/"]},
                 {"type": "shlex", "allow": [SENTINEL + " x"]},
                 {"type": "pattern", "pattern": "[" + SENTINEL},
                 {"type": "url_pattern", "pattern": SENTINEL}):
        assert SENTINEL not in _bad(rule)


def test_config_error_exposes_path_and_reason():
    err = ToolPolicyConfigError("tools.a.args.b", "invalid CIDR")
    assert (err.path, err.reason) == ("tools.a.args.b", "invalid CIDR")


# ---------------------------------------------------------------------------
# benchmark (AC-22)
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_aevaluate_p95_under_1ms():
    tw = _turn({"t": _tool(n={"type": "range", "min": 1, "max": 10}, m={"type": "one_of", "values": ["a", "b"]},
                           p={"type": "pattern", "pattern": "/x/*"})})
    args = {"n": 3, "m": "a", "p": "/x/y"}

    async def go():
        for _ in range(100):
            await tp.aevaluate(tw, "t", args)
        out = []
        for _ in range(2000):
            t0 = time.perf_counter()
            d = await tp.aevaluate(tw, "t", args)
            out.append(time.perf_counter() - t0)
            assert d.allowed
        return out

    samples = sorted(asyncio.run(go()))
    p95 = samples[int(len(samples) * 0.95) - 1]
    print(f"aevaluate p95 = {p95 * 1000:.3f} ms")
    assert p95 < 0.001 * PERF_FACTOR


# ---------------------------------------------------------------------------
# fix round 1
# ---------------------------------------------------------------------------
def test_builtin_tool_schemas_never_decide(caplog):  # H1
    tw = _turn({"free": {}}, names=["free", "run_code", "execute_sql", "delete_file", "http_request",
                                    "shell_command"], default="allow")
    with caplog.at_level(logging.DEBUG):
        for name in ("run_code", "execute_sql", "delete_file", "http_request", "shell_command"):
            d = tp.evaluate(tw, name, {"query": "anything", "code": "x = 1"})
            assert d.allowed is True, name
            assert asyncio.run(tp.aevaluate(tw, name, {"code": "x"})).allowed is True
    assert [r for r in caplog.records if r.name.startswith("tenuo") and r.levelno >= logging.WARNING] == []


def test_execute_sql_with_a_pattern_rule():  # H1
    tw = _turn({"execute_sql": _tool(query={"type": "pattern", "pattern": "SELECT *"})})
    assert tp.evaluate(tw, "execute_sql", {"query": "SELECT 1"}).allowed is True
    d = tp.evaluate(tw, "execute_sql", {"query": "DROP TABLE x"})
    assert (d.allowed, d.error_type, d.field) == (False, "constraint_violation", "query")


def test_regex_budget_rejects_costly_patterns_without_building_them(monkeypatch):  # H2
    built = []

    def spy(*a, **k):
        built.append(a)
        raise AssertionError("Regex must not be constructed")

    monkeypatch.setattr(tp, "_engine", dataclasses.replace(tp._tenuo(), Regex=spy))
    tools = {f"t{i}": _tool(**{f"k{j}": {"type": "regex", "pattern": r"\w{208}"} for j in range(4)})
             for i in range(500)}  # 2000 near-limit regex rules
    start = time.perf_counter()
    with pytest.raises(ValueError) as exc:
        ToolAuthorizationConfig.model_validate({"tools": tools})
    assert time.perf_counter() - start < 1.0
    assert exc.value.errors()[0]["msg"].endswith("too many pattern rules")
    assert built == []


def test_pattern_rule_budget_counts_regex_glob_and_url_patterns():  # H2(a)
    kinds = [{"type": "regex", "pattern": "^a$"}, {"type": "pattern", "pattern": "a*"},
             {"type": "url_pattern", "pattern": "https://example.com/*"}]
    ok = {f"t{i}": _tool(k=kinds[i % 3]) for i in range(32)}
    ToolAuthorizationConfig.model_validate({"tools": ok})
    with pytest.raises(ValueError) as exc:
        ToolAuthorizationConfig.model_validate({"tools": {**ok, "t99": _tool(k=kinds[0])}})
    assert exc.value.errors()[0]["ctx"]["error"].path == "tools"
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(name="p", middleware_type="tool_authorization",
                                     config={"tools": {**ok, "t99": _tool(k=kinds[0])}})
    assert "invalid config for tool_authorization (tools): too many pattern rules" in str(exc.value)


@pytest.mark.parametrize("pattern", [
    r"\w{208}", r"\d{60}", r"\s{51}", r"a{51}", r"a{51,}", r"a{1,51}", r"x{100}{100}", r"(a{100}){100}{100}",
    "(", r"(?P<n>", r"\w{26}", r"\p{L}{26}", r"(\w{5}){6}", r"[\w.]{30}", r"[^\W\d]{30}", r"\w" * 26,
    r"(?:\w{5}){5}\w{5}", r"(?:\w|\d){26}",
    # verbose mode: Rust ignores whitespace inside {}, Python reads a literal (the bypass of round 1)
    r"(?x)\w{2 0 9}", r"(?x)\w{ 209 }", r"(?x)[\w]{20 9}", r"(?ix)\w{20 9}", r"(?x:\w{2 0 9})",
    r"(?-x)a", r"(?i-x)a", r"(?X)a", r"a(?x)", r"(?:(?x)a)",
    # whitespace / "#" inside a quantifier, whatever the flags
    r"\w{2 0 9}", r"\w{ 209 }", r"[\w]{20 9}", r"a{1 ,2}", r"a{1, 2}", r"a{1#2}", "a{1\t,3}",
    # classes read differently by the two engines
    r"[a&&b]", r"[a--b]", r"[a~~b]", r"[[:alpha:]]", r"[[a]]", r"[a-z[0-9]]",
    # Rust-only / Python-only syntax: rejected by the parser
    r"\Qabc\E", r"\x{41}", r"(?<name>a)", r"(?U)a", r"(?R)a", r"(?#comment)a", r"\p", r"\p{", "\\pL\\", "a\\",
    "[abc", r"\p{" + "L" * 100 + "}",
])
def test_regex_static_bounds_reject(pattern):  # H2(b), HIGH-A, HIGH-B
    assert "invalid regular expression" in _bad({"type": "regex", "pattern": pattern})


@pytest.mark.parametrize("pattern", [
    r"^https://[a-z0-9.-]+/api/.*$", r"^\w+$", r"\d+", r"[a-z]{3,20}", r"^[A-Z]{2}[0-9]{4}$", r"(a|b)+c?",
    r"^(?:ab)+$", r"a{50}", r"(?:a+)*b", r"\p{L}+", r"\pL+", r".{50}", r"[^a]{50}", r".{50}.{50}", r"\w{25}",
    r"(?i)^[a-z]+$", r"(?s).*", r"(?m)^a$", r"\{ 209 \}", r"[{ 209 }]", r"x{2}", r"(\w){3}", r"(?:a{2}b){2}",
    r"(a{2}){3}", r"[\w.]{10}", r"\p{L}{10}", r"\(\?x\)", r"[(?x)]", 
    r"[]a]", r"[^]a]", r"[a\]b]", r"^\d{3}-\d{4}$", r"[α-ω]{50}", r"(?i)caf\u00e9",
])
def test_regex_static_bounds_accept_ordinary_patterns(pattern):  # H2(b), HIGH-B
    _cfg({"t": _tool(k={"type": "regex", "pattern": pattern})})


def test_regex_cost_model_calibration_points():
    cost = tp._regex_cost
    assert cost("abc") == 3
    assert cost(".{50}") == 50 * tp.WEIGHT_WIDE == cost("[^a]{50}")
    assert cost("[a-z]{50}") == 50  # ASCII positive class: 1 per position
    assert cost("[α-ω]{5}") == 5 * tp.WEIGHT_WIDE
    assert cost(r"\w{20}") == 20 * tp.WEIGHT_UNICODE == cost(r"\p{L}{20}") == cost(r"[^\w]{20}")
    assert cost(r"(\w{2}){3}") == 6 * tp.WEIGHT_UNICODE  # nested repeats multiply
    assert cost(r"\w+") == cost(r"\w*") == tp.WEIGHT_UNICODE  # loops count their body once
    assert cost(r"\w{3,}") == 3 * tp.WEIGHT_UNICODE
    assert cost("a|b|c") == 1  # python folds single-character alternatives into one class
    assert cost("ab|cd") == 4
    worst = r"\w" * (tp.PATTERN_COST_CAP // tp.WEIGHT_UNICODE)
    assert cost(worst) <= tp.PATTERN_COST_CAP
    with pytest.raises(ValueError):
        cost(worst + "a" * (tp.PATTERN_COST_CAP - cost(worst) + 1))


def test_regex_longer_than_the_static_limit_is_rejected():
    with pytest.raises(ValueError):
        tp._check_regex_static("a" * (tp.MAX_REGEX_LENGTH + 1))
    tp._check_regex_static("a" * tp.MAX_REGEX_LENGTH)


def _rss_mb():
    try:
        with open("/proc/self/statm") as fh:
            return int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
    except (OSError, ValueError):
        return None


def _validate_timed(tools):
    start = time.perf_counter()
    cfg = ToolAuthorizationConfig.model_validate({"tools": tools})
    return cfg, time.perf_counter() - start


def test_per_pattern_cap_worst_case_builds_cheaply():  # HIGH-B (i)
    for pattern in (r"\w" * 25, r"\w{25}", r"\p{L}{25}", r"(?:\w{5}){5}", r"[^x]{50}" * 8, r".{50}" * 8):
        tp._regex_cost(pattern)  # at or under the cap
        tp.reset_for_tests()
        _, elapsed = _validate_timed({"t": _tool(k={"type": "regex", "pattern": pattern})})
        assert elapsed < 0.05 * PERF_FACTOR, pattern


def test_policy_at_the_total_cap_builds_fast_and_small():  # HIGH-B (ii)
    # worst case: Unicode-heavy patterns, each just under the per-pattern cap, up to the policy cap
    per = tp.PATTERN_COST_CAP // tp.WEIGHT_UNICODE
    n = tp.POLICY_COST_CAP // (per * tp.WEIGHT_UNICODE)
    tools = {f"t{i}": _tool(k={"type": "regex", "pattern": f"{i % 7}" + r"\w{" + str(per - 1) + "}"})
             for i in range(n)}
    rss0 = _rss_mb()
    cfg, elapsed = _validate_timed(tools)
    assert cfg.compiled.pattern_cost <= tp.POLICY_COST_CAP
    assert elapsed < 0.5 * PERF_FACTOR
    if rss0 is not None:
        assert _rss_mb() - rss0 < 100
    # one more worst-case pattern crosses the policy cap
    tools["extra"] = _tool(k={"type": "regex", "pattern": r"\w{25}"})
    tools["extra2"] = _tool(k={"type": "regex", "pattern": r"\w{25}"})
    with pytest.raises(ValueError) as exc:
        ToolAuthorizationConfig.model_validate({"tools": tools})
    assert exc.value.errors()[0]["ctx"]["error"].path == "tools"
    assert exc.value.errors()[0]["msg"].endswith("too many pattern rules")


def test_32_wide_patterns_at_the_cap_validate_quickly_and_cached():  # HIGH-B
    tools = {f"t{i}": _tool(k={"type": "regex", "pattern": f"{i}" + "[^x]{50}" * 7}) for i in range(32)}
    # each: 1 + 7*200 = 1401 <= cap; 32 of them = 44832 > POLICY cap -> rejected by the policy budget, not built
    with pytest.raises(ValueError) as exc:
        ToolAuthorizationConfig.model_validate({"tools": tools})
    assert exc.value.errors()[0]["msg"].endswith("too many pattern rules")
    ok = {f"t{i}": _tool(k={"type": "regex", "pattern": f"{i}" + "[^x]{50}" * 7}) for i in range(11)}
    rss0 = _rss_mb()
    cfg, elapsed = _validate_timed(ok)
    assert elapsed < 0.5 * PERF_FACTOR
    if rss0 is not None:
        assert _rss_mb() - rss0 < 100
    assert ToolAuthorizationConfig.model_validate({"tools": ok}).compiled is cfg.compiled  # cached again


def test_verbose_bypass_never_reaches_the_engine(monkeypatch):  # HIGH-A
    def spy(*a, **k):
        raise AssertionError("Regex must not be constructed")

    monkeypatch.setattr(tp, "_engine", dataclasses.replace(tp._tenuo(), Regex=spy))
    for pattern in (r"(?x)\w{2 0 9}", r"(?x)\w{ 209 }", r"(?x)[\w]{20 9}"):
        assert "invalid regular expression" in _bad({"type": "regex", "pattern": pattern})


def _fake_policy(cost):
    return tp.CompiledPolicy("enforce", "deny", {}, frozenset(), pattern_count=1, pattern_cost=cost)


def test_cache_eviction_respects_the_weight_budget(monkeypatch):  # cache
    monkeypatch.setattr(tp, "POLICY_CACHE_WEIGHT_BUDGET", 100)
    with tp._policy_cache_lock:
        for i, cost in enumerate((39, 39, 39)):  # weight 40 each
            tp._cache_put(f"k{i}", _fake_policy(cost))
        assert list(tp._policy_cache) == ["k1", "k2"] and tp._policy_cache_weight == 80
        tp._policy_cache.move_to_end("k1")  # k2 is now the least recently used
        tp._cache_put("k3", _fake_policy(59))  # weight 60: evicts until <= 100
        assert list(tp._policy_cache) == ["k1", "k3"] and tp._policy_cache_weight == 100
        tp._cache_put("k1", _fake_policy(0))  # replacing an entry re-weighs it
        assert tp._policy_cache_weight == 61
        tp._cache_put("huge", _fake_policy(500))  # a single oversized entry is kept alone, never loops forever
        assert list(tp._policy_cache) == ["huge"]


def test_large_value_list_policy_weighs_more():
    small = _cfg({"t": _tool(k={"type": "one_of", "values": ["a", "b"]})}).compiled
    big_values = [f"value-{i}" for i in range(200)]
    big = _cfg({"t": _tool(k={"type": "one_of", "values": big_values})}).compiled
    assert small.value_count == 2 and big.value_count == 200
    assert tp._weight(big) == 1 + 200 // tp.VALUES_PER_WEIGHT > tp._weight(small) == 1


def test_cache_weight_tracks_real_policies_and_resets():
    a = _cfg({"t": _tool(k={"type": "regex", "pattern": r"\w{10}"})}).compiled
    assert tp._policy_cache_weight == 1 + a.pattern_cost == 1 + 10 * tp.WEIGHT_UNICODE
    _cfg({"u": {}})
    assert tp._policy_cache_weight == a.pattern_cost + 2
    tp.reset_for_tests()
    assert tp._policy_cache_weight == 0 and len(tp._policy_cache) == 0


def test_arg_names_colliding_with_builder_parameters():  # M1
    rules = {n: {"type": "exact", "value": "x"} for n in ("tool", "self", "constraints", "kwargs")}
    tw = _turn({"search": _tool(**rules)})
    assert tp.evaluate(tw, "search", {n: "x" for n in rules}).allowed is True
    d = tp.evaluate(tw, "search", {**{n: "x" for n in rules}, "constraints": "y"})
    assert (d.allowed, d.field) == (False, "constraints")


def test_star_in_tool_keys_is_rejected_by_the_schema():  # M3
    for name in ("*", "a*", "*b"):
        with pytest.raises(ValueError) as exc:
            ToolAuthorizationConfig.model_validate({"tools": {name: {}}})
        assert "must not contain '*'" in str(exc.value)


def test_star_tool_names_never_get_a_capability_and_unlisted_deny_skips_the_engine(monkeypatch):  # M3
    tw = _turn({"a": {}}, names=["a", "*", "x*"], default="allow")
    assert tp.evaluate(tw, "*", {}).error_type == "tool_not_allowed"
    assert tp.evaluate(tw, "x*", {}).error_type == "tool_not_allowed"
    assert tp.evaluate(tw, "anything_else", {}).error_type == "tool_not_allowed"
    deny = _turn({"a": {}}, names=["a", "b"])
    monkeypatch.setattr(tp, "_engine", dataclasses.replace(
        tp._tenuo(), enforce_tool_call=lambda *a, **k: pytest.fail("engine called"),
        enforce_tool_call_async=lambda *a, **k: pytest.fail("engine called")))
    assert tp.evaluate(deny, "*", {}).error_type == "tool_not_allowed"
    assert tp.evaluate(deny, "b", {}).error_type == "tool_not_allowed"
    assert asyncio.run(tp.aevaluate(deny, "zzz", {})).error_type == "tool_not_allowed"


def test_is_offered_includes_server_tools():  # M4
    policy = _cfg({"server:web_search": {}, "a": {}}, default="deny").compiled
    assert tp.is_offered(policy, "server:web_search") and tp.is_offered(policy, "a")
    assert not tp.is_offered(policy, "server:code_execution") and not tp.is_offered(policy, "b")


def test_both_error_kinds_share_one_422_format():  # M5
    structural = _msg_of({"tools": {"t": {"args": {"k": {"type": "exact", "value": None}}}}})
    semantic = _msg_of({"tools": {"t": _tool(k={"type": "regex", "pattern": "("})}})
    for msg in (structural, semantic):
        assert msg.count("Value error") == 0
        assert msg.startswith("invalid config for tool_authorization (tools.t.args.k")
    assert semantic.endswith("(tools.t.args.k): invalid regular expression")


def _msg_of(config):
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(name="p", middleware_type="tool_authorization", config=config)
    return exc.value.errors()[0]["msg"].removeprefix("Value error, ")


def test_reset_for_tests_clears_issuer_and_state():  # L6
    first = tp._issuer()
    tp.reset_for_tests()
    assert tp._issuer() is not first


def test_unlisted_tool_under_default_allow_ignores_large_arguments(monkeypatch):
    tw = _turn({"search": {}}, names=["search", "other"], default="allow")
    big = {"blob": "x" * 1_000_000}
    early, eval_args = tp._prepare(tw, "other", big)
    assert early is None and eval_args == {}
    assert tp.evaluate(tw, "other", big).allowed is True
    assert asyncio.run(tp.aevaluate(tw, "other", big)).allowed is True


def test_failed_engine_import_backs_off_then_retries(monkeypatch, tool_policy_reset):
    import sys

    from tools.middleware import tool_policy as tp

    clock = {"t": 1000.0}
    monkeypatch.setattr(tp.time, "monotonic", lambda: clock["t"])
    tool_policy_reset.reset_for_tests()
    original = sys.modules.get("tenuo")
    monkeypatch.setitem(sys.modules, "tenuo", None)
    with pytest.raises(ToolPolicyError):
        tp._tenuo()
    # Importable again, but still inside the back-off window: fails without importing.
    if original is not None:
        sys.modules["tenuo"] = original
    else:
        sys.modules.pop("tenuo")
    with pytest.raises(ToolPolicyError):
        tp._tenuo()
    clock["t"] += tp.ENGINE_RETRY_BACKOFF_S + 1
    assert tp._tenuo() is not None


def test_engine_lock_timeout_fails_closed_without_backoff(monkeypatch, tool_policy_reset):
    tool_policy_reset.reset_for_tests()
    monkeypatch.setattr(tp, "ENGINE_LOCK_TIMEOUT_S", 0.05)
    assert tp._engine_lock.acquire(timeout=1)
    result: list[BaseException] = []

    def _call():
        try:
            tp._tenuo()
        except BaseException as exc:  # noqa: BLE001
            result.append(exc)

    t = threading.Thread(target=_call)
    t.start()
    t.join(5)
    tp._engine_lock.release()
    assert isinstance(result[0], ToolPolicyError) and result[0].reason == "engine_unavailable"
    assert tp._engine_retry_at == 0.0  # a lock timeout is not an import failure
    assert tp._tenuo() is not None  # lock released: loads normally
