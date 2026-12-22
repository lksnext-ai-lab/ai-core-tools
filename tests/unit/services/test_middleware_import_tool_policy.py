"""Importing a tool_authorization middleware: tool renames move rules (fail closed), errors carry a field path and
never echo values, engine failures propagate, export -> import round-trips the config."""
from unittest.mock import MagicMock, patch

import pytest

from models.middleware import MiddlewareType
from schemas.export_schemas import ExportMiddlewareSchema
from services.middleware_import_service import MiddlewareImportService
from utils.tool_policy_errors import ToolPolicyConfigError, ToolPolicyError

pytestmark = pytest.mark.unit

TOOL_AUTH = MiddlewareType.TOOL_AUTHORIZATION


@pytest.fixture(autouse=True)
def _reset():
    from tools.middleware import tool_policy

    tool_policy.reset_for_tests()
    yield
    tool_policy.reset_for_tests()


def _item(config, name="policy", mw_type="tool_authorization"):
    return ExportMiddlewareSchema(name=name, middleware_type=mw_type, config=config)


def _policy(tools, default="allow"):
    return {"default": default, "mode": "enforce", "tools": tools}


def _validate(config, renames=None, name="policy"):
    return MiddlewareImportService._validated_config(_item(config, name), TOOL_AUTH, config, renames)


def test_rename_moves_tool_rule_and_leaves_server_keys():
    cfg = _policy({"old_agent": {"args": {"k": {"type": "range", "max": 3}}}, "server:web": {}, "other": {}})
    out = _validate(cfg, {"old_agent": "new_agent"})
    assert set(out["tools"]) == {"new_agent", "server:web", "other"}
    assert out["tools"]["new_agent"]["args"]["k"]["max"] == 3


def test_server_key_is_never_renamed_even_if_it_matches_a_rename():
    out = _validate(_policy({"server:web": {}}), {"server:web": "renamed"})
    assert set(out["tools"]) == {"server:web"}


def test_no_renames_keeps_config():
    out = _validate(_policy({"a": {}}), None)
    assert set(out["tools"]) == {"a"}


def test_rename_onto_existing_key_is_rejected():
    with pytest.raises(ToolPolicyConfigError) as exc:
        _validate(_policy({"old_agent": {}, "new_agent": {}}), {"old_agent": "new_agent"})
    assert exc.value.path == "config.tools" and "collide" in exc.value.reason


def test_swap_is_allowed():
    cfg = _policy({"a": {"args": {"k": {"type": "range", "max": 1}}}, "b": {"args": {"k": {"type": "range", "max": 2}}}})
    out = _validate(cfg, {"a": "b", "b": "a"})
    assert out["tools"]["b"]["args"]["k"]["max"] == 1 and out["tools"]["a"]["args"]["k"]["max"] == 2


def test_chain_is_allowed():
    out = _validate(_policy({"a": {}, "b": {}}), {"a": "b", "b": "c"})
    assert set(out["tools"]) == {"b", "c"}


def test_rename_to_self_is_allowed():
    out = _validate(_policy({"a": {}, "b": {}}), {"a": "a"})
    assert set(out["tools"]) == {"a", "b"}


def test_case_mismatch_with_a_renamed_tool_is_rejected():
    with pytest.raises(ToolPolicyConfigError) as exc:
        _validate(_policy({"Foo": {}}), {"foo": "bar"})
    assert "case" in exc.value.reason


def test_validate_tool_policies_persists_nothing_and_checks_only_policies():
    session = MagicMock()
    svc = MiddlewareImportService(session)
    svc.validate_tool_policies([_item({"a": 1}, name="g", mw_type="guardrails"), _item(_policy({"a": {}}))])
    with pytest.raises(ToolPolicyConfigError):
        svc.validate_tool_policies([_item(_policy({"t": {"args": {"k": {"type": "nope"}}}}))])
    session.add.assert_not_called()
    session.commit.assert_not_called()


def test_import_for_agent_fails_closed_for_a_policy_whatever_the_cause():
    service = MiddlewareImportService(MagicMock())
    good = _item(_policy({"t": {}}))
    with patch.object(MiddlewareImportService, "get_by_name_and_app", return_value=None), \
            patch.object(MiddlewareImportService, "import_item", side_effect=ValueError("description too long")):
        with pytest.raises(ToolPolicyConfigError) as exc:
            service.import_for_agent([good], ["policy"], 1)
    assert exc.value.path == "middleware" and "description" not in str(exc.value)


def test_import_for_agent_keeps_warning_for_other_middleware_types():
    service = MiddlewareImportService(MagicMock())
    other = _item({}, name="g", mw_type="guardrails")
    with patch.object(MiddlewareImportService, "get_by_name_and_app", return_value=None), \
            patch.object(MiddlewareImportService, "import_item", side_effect=ValueError("boom")):
        ids, warnings = service.import_for_agent([other], ["g"], 1)
    assert ids == [] and warnings == ["boom"]


def test_linking_existing_policy_with_a_renamed_tool_rule_is_rejected():
    service = MiddlewareImportService(MagicMock())
    existing = MagicMock(middleware_type=TOOL_AUTH, config={"tools": {"old": {}}}, middleware_id=9)
    existing.name = "shared"
    with patch.object(MiddlewareImportService, "get_by_name_and_app", return_value=existing):
        with pytest.raises(ToolPolicyConfigError):
            service.import_for_agent([], ["shared"], 1, tool_renames={"old": "new"})
        ids, _ = service.import_for_agent([], ["shared"], 1, tool_renames={"unrelated": "x"})
    assert ids == [9]


def test_two_old_names_to_same_new_name_is_rejected():
    with pytest.raises(ToolPolicyConfigError) as exc:
        _validate(_policy({"a": {}, "b": {}}), {"a": "c", "b": "c"})
    assert exc.value.path == "config.tools"


@pytest.mark.parametrize("target", ["search_docs_12", "a2a_remote", "python_repl"])
def test_rename_to_reserved_shape_is_rejected(target):
    with pytest.raises(ToolPolicyConfigError):
        _validate(_policy({"old_agent": {}}), {"old_agent": target})


def test_invalid_config_raises_with_path_and_no_echoed_value():
    secret = "SECRET-VALUE-123"
    cfg = _policy({"tool": {"args": {"k": {"type": secret, "max": 1}}}})
    with pytest.raises(ToolPolicyConfigError) as exc:
        _validate(cfg)
    assert exc.value.path.startswith("tools") or exc.value.path == "config"
    assert "Middleware 'policy' is not valid" in exc.value.reason
    assert secret not in str(exc.value)


def test_invalid_default_value_not_echoed():
    with pytest.raises(ToolPolicyConfigError) as exc:
        _validate({"default": "LEAKY-VALUE", "tools": {}})
    assert "LEAKY-VALUE" not in str(exc.value)


def test_engine_failure_propagates_as_is():
    err = ToolPolicyError(reason="engine_unavailable")
    with patch("tools.middleware.tool_policy.compile_policy", side_effect=err):
        with pytest.raises(ToolPolicyError) as exc:
            _validate(_policy({"a": {}}))
    assert exc.value is err


def test_hitl_validation_error_stays_a_plain_value_error():
    with pytest.raises(ValueError) as exc:
        MiddlewareImportService._validated_config(
            _item({"interrupt_on": 5}, mw_type="human_in_the_loop"),
            MiddlewareType.HUMAN_IN_THE_LOOP, {"interrupt_on": 5}, None)
    assert not isinstance(exc.value, ToolPolicyConfigError)


def test_import_for_agent_does_not_swallow_policy_errors_into_warnings():
    service = MiddlewareImportService(MagicMock())
    bad = _item(_policy({"t": {"args": {"k": {"type": "nope"}}}}))
    with patch.object(MiddlewareImportService, "get_by_name_and_app", return_value=None):
        with pytest.raises(ToolPolicyConfigError):
            service.import_for_agent([bad], ["policy"], 1)


def test_export_import_round_trip_keeps_config_without_tenuo_on_export():
    from schemas.export_schemas import MiddlewareExportFileSchema, ExportMetadataSchema

    cfg = _validate(_policy({"a": {"args": {"k": {"type": "range", "max": 3}}}, "server:web": {}}))
    exported = MiddlewareExportFileSchema(metadata=ExportMetadataSchema(), middleware=_item(cfg))
    reloaded = MiddlewareExportFileSchema(**exported.model_dump(mode="json"))
    assert reloaded.middleware.config == cfg
    assert _validate(reloaded.middleware.config) == cfg


def _policy_item(name="Guard"):
    return _item(_policy({"safe_tool": {}}, default="deny"), name=name)


def test_duplicate_name_shadowing_a_policy_is_rejected_before_any_write():
    other = _item({"run_limit": 50}, name="Guard", mw_type="model_call_limit")
    with pytest.raises(ToolPolicyConfigError) as exc:
        MiddlewareImportService.validate_tool_policies([_policy_item(), other])
    assert exc.value.path == "middlewares" and exc.value.reason == "duplicate middleware name"
    with pytest.raises(ToolPolicyConfigError):  # same name once stripped
        MiddlewareImportService.validate_tool_policies([_policy_item("Guard "), other])


def test_duplicate_names_of_non_policies_are_not_this_checks_business():
    a = _item({"run_limit": 1}, name="x", mw_type="model_call_limit")
    MiddlewareImportService.validate_tool_policies([a, a])


def test_blank_policy_name_is_rejected():
    with pytest.raises(ToolPolicyConfigError):
        MiddlewareImportService.validate_tool_policies([_policy_item("   ")])


def test_agent_with_two_policies_is_rejected():
    from types import SimpleNamespace

    agent = SimpleNamespace(middleware_names=["P1", "P2"])
    with pytest.raises(ToolPolicyConfigError):
        MiddlewareImportService.validate_tool_policies([_policy_item("P1"), _policy_item("P2")], agents=[agent])
    MiddlewareImportService.validate_tool_policies(
        [_policy_item("P1"), _policy_item("P2")], agents=[SimpleNamespace(middleware_names=["P1"])])
