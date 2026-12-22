"""Contract suite for the `tenuo` library (pinned ==0.3.11).

This file MUST be re-validated on every bump of `tenuo`. All use of Tenuo in
the backend lives in `backend/tools/middleware/tool_policy.py`; the constraint
constructor signatures and evaluation semantics fixed here (see the
`# CONTRACT:` comments) are what that translator relies on.

Unit tests only: no DB, no network.

Performance knobs: the p95 benchmarks (marked ``slow``) apply a default safety
multiplier of 3x to their thresholds so shared CI runners do not flake. Setting
``CI_PERF_LENIENT=1`` raises the multiplier to 10x. CI does not set it today.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import pickle
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import tenuo
import tenuo.config
import tenuo.runtime
from tenuo.config import EnforcementMode
from tenuo import (
    Cidr,
    Exact,
    NotOneOf,
    OneOf,
    Pattern,
    Range,
    Regex,
    Shlex,
    SigningKey,
    Subpath,
    UrlPattern,
    UrlSafe,
    Warrant,
    Wildcard,
    enforce_tool_call,
    enforce_tool_call_async,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("tenuo_default_logger_level")]

LENIENT = os.environ.get("CI_PERF_LENIENT") == "1"
# Default safety multiplier on perf thresholds (see module docstring).
PERF_FACTOR = 10.0 if LENIENT else 3.0


@pytest.fixture(autouse=True)
def _pristine_tenuo_global_state():
    """Tenuo keeps process-global config; no test may leak or depend on it."""
    assert tenuo.config.get_config().mode == EnforcementMode.ENFORCE
    assert tenuo.runtime.get_runtime() is None
    try:
        yield
    finally:
        tenuo.config.reset_config()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _mint(capabilities: dict, ttl: int = 60):
    """capabilities: {tool_name: {arg: constraint}} -> (bound_warrant, issuer_pub)."""
    issuer = SigningKey.generate()
    holder = SigningKey.generate()
    builder = Warrant.mint_builder()
    for name, cons in capabilities.items():
        builder = builder.capability(name, **cons)
    w = builder.holder(holder.public_key).ttl(ttl).mint(issuer)
    return w.bind(holder), issuer.public_key


def _enforce(caps: dict, tool: str, args: dict, ttl: int = 60):
    bw, root = _mint(caps, ttl)
    return enforce_tool_call(tool, args, bw, trusted_roots=[root])


async def _aenforce(caps: dict, tool: str, args: dict):
    bw, root = _mint(caps)
    return await enforce_tool_call_async(tool, args, bw, trusted_roots=[root])


def _run(coro):
    return asyncio.run(coro)


def _check(constraint, value) -> bool:
    return _enforce({"t": {"a": constraint}}, "t", {"a": value}).allowed


# --------------------------------------------------------------------------
# 1. version
# --------------------------------------------------------------------------
def test_tenuo_version_is_pinned():
    assert tenuo.__version__ == "0.3.11"


# --------------------------------------------------------------------------
# 2. constructor signatures
# --------------------------------------------------------------------------
class TestConstraintConstructors:
    def test_exact(self):
        assert _check(Exact("x"), "x")

    def test_one_of(self):
        assert _check(OneOf(["a", "b"]), "b")

    def test_not_one_of(self):
        assert _check(NotOneOf(["a"]), "z")
        assert not _check(NotOneOf(["a"]), "a")

    def test_pattern(self):
        assert _check(Pattern("ab*"), "abc")
        assert not _check(Pattern("ab*"), "xbc")

    def test_regex(self):
        assert _check(Regex("^a+$"), "aaa")
        assert not _check(Regex("^a+$"), "b")

    def test_range_only_min(self):
        c = Range(min=2)
        assert _check(c, 3)
        assert not _check(c, 1)

    def test_range_only_max(self):
        c = Range(max=5)
        assert _check(c, 3)
        assert not _check(c, 9)

    def test_range_min_and_max(self):
        c = Range(min=1, max=5)
        assert _check(c, 1)
        assert _check(c, 5)
        assert not _check(c, 6)
        assert not _check(c, 0)

    def test_subpath(self):
        c = Subpath("/data")
        assert _check(c, "/data/x.txt")
        assert not _check(c, "/etc/passwd")

    def test_url_safe_allow_domains_keyword(self):
        c = UrlSafe(allow_domains=["example.com"])
        assert _check(c, "https://example.com/x")
        assert not _check(c, "https://evil.test/x")

    def test_url_pattern(self):
        c = UrlPattern("https://example.com/*")
        assert _check(c, "https://example.com/a")
        assert not _check(c, "https://other.com/a")

    def test_cidr(self):
        c = Cidr("10.0.0.0/8")
        assert _check(c, "10.1.2.3")
        assert not _check(c, "192.168.0.1")

    def test_shlex_allow_keyword(self):
        c = Shlex(allow=["ls"])
        assert _check(c, "ls -la")
        assert not _check(c, "rm -rf /")

    def test_wildcard(self):
        assert _check(Wildcard(), "anything")
        assert _check(Wildcard(), 42)


class TestSafetyConstraintsDenyBypasses:
    """Real deny assertions for the safety-oriented constraints."""

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://169.254.169.254/latest/meta-data",
    ])
    def test_url_safe_denies_private_loopback_metadata_by_default(self, url):
        # CONTRACT: private/loopback/metadata hosts are denied even when they
        # are listed in allow_domains, and when they are not.
        assert not _check(UrlSafe(allow_domains=["example.com"]), url)
        assert not _check(
            UrlSafe(allow_domains=["127.0.0.1", "10.0.0.1", "169.254.169.254"]), url)

    @pytest.mark.parametrize("path", [
        "/data/../etc/passwd",
        "/data/a/../../etc/passwd",
    ])
    def test_subpath_traversal_denied(self, path):
        assert not _check(Subpath("/data"), path)

    def test_pattern_bypass_inputs_denied(self):
        assert not _check(Pattern("/x/*"), "/y/x")
        assert not _check(Pattern("ab*"), "xab")  # anchored at start
        assert not _check(Pattern("ab*"), 42)     # non-string

    def test_regex_bypass_inputs_denied(self):
        assert not _check(Regex("^a+$"), "aaa\nb")  # newline smuggling
        assert not _check(Regex("^a+$"), "baaa")
        assert not _check(Regex("a+"), "bbb")

    @pytest.mark.parametrize("cmd", [
        "ls; rm -rf /",
        "ls $(whoami)",
        "ls | cat /etc/passwd",
        "ls `id`",
        "ls && rm x",
        "ls\nrm x",
        "ls > /etc/x",
    ])
    def test_shlex_metacharacter_injection_denied(self, cmd):
        assert not _check(Shlex(allow=["ls"]), cmd)


# --------------------------------------------------------------------------
# 3. invalid constructor input
# --------------------------------------------------------------------------
class TestInvalidConstructorInput:
    def test_invalid_regex_raises(self):
        with pytest.raises(Exception):
            Regex("(")

    def test_invalid_cidr_raises(self):
        with pytest.raises(Exception):
            Cidr("10.0.0.0/99")

    def test_range_min_greater_than_max_is_not_validated_by_tenuo(self):
        # CONTRACT: Tenuo no valida min>max; lo valida nuestro schema
        # (ArgRuleRange). Range(min=5, max=1) constructs fine and then denies
        # every value (observed: 3 -> denied).
        c = Range(min=5, max=1)
        assert not _check(c, 3)

    def test_range_without_bounds_is_not_validated_by_tenuo(self):
        # CONTRACT: Range() with no bounds constructs and allows any number;
        # our schema requires at least one bound.
        assert _check(Range(), 3)

    def test_bool_does_not_match_int_constraints(self):
        # CONTRACT: Tenuo is type-strict: True does not match Exact(1) /
        # OneOf([1]) and 1 does not match Exact(True) / OneOf([True]).
        # (Mixed bool/int lists in one_of remain the schema's concern.)
        assert not _check(Exact(1), True)
        assert not _check(OneOf([1]), True)
        assert not _check(Exact(True), 1)
        assert not _check(OneOf([True]), 1)
        assert not _check(Range(max=5), True)


# --------------------------------------------------------------------------
# 4-6. basic semantics
# --------------------------------------------------------------------------
class TestBasicSemantics:
    def test_capability_without_constraints_allows_any_arg(self):
        # CONTRACT: no constraints on the capability => any args allowed.
        r = _enforce({"a2a_billing": {}}, "a2a_billing", {"query": "hi"})
        assert r.allowed is True

    def test_extra_arg_on_constrained_tool_denied(self):
        # CONTRACT: unknown (extra) arg on a constrained tool ->
        # error_type == "constraint_violation" and constraint_violated is the
        # extra argument's name.
        r = _enforce({"t": {"k": Range(min=1, max=5)}}, "t", {"k": 2, "extra": "x"})
        assert r.allowed is False
        assert r.error_type == "constraint_violation"
        assert r.constraint_violated == "extra"

    def test_unknown_tool_denied_tool_not_allowed(self):
        r = _enforce({"t": {"k": Wildcard()}}, "other", {"k": 1})
        assert r.allowed is False
        assert r.error_type == "tool_not_allowed"

    def test_result_fields_present_on_allow(self):
        r = _enforce({"t": {"k": Wildcard()}}, "t", {"k": 1})
        assert r.allowed is True
        assert r.warrant_id
        assert hasattr(r, "denial_reason")


# --------------------------------------------------------------------------
# EnforcementResult shape read by step_004
# --------------------------------------------------------------------------
_RESULT_FIELDS = ("allowed", "error_type", "constraint_violated", "warrant_id",
                  "denial_reason", "observed")


class TestEnforcementResultShape:
    def test_fields_present_on_allow_and_deny(self):
        allow = _enforce({"t": {"k": Wildcard()}}, "t", {"k": 1})
        deny = _enforce({"t": {"k": Range(max=5)}}, "t", {"k": 9})
        for r in (allow, deny):
            for field in _RESULT_FIELDS:
                assert hasattr(r, field), field
        assert allow.allowed is True
        assert allow.observed is False
        assert deny.allowed is False
        assert deny.observed is False

    def test_denial_has_str_error_type_and_warrant_id(self):
        for r in (
            _enforce({"t": {"k": Range(max=5)}}, "t", {"k": 9}),
            _enforce({"t": {"k": Range(max=5)}}, "other", {"k": 1}),
        ):
            assert r.allowed is False
            assert isinstance(r.error_type, str)
            assert r.error_type
            assert r.warrant_id

    # step_004 wraps all of these as `evaluation_error`; Tenuo itself never
    # raises, it returns a denial.
    def test_non_json_value_in_args_is_denied_not_raised(self):
        r = _enforce({"t": {"k": Wildcard()}}, "t", {"k": {1, 2}})
        assert r.allowed is False
        assert r.error_type == "tenuo_error"

    def test_bytes_value_is_denied_as_wrong_type(self):
        r = _enforce({"t": {"k": Range(max=5)}}, "t", {"k": b"x"})
        assert r.allowed is False
        assert r.error_type == "constraint_violation"
        assert r.constraint_violated == "k"

    @pytest.mark.parametrize("bad_args", [[1], None, "k=1"])
    def test_non_dict_args_is_denied_internal_error(self, bad_args):
        r = _enforce({"t": {"k": Wildcard()}}, "t", bad_args)
        assert r.allowed is False
        assert r.error_type == "internal_error"


# --------------------------------------------------------------------------
# 7-8. type strictness and ranges
# --------------------------------------------------------------------------
class TestTypeStrictness:
    def test_exact_int_does_not_match_string(self):
        assert _check(Exact(5), 5)
        assert not _check(Exact(5), "5")

    def test_one_of_int_does_not_match_string(self):
        assert _check(OneOf([1, 2]), 1)
        assert not _check(OneOf([1, 2]), "1")

    def test_range_max_allows_and_denies(self):
        assert _check(Range(max=5), 3)
        assert not _check(Range(max=5), 9)

    def test_range_float_value(self):
        # CONTRACT: float values are accepted by Range and compared as numbers;
        # True (bool) is denied (see bool test).
        assert _check(Range(max=5), 4.5)
        assert not _check(Range(max=5), 5.5)

    def test_range_huge_int_above_2_53_does_not_raise(self):
        # CONTRACT: ints > 2**53 do not crash enforcement; 2**60 vs max=5 is
        # denied (constraint_violation).
        big = 2**60
        try:
            ok = _check(Range(max=5), big)
        except Exception as exc:  # undocumented behaviour is a contract change
            pytest.fail(f"Range with int > 2**53 raised {type(exc).__name__}")
        assert ok is False

    def test_range_huge_int_below_huge_max(self):
        try:
            ok = _check(Range(max=float(2**60)), 2**60 - 1)
        except Exception as exc:
            pytest.fail(f"raised {type(exc).__name__}")
        # CONTRACT (observed on 0.3.11): 2**60-1 is below float(2**60) and
        # is allowed.
        assert ok is True


# --------------------------------------------------------------------------
# 9. missing argument
# --------------------------------------------------------------------------
def test_constrained_arg_missing_from_args_is_denied():
    # CONTRACT: a constrained arg absent from args is DENIED by Tenuo 0.3.11
    # (error_type="constraint_violation", constraint_violated=<arg name>,
    # denial_reason "missing required argument"; NOT a "missing_argument"
    # type). step_004 relies on this exact behaviour.
    r = _enforce({"t": {"k": Range(min=1, max=5)}}, "t", {})
    assert r.allowed is False
    assert r.error_type == "constraint_violation"
    assert r.constraint_violated == "k"


# --------------------------------------------------------------------------
# 10. expiry
# --------------------------------------------------------------------------
@pytest.mark.slow
def test_expired_warrant_is_denied():
    bw, root = _mint({"t": {"k": Wildcard()}}, ttl=1)
    time.sleep(1.5)
    r = enforce_tool_call("t", {"k": 1}, bw, trusted_roots=[root])
    # CONTRACT: expired warrant -> allowed False, error_type == "expired".
    assert r.allowed is False
    assert r.error_type == "expired"


# --------------------------------------------------------------------------
# 11. TTL cap
# --------------------------------------------------------------------------
class TestTtl:
    def test_max_warrant_ttl_constant(self):
        assert tenuo.MAX_WARRANT_TTL_SECS == 7776000

    def test_ttl_above_max_raises_at_mint(self):
        # CONTRACT: ttl > MAX_WARRANT_TTL_SECS raises tenuo InvalidTtl
        # ("Validation error: Invalid TTL ... exceeds protocol maximum") at mint().
        with pytest.raises(Exception) as ei:
            _mint({"t": {"k": Wildcard()}}, ttl=tenuo.MAX_WARRANT_TTL_SECS + 1)
        assert type(ei.value).__name__ == "InvalidTtl"

    def test_ttl_at_max_mints(self):
        bw, _ = _mint({"t": {"k": Wildcard()}}, ttl=tenuo.MAX_WARRANT_TTL_SECS)
        assert bw is not None


# --------------------------------------------------------------------------
# 12. sync/async parity and thread-safety
# --------------------------------------------------------------------------
class TestSyncAsyncAndThreads:
    CAPS = {"t": {"k": Range(min=1, max=5), "s": OneOf(["a", "b"])}}

    def test_sync_and_async_agree(self):
        bw, root = _mint(self.CAPS)
        for args in ({"k": 2, "s": "a"}, {"k": 9, "s": "a"}, {"k": 2, "s": "z"}):
            rs = enforce_tool_call("t", args, bw, trusted_roots=[root])
            ra = _run(enforce_tool_call_async("t", args, bw, trusted_roots=[root]))
            assert (rs.allowed, rs.error_type, rs.constraint_violated) == (
                ra.allowed, ra.error_type, ra.constraint_violated)

    def test_eight_threads_share_one_bound_warrant(self):
        bw, root = _mint(self.CAPS)

        def work(i):
            out = []
            for n in range(50):
                ok = enforce_tool_call("t", {"k": 1 + (n % 5), "s": "a"}, bw, trusted_roots=[root])
                bad = enforce_tool_call("t", {"k": 99, "s": "a"}, bw, trusted_roots=[root])
                out.append((ok.allowed, bad.allowed))
            return out

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = [f.result() for f in [ex.submit(work, i) for i in range(8)]]
        for res in results:
            assert all(a is True and b is False for a, b in res)


# --------------------------------------------------------------------------
# 13. empty warrant
# --------------------------------------------------------------------------
def test_warrant_without_capabilities_behaviour_is_recorded():
    issuer = SigningKey.generate()
    holder = SigningKey.generate()
    try:
        w = Warrant.mint_builder().holder(holder.public_key).ttl(60).mint(issuer)
    except Exception as exc:
        # CONTRACT: mint() with no capabilities raises ValidationError
        # ("capabilities (or tools) are required for execution warrants").
        # The translator never calls it that way (AD-4: no capabilities ->
        # bound=None, every call denied as tool_not_allowed).
        assert type(exc).__name__ == "ValidationError"
        return
    pytest.fail("mint() accepted a warrant with no capabilities; revisit AD-4")


# --------------------------------------------------------------------------
# Observe mode is process-global and FAILS OPEN
# --------------------------------------------------------------------------
class TestObserveMode:
    def test_observe_mode_flips_denials_to_allowed(self):
        # CONTRACT: enforce_tool_call(_async) post-processes results with the
        # global config (`_apply_observe_mode`). In OBSERVE mode every denial
        # becomes allowed=True/observed=True. step_004 must never configure
        # observe mode, and must treat this as a fail-open switch.
        bw, root = _mint({"t": {"k": Range(min=1, max=5)}})
        try:
            tenuo.config.configure(trusted_roots=[root], mode="observe")
            assert tenuo.config.get_config().mode == EnforcementMode.OBSERVE
            r = enforce_tool_call("t", {"k": 99}, bw, trusted_roots=[root])
            assert r.allowed is True
            assert r.observed is True
            assert r.error_type == "constraint_violation"
            ra = _run(enforce_tool_call_async("t", {"k": 99}, bw, trusted_roots=[root]))
            assert ra.allowed is True
            assert ra.observed is True
        finally:
            tenuo.config.reset_config()
        assert tenuo.config.get_config().mode == EnforcementMode.ENFORCE
        r = enforce_tool_call("t", {"k": 99}, bw, trusted_roots=[root])
        assert r.allowed is False
        assert r.observed is False


# --------------------------------------------------------------------------
# 14. no egress (AC-24)
# --------------------------------------------------------------------------
def _egress_env(tmp_path) -> dict:
    unrelated = SigningKey.generate().public_key.to_bytes().hex()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TENUO_")}
    env.update({
        "TENUO_CONNECT_TOKEN": "x",
        "TENUO_CONTROL_PLANE_URL": "http://203.0.113.1",
        "TENUO_API_KEY": "x",
        "TENUO_AUTHORIZER_NAME": "x",
        "TENUO_SIGNING_KEY": "x",
        "TENUO_ISSUER_KEY": "x",
        "TENUO_ROOT_KEY": "x",
        # "observe" must NOT be auto-enabled from the environment: the
        # `not allowed` assertion in the child proves it.
        "TENUO_MODE": "observe",
        "TENUO_ENV": "production",
        "TENUO_DEV_MODE": "1",
        "TENUO_TEST_MODE": "1",
        "TENUO_TRUSTED_ROOTS": unrelated,
        "TENUO_REQUIRE_EXTENSION": "1",
        "TENUO_HOME": str(tmp_path),
        "TENUO_K8S_POD_NAME": "pod-x",
        "TENUO_CLOUD_REGION": "eu-west-1",
        "TENUO_ENVIRONMENT": "production",
        "TENUO_DEPLOY_ID": "deploy-x",
    })
    return env


_EGRESS_CODE = textwrap.dedent(
    """
    import os, socket, sys, asyncio

    def _boom(*a, **k):
        raise RuntimeError("egress")

    socket.socket.connect = _boom
    socket.socket.connect_ex = _boom
    socket.create_connection = _boom
    socket.getaddrinfo = _boom

    def _threads():
        return len(os.listdir("/proc/self/task")) if sys.platform == "linux" else None

    threads_before = _threads()

    import tenuo_core

    class _NoControlPlane:
        def __init__(self, *a, **k):
            raise RuntimeError("ControlPlaneClient constructed")

    tenuo_core.ControlPlaneClient = _NoControlPlane

    import tenuo
    from tenuo import (SigningKey, Warrant, Range, OneOf, Pattern,
                       enforce_tool_call, enforce_tool_call_async)

    issuer = SigningKey.generate()
    holder = SigningKey.generate()
    w = (Warrant.mint_builder()
         .capability("t", k=Range(min=1, max=5), s=OneOf(["a"]), p=Pattern("x*"))
         .holder(holder.public_key).ttl(60).mint(issuer))
    bw = w.bind(holder)
    args = {"k": 2, "s": "a", "p": "xy"}
    roots = [issuer.public_key]
    r1 = enforce_tool_call("t", args, bw, trusted_roots=roots)
    r2 = asyncio.run(enforce_tool_call_async("t", args, bw, trusted_roots=roots))
    assert r1.allowed and r2.allowed, (r1.error_type, r2.error_type)
    bad = {**args, "k": 9}
    r3 = enforce_tool_call("t", bad, bw, trusted_roots=roots)
    r4 = asyncio.run(enforce_tool_call_async("t", bad, bw, trusted_roots=roots))
    # With TENUO_MODE=observe in the env these would be allowed if the env
    # auto-enabled observe mode.
    assert not r3.allowed, "env var enabled observe mode (sync)"
    assert not r4.allowed, "env var enabled observe mode (async)"

    assert "tenuo.control_plane" not in sys.modules, "control plane imported"
    if threads_before is not None:
        assert _threads() == threads_before, (threads_before, _threads())
    print("OK")
    """
)


class TestNoEgress:
    def test_no_egress_with_tenuo_env_vars_set(self, tmp_path):
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _EGRESS_CODE],
            env=_egress_env(tmp_path), capture_output=True, text=True,
            timeout=120, cwd=str(tmp_path),
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert proc.stdout.strip().endswith("OK")


# --------------------------------------------------------------------------
# 15. KeyRegistry
# --------------------------------------------------------------------------
def test_key_registry_has_no_entries_after_mint_and_enforce():
    assert hasattr(tenuo, "KeyRegistry")
    reg = tenuo.KeyRegistry.get_instance()
    before = set(reg.list_keys())
    _enforce({"t": {"k": Wildcard()}}, "t", {"k": 1})
    after = set(reg.list_keys())
    # CONTRACT: mint+bind+enforce with explicit keys never touches the global
    # KeyRegistry (AC-23).
    assert after == before


# --------------------------------------------------------------------------
# Logging: what tenuo emits (step_004 keeps the "tenuo" logger >= WARNING)
# --------------------------------------------------------------------------
SENTINEL = "SENTINEL-s3cr3t"


def _allow_and_deny_with_sentinel():
    caps = {"t": {"a": Exact("ok")}}
    allow = _enforce(caps, "t", {"a": "ok"})
    deny = _enforce(caps, "t", {"a": SENTINEL})
    assert allow.allowed is True
    assert deny.allowed is False
    return deny


class TestLogging:
    def test_tenuo_logger_at_warning_is_silent_on_allow(self, caplog):
        tlog = logging.getLogger("tenuo")
        old = tlog.level
        tlog.setLevel(logging.WARNING)
        try:
            with caplog.at_level(logging.DEBUG):
                _enforce({"t": {"a": Exact("ok")}}, "t", {"a": "ok"})
        finally:
            tlog.setLevel(old)
        assert [r for r in caplog.records if r.name.startswith("tenuo")] == []

    def test_sentinel_argument_value_never_logged(self, caplog):
        # CONTRACT (0.3.11): even at DEBUG, tenuo logs only the denial reason
        # (no argument values). If a bump changes this, step_004 must keep the
        # tenuo logger at WARNING or above.
        with caplog.at_level(logging.DEBUG):
            _allow_and_deny_with_sentinel()
        assert caplog.records  # tenuo does log at DEBUG/INFO
        for rec in caplog.records:
            assert SENTINEL not in rec.getMessage()
            assert SENTINEL not in str(rec.args)

    def test_result_repr_contains_input_value(self):
        # CONTRACT: the EnforcementResult echoes the call arguments, so its
        # repr / `arguments` carry input values. This is why step_004 uses
        # fixed denial reasons and never logs the result repr.
        deny = _allow_and_deny_with_sentinel()
        assert SENTINEL in repr(deny)
        assert deny.arguments == {"a": SENTINEL}


# --------------------------------------------------------------------------
# BoundWarrant must stay out of checkpointed state
# --------------------------------------------------------------------------
class TestBoundWarrantNotSerializable:
    def test_pickle_raises(self):
        bw, _ = _mint({"t": {"k": Wildcard()}})
        with pytest.raises(TypeError):
            pickle.dumps(bw)

    def test_deepcopy_raises(self):
        bw, _ = _mint({"t": {"k": Wildcard()}})
        with pytest.raises(TypeError):
            copy.deepcopy(bw)


# --------------------------------------------------------------------------
# 16. benchmark (AC-22)
# --------------------------------------------------------------------------
def _p95(samples):
    s = sorted(samples)
    return s[int(len(s) * 0.95) - 1]


@pytest.mark.slow
class TestBenchmark:
    def test_async_enforce_p95_under_1ms(self):
        bw, root = _mint({"t": {"n": Range(min=1, max=10), "m": OneOf(["a", "b"]),
                                "p": Pattern("/x/*")}})
        args = {"n": 3, "m": "a", "p": "/x/y"}

        async def go():
            for _ in range(100):  # warmup
                await enforce_tool_call_async("t", args, bw, trusted_roots=[root])
            out = []
            for _ in range(2000):
                t0 = time.perf_counter()
                r = await enforce_tool_call_async("t", args, bw, trusted_roots=[root])
                out.append(time.perf_counter() - t0)
                assert r.allowed
            return out

        p95 = _p95(_run(go())) * 1000
        limit = 1.0 * PERF_FACTOR
        print("BENCH enforce_async p95_ms=%.4f limit=%.1f" % (p95, limit))
        assert p95 < limit, f"p95 {p95:.3f} ms >= {limit} ms"

    def test_mint_bind_30_capabilities_p95_under_5ms(self):
        issuer = SigningKey.generate()
        holder = SigningKey.generate()
        out = []
        for _ in range(200):
            t0 = time.perf_counter()
            b = Warrant.mint_builder()
            for i in range(30):
                b = b.capability(f"tool_{i}", n=Range(min=1, max=10), m=OneOf(["a", "b"]))
            w = b.holder(holder.public_key).ttl(60).mint(issuer)
            w.bind(holder)
            out.append(time.perf_counter() - t0)
        p95 = _p95(out) * 1000
        limit = 5.0 * PERF_FACTOR
        print("BENCH mint_bind_30 p95_ms=%.4f limit=%.1f" % (p95, limit))
        assert p95 < limit, f"p95 {p95:.3f} ms >= {limit} ms"


# --------------------------------------------------------------------------
# 17. MCP prefix (OQ-9 b)
# --------------------------------------------------------------------------
def test_mcp_client_tool_name_prefix_defaults_to_false():
    from langchain_mcp_adapters.client import MultiServerMCPClient
    from langchain_mcp_adapters.tools import load_mcp_tools

    for fn in (MultiServerMCPClient.__init__, load_mcp_tools):
        params = inspect.signature(fn).parameters
        assert "tool_name_prefix" in params
        assert params["tool_name_prefix"].default is False


def test_mcp_tools_are_not_prefixed_by_default():
    # Behavioural, network-free: a fake session lists one tool. Only the
    # tool_name_prefix flag changes the name, proving the default leaves
    # names (and thus warrant capability keys) untouched.
    from types import SimpleNamespace

    from langchain_mcp_adapters.tools import load_mcp_tools
    from mcp import types as mcp_types

    class FakeSession:
        async def list_tools(self, cursor=None):
            tool = mcp_types.Tool(
                name="search", description="d",
                inputSchema={"type": "object", "properties": {}})
            return SimpleNamespace(tools=[tool], nextCursor=None)

    default = _run(load_mcp_tools(FakeSession(), server_name="weather"))
    assert [t.name for t in default] == ["search"]
    prefixed = _run(load_mcp_tools(FakeSession(), server_name="weather",
                                   tool_name_prefix=True))
    assert [t.name for t in prefixed] == ["weather_search"]


# --------------------------------------------------------------------------
# carry-over: first-import cost (printed, not asserted)
# --------------------------------------------------------------------------
def test_first_import_cost_is_reported():
    code = ("import time,sys;t=time.perf_counter();import tenuo;"
            "print('%.0f' % ((time.perf_counter()-t)*1000), 'ms',"
            "'langchain' , 'tenuo.langchain' in sys.modules,"
            "'control_plane', 'tenuo.control_plane' in sys.modules)")
    proc = subprocess.run([sys.executable, "-I", "-c", code],
                          capture_output=True, text=True, timeout=120)
    print("FIRST_IMPORT", proc.stdout.strip())
    assert proc.returncode == 0
