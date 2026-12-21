"""Renaming an agent used as a tool carries its rules to the new name, scoped to its PARENT agents' middlewares,
in the caller's transaction, rejecting (never skipping) a clash or an invalid result."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from models.middleware import MiddlewareType
from services.agent_service import AgentService
from services.middleware_service import MiddlewareService

pytestmark = pytest.mark.unit

TOOL_AUTH = MiddlewareType.TOOL_AUTHORIZATION
HITL = MiddlewareType.HUMAN_IN_THE_LOOP
PARENT, OTHER = 100, 200


@pytest.fixture(autouse=True)
def _reset():
    from tools.middleware import tool_policy

    tool_policy.reset_for_tests()
    yield
    tool_policy.reset_for_tests()


def _mw(config, mw_type=TOOL_AUTH, mid=1, agents=(PARENT,)):
    return SimpleNamespace(middleware_id=mid, middleware_type=mw_type, config=config,
                           agent_associations=[SimpleNamespace(agent_id=a) for a in agents])


def _rename(rows, old="old_agent", new="new_agent", parents=(PARENT,), agent_id=7):
    """Runs the rename with the repository patched: ``get_attached_to_agents`` honours the parent scope."""
    db = MagicMock()

    def attached(_db, _app, agent_ids, types, lock=False):
        assert lock  # the rename path always locks the rows
        ids = set(agent_ids)
        return [r for r in rows if r.middleware_type in types and ids & {a.agent_id for a in r.agent_associations}]

    with patch("services.middleware_service.MiddlewareRepository.parent_agent_ids", return_value=list(parents)), \
            patch("services.middleware_service.MiddlewareRepository.get_attached_to_agents", side_effect=attached):
        result = MiddlewareService.apply_agent_tool_rename(db, 5, agent_id, old, new)
    return db, result


def _policy(tools, default="allow"):
    return {"default": default, "mode": "enforce", "tools": tools}


def test_rule_moves_in_a_parent_exclusive_policy_and_is_revalidated():
    mw = _mw(_policy({"old_agent": {"args": {"k": {"type": "range", "max": 3}}}}))
    db, _ = _rename([mw])
    assert "old_agent" not in mw.config["tools"] and mw.config["tools"]["new_agent"]["args"]["k"]["max"] == 3
    db.commit.assert_not_called()  # the caller commits, together with the agent rename


def test_shared_policy_rejects_the_rename_and_nothing_changes():
    shared = _mw(_policy({"old_agent": {}}), agents=(PARENT, OTHER))
    exclusive = _mw(_policy({"old_agent": {}}), mid=2)
    before = (dict(shared.config), dict(exclusive.config))
    with pytest.raises(ValueError, match="shared with other agents"):
        _rename([exclusive, shared])
    assert (shared.config, exclusive.config) == before  # two-phase: the exclusive one is not half-renamed


def test_policy_of_non_parent_agents_with_the_same_key_is_untouched():
    unrelated = _mw(_policy({"old_agent": {}}), mid=2, agents=(OTHER,))
    before = dict(unrelated.config)
    _rename([unrelated])
    assert unrelated.config == before


def test_clash_is_rejected_and_nothing_changes():
    clash = _policy({"old_agent": {}, "new_agent": {"args": {"k": {"type": "exact", "value": 1}}}})
    other = _mw(_policy({"old_agent": {}}), mid=2)
    mw = _mw(clash)
    before_other = dict(other.config)
    with pytest.raises(ValueError, match="already has a rule"):
        _rename([other, mw])
    assert mw.config is clash and other.config == before_other  # two-phase: even earlier rows stay unchanged


def test_overlong_new_name_is_rejected_not_skipped():
    mw = _mw(_policy({"old_agent": {}}))
    with pytest.raises(ValueError, match="cannot be used in a tool policy"):
        _rename([mw], new="x" * 130)
    assert "old_agent" in mw.config["tools"]


def test_reserved_old_name_moves_nothing():
    mw = _mw(_policy({"download_url_to_workspace": {"args": {"url": {"type": "url_safe", "allow_domains": ["example.com"]}}}}))
    before = dict(mw.config)
    _rename([mw], old="download_url_to_workspace", new="harmless")
    assert mw.config == before


def test_agent_without_parents_changes_nothing():
    mw = _mw(_policy({"old_agent": {}}))
    _rename([mw], parents=())
    assert "old_agent" in mw.config["tools"]


def test_hitl_rules_are_scoped_too_and_report_the_agents_to_cancel():
    rule = {"allowed_decisions": ["approve"]}
    parent_hitl = _mw({"interrupt_on": {"old_agent": rule}}, HITL, 3, agents=(PARENT,))
    unrelated = _mw({"interrupt_on": {"old_agent": rule}}, HITL, 4, agents=(OTHER,))
    sandbox = _mw({"interrupt_on": {"Bash": rule}}, HITL, 5, agents=(OTHER,))
    _, cancel = _rename([parent_hitl, unrelated, sandbox], old="Bash", new="renamed")
    assert sandbox.config == {"interrupt_on": {"Bash": rule}}  # reserved platform name: never moved
    _, cancel = _rename([parent_hitl, unrelated])
    assert "new_agent" in parent_hitl.config["interrupt_on"] and "old_agent" not in parent_hitl.config["interrupt_on"]
    assert "old_agent" in unrelated.config["interrupt_on"] and "new_agent" not in unrelated.config["interrupt_on"]
    assert cancel == [PARENT]


def test_cancel_approvals_after_rename_commits_only_when_needed():
    db = MagicMock()
    with patch("services.middleware_service.approvals.cancel_pending_for_agents") as cancel:
        MiddlewareService.cancel_approvals_after_rename(db, [])
        cancel.assert_not_called()
        MiddlewareService.cancel_approvals_after_rename(db, [1])
        cancel.assert_called_once()
    db.commit.assert_called_once()


@pytest.mark.parametrize("name", ["download_url_to_workspace", "Bash", "python_repl", "load_skill", "fetch_file_in_base64",
                                  "playground_content_retriever_3"])
def test_reserved_platform_names_are_rejected_for_agents(name):
    with pytest.raises(ValueError, match="reserved platform tool name"):
        AgentService._reject_reserved_agent_name(name)


@pytest.mark.parametrize("name", ["a2a_crm", "a2a crm", "rust_repl", "Zig REPL"[:0] + "zig_repl", "search_my_docs_12",
                                  "search_silo_3"])
def test_reserved_shapes_are_rejected_for_agents(name):
    with pytest.raises(ValueError, match="reserved platform tool name or shape"):
        AgentService._reject_reserved_agent_name(name)


@pytest.mark.parametrize("name", ["Report Writer", "bash helper", "my a2a crm", "My python_repl clone", "search helper", "search_notes"])
def test_ordinary_agent_names_are_accepted(name):
    AgentService._reject_reserved_agent_name(name)


def test_rename_onto_an_existing_rule_is_rejected_even_when_the_old_name_has_none():
    mw = _mw(_policy({"mcp_send_mail": {}}, default="deny"))
    with pytest.raises(ValueError, match="already has a rule"):
        _rename([mw], old="denied_sub", new="mcp_send_mail")
    assert mw.config["tools"] == {"mcp_send_mail": {}}


def test_poc_r3_shared_policy_cannot_be_used_to_allow_a_non_parent_tool():
    mw = _mw(_policy({"helper": {}}, default="deny"), agents=(10, 20))
    with pytest.raises(ValueError, match="shared with other agents"):
        _rename([mw], old="helper", new="evil", parents=(10,))
    assert "evil" not in mw.config["tools"]
