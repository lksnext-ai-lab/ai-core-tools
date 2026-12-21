"""Extra verified Tenuo 0.3.11 facts used by tool_policy.py (the main contract file is frozen)."""
from __future__ import annotations

import inspect

import pytest
import tenuo
from tenuo import Exact, Range, SigningKey, Warrant, Wildcard, enforce_tool_call

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("tenuo_default_logger_level")]


def _mint(caps: dict):
    issuer, holder = SigningKey.generate(), SigningKey.generate()
    b = Warrant.mint_builder()
    for name, cons in caps.items():
        b = b.capability(name, dict(cons))
    return b.holder(holder.public_key).ttl(60).mint(issuer).bind(holder), issuer.public_key


class _EmptySchemas:
    def __bool__(self):
        return True

    def get(self, _name, default=None):
        return default


def test_builtin_tool_schemas_deny_critical_tools_by_default():
    # CONTRACT: `schemas or TOOL_SCHEMAS`: critical built-in tool names are denied even with an unconstrained
    # capability, and an EMPTY dict falls back to the built-ins (it is falsy).
    bw, root = _mint({"run_code": {}, "execute_sql": {}})
    for schemas in (None, {}):
        r = enforce_tool_call("run_code", {"code": "x"}, bw, trusted_roots=[root], schemas=schemas)
        assert r.allowed is False
        # Tenuo's own type is "policy_violation"; tool_policy maps unknown types to "policy_denied".
        assert r.error_type == "policy_violation"


def test_truthy_empty_schemas_object_disables_the_builtin_table():
    # CONTRACT: a truthy object whose .get() returns None disables the risk table; our policy alone decides.
    bw, root = _mint({"run_code": {}, "execute_sql": {"query": Wildcard()}})
    for tool, args in (("run_code", {"code": "x"}), ("execute_sql", {"query": "select 1"})):
        r = enforce_tool_call(tool, args, bw, trusted_roots=[root], schemas=_EmptySchemas())
        assert r.allowed is True, tool


def test_capability_with_name_star_matches_every_tool():
    # CONTRACT: a capability named "*" is a wildcard over tool names; tool_policy never grants one.
    bw, root = _mint({"*": {}})
    assert enforce_tool_call("anything_at_all", {"a": 1}, bw, trusted_roots=[root], schemas=_EmptySchemas()).allowed


def test_capability_dict_form_and_kwarg_collision():
    # CONTRACT: capability(tool, constraints_dict) is the safe form; kwargs named tool/self/constraints collide.
    params = list(inspect.signature(Warrant.mint_builder().capability).parameters)
    assert params[:2] == ["tool", "constraints"]
    bw, root = _mint({"t": {"tool": Exact("x"), "constraints": Exact("y"), "n": Range(max=3)}})
    ok = enforce_tool_call("t", {"tool": "x", "constraints": "y", "n": 1}, bw, trusted_roots=[root],
                           schemas=_EmptySchemas())
    assert ok.allowed is True
    with pytest.raises(TypeError):
        Warrant.mint_builder().capability("t", tool=Exact("x"))
    assert tenuo.__version__ == "0.3.11"
