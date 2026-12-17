"""Row -> spec snapshot (step_008): the admin-entered card URL must reach the spec."""

from __future__ import annotations

from models.a2a_connection import A2AConnection
from services.a2a_client.runtime_specs import (
    auth_from_config,
    build_snapshot,
    snapshot_info,
    snapshot_present,
    snapshot_raw,
    snapshot_remote_name,
    spec_from_connection,
    usability_of_row,
)
from services.a2a_client.types import AgentCardInfo, AuthScheme


def make_row(**kw):
    values = {
        "id": 7,
        "app_id": 3,
        "name": "Remote",
        "tool_name": "a2a_Remote",
        "card_url": "https://entered.example/.well-known/agent-card.json",
        "card_final_url": "https://redirected.example/card.json",
        "auth_config": {
            "scheme": "bearer",
            "token": "tok",
            "apply_to_card_fetch": True,
        },
        "card_snapshot": {
            "info": AgentCardInfo(name="R").to_dict(),
            "raw": {"name": "R"},
        },
        "rpc_url": "https://entered.example/rpc",
        "rpc_binding": "JSONRPC",
        "rpc_protocol_version": "1.0",
        "rpc_tenant": "",
        "selected_skill_ids": ["s1"],
        "description_override": None,
        "send_files_enabled": True,
        "card_fetched_at": "2026-01-01T00:00:00+00:00",
    }
    values.update(kw)
    return A2AConnection(**values)


def test_card_url_is_copied_and_distinct_from_final_url():
    spec = spec_from_connection(make_row())
    assert spec is not None
    assert spec.card_url == "https://entered.example/.well-known/agent-card.json"
    assert spec.card_final_url == "https://redirected.example/card.json"


def test_spec_copies_plain_values():
    spec = spec_from_connection(make_row())
    assert spec.connection_id == 7 and spec.app_id == 3
    assert (
        spec.auth.scheme == AuthScheme.BEARER
        and spec.auth.token == "tok"
        and spec.auth.apply_to_card_fetch
    )
    assert spec.selected_skill_ids == ("s1",)
    assert spec.send_files_enabled is True
    assert spec.raw_card == {"name": "R"}
    assert spec.card_info.name == "R"
    assert "tok" not in repr(spec)


def test_no_snapshot_gives_no_spec():
    assert spec_from_connection(make_row(card_snapshot=None)) is None
    assert spec_from_connection(make_row(card_snapshot={"raw": {}})) is None


def test_unknown_scheme_and_bad_api_key_location_fall_back_safely():
    assert (
        auth_from_config({"scheme": "oauth2", "token": "x"}).scheme == AuthScheme.NONE
    )
    assert auth_from_config(None).scheme == AuthScheme.NONE
    auth = auth_from_config(
        {"scheme": "api_key", "location": "cookie", "name": "k", "value": "v"}
    )
    assert auth.api_key_location == "header"


def test_snapshot_codec_round_trip_and_corrupt_input():
    info = AgentCardInfo(name="Remote")
    snap = build_snapshot(info, {"name": "Remote"})
    assert snapshot_info(snap) == info and snapshot_raw(snap) == {"name": "Remote"}
    assert snapshot_present(snap) and snapshot_remote_name(snap) == "Remote"
    for bad in (
        None,
        {},
        {"info": "corrupt"},
        {"info": ["x"]},
        {"info": {"interfaces": [{"bogus": 1}], "name": 5}},
        "text",
    ):
        assert snapshot_info(bad) is None or snapshot_info(bad).name != "Remote"
    for bad in (None, {}, {"info": "corrupt"}, "text"):
        assert snapshot_present(bad) is False and snapshot_remote_name(bad) == ""
        assert snapshot_raw(bad) == {}


def test_unreadable_info_gives_no_spec_and_not_usable():
    row = make_row(card_snapshot={"info": "corrupt", "raw": {}})
    assert spec_from_connection(row) is None
    assert usability_of_row(row) == (False, "NO_SNAPSHOT")


def test_usability_of_row_reasons():
    assert usability_of_row(make_row()) == (True, None)
    assert usability_of_row(make_row(rpc_url="")) == (False, "NO_SNAPSHOT")
    assert usability_of_row(make_row(rpc_binding="GRPC")) == (
        False,
        "NO_COMPATIBLE_BINDING",
    )
    assert usability_of_row(
        make_row(auth_config={"scheme": "bearer", "token": ""})
    ) == (False, "MISSING_CREDENTIALS")
    assert usability_of_row(make_row(card_fetched_at=None)) == (False, "NOT_VERIFIED")
