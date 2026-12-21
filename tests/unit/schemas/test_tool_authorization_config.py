"""Unit tests for the tool_authorization middleware config schema (structural validation)."""
import json

import pytest
from pydantic import ValidationError

from models.middleware import MiddlewareType
from schemas.middleware_schemas import (
    CONFIG_MODELS,
    CreateUpdateMiddlewareSchema,
    ToolAuthorizationConfig,
    parse_middleware_config,
)

VALID_RULES = {
    "any": {"type": "any"},
    "exact": {"type": "exact", "value": "x"},
    "one_of": {"type": "one_of", "values": ["a", 1, 2.5]},
    "not_one_of": {"type": "not_one_of", "values": ["rm"]},
    "pattern": {"type": "pattern", "pattern": "docs/*"},
    "regex": {"type": "regex", "pattern": "^[a-z]+$"},
    "range": {"type": "range", "min": 1, "max": 10},
    "range_min_only": {"type": "range", "min": 0},
    "subpath": {"type": "subpath", "root": "/workspace"},
    "url_safe": {"type": "url_safe", "allow_domains": ["example.com"]},
    "url_pattern": {"type": "url_pattern", "pattern": "https://example.com/*"},
    "cidr": {"type": "cidr", "cidr": "10.0.0.0/8"},
    "shlex": {"type": "shlex", "allow": ["ls", "cat"]},
}


def _payload(config):
    return {"name": "Policy", "middleware_type": "tool_authorization", "config": config}


def _cfg(args, **extra):
    return {"default": "deny", "mode": "enforce", "tools": {"search_x_1": {"args": args}}, **extra}


def test_registered_type():
    assert MiddlewareType("tool_authorization") is MiddlewareType.TOOL_AUTHORIZATION
    assert CONFIG_MODELS[MiddlewareType.TOOL_AUTHORIZATION] is ToolAuthorizationConfig


@pytest.mark.parametrize("rule", list(VALID_RULES.values()), ids=list(VALID_RULES))
def test_each_rule_type_is_valid_and_round_trips(rule):
    cfg = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": rule}))
    dumped = cfg.model_dump()
    again = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, dumped)
    assert again.model_dump() == dumped
    assert dumped["tools"]["search_x_1"]["args"]["k"]["type"] == rule["type"]


def test_defaults():
    cfg = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {})
    assert (cfg.default, cfg.mode, cfg.tools) == ("deny", "observe", {})
    assert cfg.compiled is not None  # compiled by the validator (step_004)
    assert (cfg.compiled.mode, cfg.compiled.default) == ("observe", "deny")


def test_exact_keeps_type():
    five = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "exact", "value": 5}}))
    text = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "exact", "value": "5"}}))
    flag = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "exact", "value": True}}))
    assert five.model_dump()["tools"]["search_x_1"]["args"]["k"]["value"] == 5
    v = five.model_dump()["tools"]["search_x_1"]["args"]["k"]["value"]
    assert type(v) is int
    assert text.model_dump()["tools"]["search_x_1"]["args"]["k"]["value"] == "5"
    assert flag.model_dump()["tools"]["search_x_1"]["args"]["k"]["value"] is True


def test_range_min_greater_than_max_reports_path():
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(**_payload(_cfg({"k": {"type": "range", "min": 5, "max": 1}})))
    msg = str(exc.value)
    assert "tools.search_x_1.args.k" in msg
    assert "min must be <= max" in msg


def test_range_needs_a_bound():
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "range"}}))


@pytest.mark.parametrize("rule", [
    {"type": "one_of", "values": []},
    {"type": "not_one_of", "values": []},
    {"type": "url_safe", "allow_domains": []},
    {"type": "shlex", "allow": []},
])
def test_empty_lists_rejected_with_path(rule):
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(**_payload(_cfg({"k": rule})))
    assert "tools.search_x_1.args.k" in str(exc.value)


def test_422_message_includes_path_for_unknown_rule_type():
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(**_payload(_cfg({"k": {"type": "SECRET-TAG-42"}})))
    msg = exc.value.errors()[0]["msg"]  # (pydantic's str() also renders a truncated input_value)
    assert "tools.search_x_1.args.k" in msg
    assert "unknown rule type" in msg
    assert "SECRET-TAG-42" not in msg  # the submitted tag is never echoed


@pytest.mark.parametrize("config", [
    {"unknown": 1},
    {"tools": {"t": {"args": {}, "extra": 1}}},
    {"tools": {"t": {"args": {"k": {"type": "any", "extra": 1}}}}},
])
def test_extra_fields_rejected(config):
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, config)


def test_server_tool_with_args_rejected():
    cfg = {"default": "deny", "mode": "observe", "tools": {"server:web_search": {"args": {"q": {"type": "any"}}}}}
    with pytest.raises(ValidationError, match="server tools only accept allow/deny"):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, cfg)


def test_server_tool_without_args_ok_and_bad_key_rejected():
    ok = {"tools": {"server:web_search": {}}}
    parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, ok)
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": {"server:Web-Search": {}}})


def test_deny_enforce_without_tools_rejected():
    with pytest.raises(ValidationError, match="would block every tool call"):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"default": "deny", "mode": "enforce"})


def test_deny_observe_without_tools_ok():
    parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"default": "deny", "mode": "observe", "tools": {}})


def test_allow_enforce_without_tools_ok():
    parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"default": "allow", "mode": "enforce"})


@pytest.mark.parametrize("name", ["1bad", "has space", "a.b", "", "x" * 129])
def test_bad_arg_names_rejected(name):
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({name: {"type": "any"}}))


def test_limits():
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "exact", "value": "x" * 1001}}))
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": {"x" * 129: {}}})
    many = {f"a{i}": {"type": "any"} for i in range(51)}
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg(many))
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": {f"t{i}": {} for i in range(501)}})


def _loc_msg(rule):
    with pytest.raises(ValueError) as exc:
        CreateUpdateMiddlewareSchema(**_payload(_cfg({"k": rule})))
    return str(exc.value)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 1e400])
def test_non_finite_numbers_rejected(bad):
    for rule in (
        {"type": "range", "min": bad},
        {"type": "range", "max": bad},
        {"type": "exact", "value": bad},
        {"type": "one_of", "values": [bad]},
    ):
        with pytest.raises(ValidationError):
            parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": rule}))


@pytest.mark.parametrize("bad", [True, "7", None])
def test_range_bounds_must_be_numbers(bad):
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "range", "min": bad}}))


def test_range_keeps_int_exact():
    cfg = parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k": {"type": "range", "min": 1, "max": 2.5}}))
    rule = cfg.model_dump()["tools"]["search_x_1"]["args"]["k"]
    assert type(rule["min"]) is int and rule["max"] == 2.5
    json.dumps(cfg.model_dump(), allow_nan=False)


def test_bad_scalar_message_is_readable_and_path_has_no_tags():
    msg = _loc_msg({"type": "exact", "value": None})
    assert "(tools.search_x_1.args.k.value)" in msg
    assert "must be a string" in msg
    assert ".exact" not in msg and ".bool" not in msg
    assert "(tools.search_x_1.args.k.min)" in _loc_msg({"type": "range", "min": "7"})
    assert "(tools.search_x_1.args.k.values.0)" in _loc_msg({"type": "one_of", "values": [None]})


def test_trailing_newline_names_rejected():
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, _cfg({"k\n": {"type": "any"}}))
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": {"server:web\n": {}}})


@pytest.mark.parametrize("name", ["bad\nname", "x\u202ey", " lead", "trail ", "Server:Foo", "SERVER:foo", "server:"])
def test_bad_tool_keys_rejected(name):
    with pytest.raises(ValidationError):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": {name: {}}})


def test_aggregate_size_bounds():
    with pytest.raises(ValidationError, match="too large"):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {
            "tools": {f"t{i}": {"args": {"a": {"type": "exact", "value": "x" * 1000}}} for i in range(300)}})
    many_rules = {f"t{i}": {"args": {f"a{j}": {"type": "any"} for j in range(10)}} for i in range(201)}
    with pytest.raises(ValidationError, match="too many argument rules"):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": many_rules})
    many_values = {f"t{i}": {"args": {"a": {"type": "one_of", "values": list(range(200))}}} for i in range(51)}
    with pytest.raises(ValidationError, match="too many one_of/not_one_of values"):
        parse_middleware_config(MiddlewareType.TOOL_AUTHORIZATION, {"tools": many_values})
