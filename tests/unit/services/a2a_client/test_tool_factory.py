"""build_a2a_tools gating/naming, specs_for_agent and the thin A2ARemoteAgentTool."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from services.a2a_client import tool_factory
from services.a2a_client.card_policy import usability_of_spec
from services.a2a_client.incoming_files import TurnReceiveBudget
from services.a2a_client.remote_call import A2ATurnContext, RemoteAgentCall
from services.a2a_client.runtime_specs import (
    build_snapshot,
    spec_from_connection,
    specs_for_agent,
    usability_of_row,
)
from services.a2a_client.tool_factory import build_a2a_tools
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    AuthScheme,
    ConnectionAuth,
)
from tools.a2a_remote_agent_tool import A2AToolInput, A2AToolInputWithFiles
from utils.a2a_client_config import get_a2a_client_config

CFG = replace(get_a2a_client_config(), enabled=True)


@pytest.fixture(autouse=True)
def _logs(caplog):
    for lg in (tool_factory.logger,):
        lg.addHandler(caplog.handler)
        lg.setLevel(logging.INFO)
    yield
    for lg in (tool_factory.logger,):
        lg.removeHandler(caplog.handler)


def spec(**kw) -> A2AConnectionSpec:
    base = {
        "connection_id": 11,
        "app_id": 1,
        "name": "Remote",
        "tool_name": "a2a_remote",
        "card_info": AgentCardInfo(name="Remote", description="Does remote things"),
        "rpc_url": "https://agent.example.com/rpc",
        "rpc_binding": "JSONRPC",
        "verified": True,
    }
    base.update(kw)
    return A2AConnectionSpec(**base)


def turn() -> A2ATurnContext:
    return A2ATurnContext(
        app_id=1,
        root_agent_id=7,
        conversation_id=3,
        continuity_enabled=True,
        receive_budget=TurnReceiveBudget(CFG),
    )


class FakeCall(RemoteAgentCall):
    def __init__(self):  # no collaborators needed
        self.calls = []

    async def run(self, spec, turn, message, files, **kw):
        self.calls.append((spec, turn, message, files, kw))
        return "remote said hi"


def build(specs, t=None, taken=None, cfg=CFG, call=None):
    fake = call or FakeCall()
    taken = set() if taken is None else taken
    tools = build_a2a_tools(
        specs, t or turn(), taken, call_factory=lambda: fake, cfg=cfg
    )
    return tools, taken, fake


def warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


# ---------------------------------------------------------------------- gating


def test_usable_spec_becomes_a_tool_and_claims_its_name():
    tools, taken, _ = build([spec()])
    assert [t.name for t in tools] == ["a2a_remote"] and taken == {"a2a_remote"}
    assert "untrusted" in tools[0].description


def test_unverified_spec_is_skipped_with_one_warning_per_turn_and_connection(caplog):
    t = turn()
    bad = spec(verified=False)
    assert build([bad], t)[0] == []
    assert build([bad], t)[0] == []
    msgs = [r.getMessage() for r in warnings(caplog)]
    assert (
        len(msgs) == 1
        and "connection_id=11" in msgs[0]
        and "not_verified" in msgs[0].lower()
    )


def test_missing_credentials_is_skipped():
    bad = spec(auth=ConnectionAuth(scheme=AuthScheme.BEARER, token=""))
    assert build([bad])[0] == []


def test_gate_includes_not_verified_which_plain_usability_misses():
    from services.a2a_client.card_policy import usability

    s = spec(verified=False)
    assert usability(s, verified=True)[0] is True  # the old, insufficient gate
    assert usability_of_spec(s) == (False, "NOT_VERIFIED")


def test_a_spec_built_without_the_verified_field_is_unusable():
    s = A2AConnectionSpec(
        connection_id=1,
        app_id=1,
        name="r",
        tool_name="a2a_r",
        card_info=AgentCardInfo(name="r"),
        rpc_url="https://agent.example.com/rpc",
        rpc_binding="JSONRPC",
    )
    assert s.verified is False and usability_of_spec(s)[0] is False
    assert build([s])[0] == []


def test_probe_specs_are_verified():
    s = A2AConnectionSpec.for_probe(
        name="r",
        card_info=AgentCardInfo(name="r"),
        raw_card={},
        rpc_url="https://agent.example.com/rpc",
        rpc_binding="JSONRPC",
    )
    assert s.verified is True


def test_kill_switch_off_returns_nothing_and_warns_once_per_connection(caplog):
    t = turn()
    cfg = replace(CFG, enabled=False)
    specs = [spec(), spec(connection_id=12, tool_name="a2a_other")]
    assert build(specs, t, cfg=cfg)[0] == [] and build(specs, t, cfg=cfg)[0] == []
    assert len(warnings(caplog)) == 2


def test_foreign_app_spec_fails_closed_with_one_warning(caplog):
    t = turn()
    assert build([spec(app_id=2)], t)[0] == []
    assert build([spec(app_id=2)], t)[0] == []
    msgs = [r.getMessage() for r in warnings(caplog)]
    assert len(msgs) == 1 and "foreign_app" in msgs[0]


# ----------------------------------------------------------------------- names


def test_name_collision_uses_the_connection_id_suffix_and_updates_taken():
    tools, taken, _ = build([spec()], taken={"a2a_remote"})
    assert tools[0].name == "a2a_remote_11" and {"a2a_remote", "a2a_remote_11"} <= taken


def test_two_connections_with_the_same_tool_name_get_distinct_names():
    tools, _, _ = build([spec(), spec(connection_id=12)])
    assert [t.name for t in tools] == ["a2a_remote", "a2a_remote_12"]


def test_a2a_tools_reserve_before_later_external_tools():
    # Contract for step_016: A2A names are claimed in ``taken`` first, so an external tool named like an A2A
    # tool is the one that collides afterwards.
    _, taken, _ = build([spec()], taken={"search"})
    assert "a2a_remote" in taken


# --------------------------------------------------------------------- schemas


def test_schema_follows_send_files_enabled():
    with_files, _, _ = build([spec(send_files_enabled=True)])
    without, _, _ = build([spec(send_files_enabled=False)])
    assert with_files[0].args_schema is A2AToolInputWithFiles
    assert without[0].args_schema is A2AToolInput


def test_tool_runs_through_the_call_with_its_own_name():
    tools, _, call = build([spec(send_files_enabled=True)])
    out = asyncio.run(tools[0].ainvoke({"message": "hi", "files": ["a.txt"]}))
    assert out == "remote said hi"
    _s, _t, message, files, kw = call.calls[0]
    assert (message, files, kw["tool_name"]) == ("hi", ["a.txt"], "a2a_remote")


def test_no_files_tool_rejects_a_files_argument_with_a_validation_message():
    tools, _, call = build([spec(send_files_enabled=False)])
    out = asyncio.run(tools[0].ainvoke({"message": "hi", "files": ["a.txt"]}))
    assert call.calls == []
    assert isinstance(out, str) and "unexpected argument" in out


def test_tool_is_async_only_and_hides_spec_and_call_from_serialization():
    tools, _, _ = build([spec()])
    with pytest.raises(NotImplementedError):
        tools[0]._run(message="x")
    dumped = tools[0].model_dump()
    assert not {"spec", "turn", "call"} & set(dumped)


# ----------------------------------------------------------------- specs_for_agent


def conn(**kw):
    info = AgentCardInfo(name="Remote")
    base = {
        "id": 11,
        "app_id": 1,
        "name": "Remote",
        "tool_name": "a2a_remote",
        "card_url": "https://card.example.com/.well-known/agent-card.json",
        "card_final_url": "https://card.example.com/final",
        "auth_config": {"scheme": "none"},
        "card_snapshot": build_snapshot(info, {"name": "Remote"}),
        "card_fetched_at": datetime.now(UTC),
        "rpc_url": "https://agent.example.com/rpc",
        "rpc_binding": "JSONRPC",
        "rpc_protocol_version": "1.0",
        "rpc_tenant": "",
        "selected_skill_ids": [],
        "description_override": None,
        "send_files_enabled": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def agent(*conns, app_id=1):
    return SimpleNamespace(
        app_id=app_id, a2a_associations=[SimpleNamespace(connection=c) for c in conns]
    )


def test_spec_copies_card_url_and_verified_flag():
    s = spec_from_connection(conn())
    assert (
        s.card_url == "https://card.example.com/.well-known/agent-card.json"
        and s.verified is True
    )
    assert spec_from_connection(conn(card_fetched_at=None)).verified is False


@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"card_fetched_at": None},
        {"auth_config": {"scheme": "bearer", "token": ""}},
        {"auth_config": {"scheme": "bearer", "token": "t"}},
        {"rpc_binding": "HTTP+JSON"},
        {"rpc_url": ""},
    ],
)
def test_spec_gate_equals_row_gate(kw):
    row = conn(**kw)
    assert usability_of_spec(spec_from_connection(row)) == usability_of_row(row)


def test_specs_for_agent_is_a_pure_mapping(caplog):
    good = conn()
    no_snap = conn(id=12, card_snapshot=None)
    foreign = conn(id=13, app_id=2)
    out = specs_for_agent(agent(good, no_snap, foreign))
    assert [s.connection_id for s in out] == [11, 13]  # no gating here, no logging
    assert all(isinstance(s, A2AConnectionSpec) for s in out)
    assert warnings(caplog) == []


def test_unverified_rows_flow_through_specs_for_agent_but_not_into_tools():
    out = specs_for_agent(agent(conn(card_fetched_at=None)))
    assert len(out) == 1 and build(out)[0] == []


# ---------------------------------------------------------- validation messages


@pytest.mark.parametrize(
    "payload, secret",
    [
        ({"message": "hi", "files": ["SECRETVAL"]}, "SECRETVAL"),
        ({"message": "hi", "SECRETKEY": 1}, "SECRETKEY"),
        ({"message": 5, "files": [3], "SECRETKEY": 1}, "SECRETKEY"),
    ],
)
def test_validation_messages_never_echo_values_or_invented_argument_names(
    payload, secret
):
    no_files, _, call = build([spec(send_files_enabled=False)])
    with_files, _, _ = build([spec(send_files_enabled=True)])
    tools = [no_files[0]] + (
        [] if payload.get("files") == ["SECRETVAL"] else [with_files[0]]
    )
    for tool in tools:
        out = asyncio.run(tool.ainvoke(payload))
        assert isinstance(out, str) and out.startswith("Invalid arguments")
        assert secret not in out
    assert call.calls == []


def test_unexpected_argument_wording():
    tools, _, _ = build([spec(send_files_enabled=False)])
    out = asyncio.run(tools[0].ainvoke({"message": "hi", "files": ["a"]}))
    assert "unexpected argument" in out


def test_validation_message_is_capped_at_five_errors():
    tools, _, _ = build([spec(send_files_enabled=False)])
    payload = {f"k{i}": 1 for i in range(10)}
    out = asyncio.run(tools[0].ainvoke(payload))
    assert out.count("unexpected argument") <= 5


def test_tool_factory_does_not_import_concrete_collaborators():
    import inspect

    src = inspect.getsource(tool_factory)
    for name in (
        "ContinuityStore",
        "PinnedHttpClientFactory",
        "A2ASdkAdapter",
        "FileManagementService",
    ):
        assert name not in src


def test_production_call_is_cached_per_config(monkeypatch):
    from services.a2a_client import factory

    factory.build_remote_agent_call.cache_clear()
    monkeypatch.setattr(factory, "_adapter", lambda cfg: object())
    monkeypatch.setattr(factory, "ContinuityStore", lambda: object())
    monkeypatch.setattr(factory, "OutgoingFileResolver", lambda fms, cfg: object())
    import services.file_management_service as fms

    monkeypatch.setattr(fms, "FileManagementService", lambda: object())
    other = replace(CFG, max_hops=CFG.max_hops + 1)
    a = factory.build_remote_agent_call(CFG)
    assert factory.build_remote_agent_call(CFG) is a
    assert factory.build_remote_agent_call(other) is not a
    factory.build_remote_agent_call.cache_clear()
