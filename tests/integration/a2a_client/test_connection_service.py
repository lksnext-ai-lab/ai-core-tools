"""A2AConnectionService against the real test DB with a fake discovery / adapter (step_008)."""

from __future__ import annotations

import asyncio

import pytest
from models.a2a_connection import A2AConnection
from repositories.a2a_connection_repository import A2AConnectionRepository
from schemas.a2a_connection_schemas import (
    A2AConnectionCreate,
    A2AConnectionUpdate,
    DiscoverRequest,
)
from services.a2a_client import connection_service as service_module
from services.a2a_client.connection_service import A2AConnectionService
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode
from services.a2a_client.types import ProbeResult
from sqlalchemy import select
from utils.error_handlers import NotFoundError, ValidationError

from tests.factories import AgentFactory, AppFactory, configure_factories

from ._support import (
    CARD_URL,
    OAUTH_ONLY,
    RPC,
    FakeAdapter,
    FakeDiscovery,
    card_json,
    make_cfg,
)

pytestmark = pytest.mark.integration

OTHER_RPC = "https://rpc.other.example/rpc"


@pytest.fixture(autouse=True)
def _committed_fixtures(db, fake_app):
    """The service ends read transactions with rollback before a network wait: persist the fixtures first."""
    db.commit()


@pytest.fixture
def discovery():
    return FakeDiscovery()


@pytest.fixture
def adapter():
    return FakeAdapter()


@pytest.fixture
def svc(db, discovery, adapter):
    return A2AConnectionService(db, discovery, adapter, make_cfg(enabled=True))


@pytest.fixture
def log_lines(caplog):
    service_module.logger.addHandler(caplog.handler)
    caplog.set_level("DEBUG")
    yield caplog
    service_module.logger.removeHandler(caplog.handler)


def create_data(**kw):
    values = {"name": "Remote", "card_url": CARD_URL}
    values.update(kw)
    return A2AConnectionCreate(**values)


def row_of(db, app_id, cid) -> A2AConnection:
    db.expire_all()
    return db.execute(
        select(A2AConnection).where(
            A2AConnection.id == cid, A2AConnection.app_id == app_id
        )
    ).scalar_one()


# ------------------------------------------------------------------ create / read


async def test_create_persists_snapshot_and_pinned_interface(db, fake_app, svc):
    detail = await svc.create(
        fake_app.app_id,
        create_data(selected_skill_ids=["s1"], description_override="custom"),
    )
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.tool_name == "a2a_Remote"
    assert (
        row.rpc_url == RPC
        and row.rpc_binding == "JSONRPC"
        and row.rpc_protocol_version == "1.0"
    )
    assert (
        row.card_snapshot["info"]["name"] == "Remote Agent" and row.card_snapshot["raw"]
    )
    assert row.card_fetched_at is not None
    assert row.last_verification_status == "ok" and row.last_verified_at is not None
    assert row.selected_skill_ids == ["s1"]
    assert (
        detail.usable
        and detail.remote_name == "Remote Agent"
        and detail.rpc_origin_differs is False
    )
    assert detail.preview["skills"][0]["id"] == "s1"


async def test_card_url_persisted_is_the_entered_one_never_the_final_url(
    db, fake_app, discovery, svc
):
    discovery.final_url = "https://redirected.example/other/card.json"
    detail = await svc.create(fake_app.app_id, create_data())
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.card_url == f"{CARD_URL}/.well-known/agent-card.json"
    assert row.card_final_url == "https://redirected.example/other/card.json"


async def test_final_url_query_is_stripped_before_storing(db, fake_app, discovery, svc):
    discovery.final_url = f"{CARD_URL}/card.json?key=SECRETKEY"
    detail = await svc.create(fake_app.app_id, create_data())
    row = row_of(db, fake_app.app_id, detail.id)
    assert "SECRETKEY" not in row.card_final_url and "SECRETKEY" not in str(
        row.card_snapshot
    )


async def test_unusable_card_raises_its_code_and_saves_nothing(
    db, fake_app, discovery, svc
):
    discovery.card = card_json(binding="GRPC")
    with pytest.raises(A2AClientAppError) as exc:
        await svc.create(fake_app.app_id, create_data())
    assert exc.value.code == A2AErrorCode.A2A_NO_COMPATIBLE_BINDING
    assert svc.list(fake_app.app_id) == []


async def test_discovery_error_propagates_and_saves_nothing(fake_app, discovery, svc):
    discovery.exc = A2AClientAppError(A2AErrorCode.A2A_UNREACHABLE)
    with pytest.raises(A2AClientAppError) as exc:
        await svc.create(fake_app.app_id, create_data())
    assert exc.value.code == A2AErrorCode.A2A_UNREACHABLE
    assert svc.list(fake_app.app_id) == []


async def test_unknown_selected_skill_rejected(fake_app, svc):
    with pytest.raises(ValidationError):
        await svc.create(fake_app.app_id, create_data(selected_skill_ids=["nope"]))
    assert svc.list(fake_app.app_id) == []


async def test_oauth_only_warning_is_reported_on_create_and_get(
    fake_app, discovery, svc
):
    discovery.card = card_json(**OAUTH_ONLY)
    detail = await svc.create(fake_app.app_id, create_data())
    assert detail.usable is True
    assert "AUTH_UNSUPPORTED_SCHEME" in detail.warnings
    assert "AUTH_UNSUPPORTED_SCHEME" in svc.get(fake_app.app_id, detail.id).warnings


async def test_list_item_fields(fake_app, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    [item] = svc.list(fake_app.app_id)
    assert (item.id, item.name, item.tool_name, item.remote_name) == (
        detail.id,
        "Remote",
        "a2a_Remote",
        "Remote Agent",
    )
    assert item.usable and item.unusable_reason is None and item.used_by_count == 0
    assert item.send_files_enabled is False
    assert item.card_url == f"{CARD_URL}/.well-known/agent-card.json"


async def test_discover_previews_without_saving(fake_app, svc):
    resp = await svc.discover(fake_app.app_id, DiscoverRequest(card_url=CARD_URL))
    assert (
        resp.usable
        and resp.preview["name"] == "Remote Agent"
        and resp.rpc_origin == "https://agents.example:443"
    )
    assert svc.list(fake_app.app_id) == []


# ---------------------------------------------------------------- RPC origin trust


async def test_cross_origin_rpc_requires_confirmation(fake_app, discovery, svc):
    discovery.card = card_json(rpc=OTHER_RPC)
    with pytest.raises(A2AClientAppError) as exc:
        await svc.create(fake_app.app_id, create_data())
    assert exc.value.code == A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED
    assert exc.value.status_code == 422
    with pytest.raises(
        A2AClientAppError
    ):  # a confirmation for another origin does not count
        await svc.create(
            fake_app.app_id, create_data(confirmed_rpc_origin="https://evil.example")
        )
    assert svc.list(fake_app.app_id) == []

    detail = await svc.create(
        fake_app.app_id,
        create_data(confirmed_rpc_origin="https://rpc.other.example:443"),
    )
    assert detail.rpc_origin_differs is True
    assert (
        discovery.calls[-1][2] == "https://rpc.other.example:443"
    )  # discovery saw the confirmation


async def test_discover_reports_rpc_origin_for_the_confirmation_step(
    fake_app, discovery, svc
):
    discovery.card = card_json(rpc=OTHER_RPC)
    resp = await svc.discover(fake_app.app_id, DiscoverRequest(card_url=CARD_URL))
    assert (
        resp.rpc_origin_differs is True
        and resp.rpc_origin == "https://rpc.other.example:443"
    )


async def test_rpc_url_is_redacted_in_responses(fake_app, discovery, svc):
    discovery.card = card_json(rpc=f"{RPC}?token=LEAKY")
    detail = await svc.create(fake_app.app_id, create_data())
    assert "LEAKY" not in detail.model_dump_json()
    assert "LEAKY" not in svc.get(fake_app.app_id, detail.id).model_dump_json()


# ------------------------------------------------------------------- auth masking


AUTH_CASES = [
    ({"scheme": "none"}, None),
    (
        {
            "scheme": "api_key",
            "location": "header",
            "name": "X-Key",
            "value": "RAWSECRET-api-1234",
        },
        "****1234",
    ),
    (
        {
            "scheme": "api_key",
            "location": "query",
            "name": "key",
            "value": "RAWSECRET-qry-9876",
        },
        "****9876",
    ),
    ({"scheme": "bearer", "token": "RAWSECRET-bearer-4321"}, "****4321"),
    (
        {"scheme": "basic", "username": "bob", "password": "RAWSECRET-pw-hunter2"},
        "****",
    ),
]


@pytest.mark.parametrize(("auth", "masked"), AUTH_CASES)
async def test_each_scheme_is_masked_on_read_and_raw_secret_never_dumped(
    db, fake_app, svc, auth, masked
):
    detail = await svc.create(fake_app.app_id, create_data(auth=auth))
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.auth_config["scheme"] == auth["scheme"]
    dumps = [
        detail.model_dump_json(),
        svc.get(fake_app.app_id, detail.id).model_dump_json(),
        *(i.model_dump_json() for i in svc.list(fake_app.app_id)),
    ]
    assert all("RAWSECRET" not in d for d in dumps)
    if masked:
        secret_field = {"api_key": "value", "bearer": "token", "basic": "password"}[
            auth["scheme"]
        ]
        assert getattr(detail.auth, secret_field) == masked


async def test_masked_value_keeps_and_empty_clears_and_other_replaces(
    db, fake_app, svc
):
    detail = await svc.create(
        fake_app.app_id,
        create_data(auth={"scheme": "bearer", "token": "tok-original-1234"}),
    )
    cid = detail.id

    out = await svc.update(
        fake_app.app_id,
        cid,
        A2AConnectionUpdate(auth={"scheme": "bearer", "token": detail.auth.token}),
    )
    assert row_of(db, fake_app.app_id, cid).auth_config["token"] == "tok-original-1234"
    assert out.auth.token == "****1234"

    await svc.update(
        fake_app.app_id, cid, A2AConnectionUpdate(auth={"scheme": "bearer"})
    )  # omitted = keep
    assert row_of(db, fake_app.app_id, cid).auth_config["token"] == "tok-original-1234"

    await svc.update(
        fake_app.app_id,
        cid,
        A2AConnectionUpdate(auth={"scheme": "bearer", "token": "tok-new-5678"}),
    )
    assert row_of(db, fake_app.app_id, cid).auth_config["token"] == "tok-new-5678"

    out = await svc.update(
        fake_app.app_id,
        cid,
        A2AConnectionUpdate(auth={"scheme": "bearer", "token": ""}),
    )
    assert row_of(db, fake_app.app_id, cid).auth_config["token"] == ""
    assert (
        out.auth.token == ""
        and out.usable is False
        and out.unusable_reason == "MISSING_CREDENTIALS"
    )


async def test_scheme_change_drops_old_secrets_in_storage(db, fake_app, svc):
    detail = await svc.create(
        fake_app.app_id,
        create_data(auth={"scheme": "bearer", "token": "tok-original-1234"}),
    )
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(
            auth={"scheme": "basic", "username": "u", "password": "pw"}
        ),
    )
    stored = row_of(db, fake_app.app_id, detail.id).auth_config
    assert (
        stored["scheme"] == "basic"
        and "token" not in stored
        and "tok-original" not in str(stored)
    )


async def test_create_with_masked_placeholder_is_rejected(fake_app, svc):
    with pytest.raises(ValidationError):
        await svc.create(
            fake_app.app_id, create_data(auth={"scheme": "bearer", "token": "****1234"})
        )
    assert svc.list(fake_app.app_id) == []


# ----------------------------------------------------------------------- update


async def test_update_without_url_change_makes_no_network_call_and_does_not_touch_verification(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    before = row_of(db, fake_app.app_id, detail.id)
    verified_at, fetched = before.last_verified_at, before.card_fetched_at
    discovery.calls.clear()

    out = await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(
            card_url=CARD_URL,
            description_override="d2",
            send_files_enabled=True,
            selected_skill_ids=["s2"],
        ),
    )
    assert discovery.calls == []
    row = row_of(db, fake_app.app_id, detail.id)
    assert (row.last_verified_at, row.card_fetched_at) == (verified_at, fetched)
    assert (
        out.description_override == "d2"
        and out.send_files_enabled is True
        and out.selected_skill_ids == ["s2"]
    )


async def test_update_clears_description_with_explicit_null_only(fake_app, svc):
    detail = await svc.create(
        fake_app.app_id, create_data(description_override="keep me")
    )
    assert (
        await svc.update(
            fake_app.app_id, detail.id, A2AConnectionUpdate(send_files_enabled=True)
        )
    ).description_override == "keep me"
    assert (
        await svc.update(
            fake_app.app_id, detail.id, A2AConnectionUpdate(description_override=None)
        )
    ).description_override is None


async def test_rename_recomputes_tool_name_and_detects_conflicts(db, fake_app, svc):
    a = await svc.create(fake_app.app_id, create_data(name="Alpha Bot"))
    b = await svc.create(fake_app.app_id, create_data(name="Beta"))
    renamed = await svc.update(
        fake_app.app_id, a.id, A2AConnectionUpdate(name="Gamma Bot")
    )
    assert renamed.tool_name == "a2a_Gamma_Bot"

    with pytest.raises(A2AClientAppError) as exc:  # same name
        await svc.update(fake_app.app_id, b.id, A2AConnectionUpdate(name="Gamma Bot"))
    assert (
        exc.value.code == A2AErrorCode.A2A_NAME_CONFLICT
        and exc.value.status_code == 409
    )
    with pytest.raises(
        A2AClientAppError
    ) as exc:  # different name, same sanitized tool name
        await svc.update(fake_app.app_id, b.id, A2AConnectionUpdate(name="Gamma_Bot"))
    assert exc.value.code == A2AErrorCode.A2A_NAME_CONFLICT
    assert row_of(db, fake_app.app_id, b.id).name == "Beta"


async def test_create_conflicts_on_name_and_on_sanitized_tool_name(fake_app, svc):
    await svc.create(fake_app.app_id, create_data(name="Weather Bot"))
    for name in ("Weather Bot", "Weather_Bot", "Weather!Bot"):
        with pytest.raises(A2AClientAppError) as exc:
            await svc.create(fake_app.app_id, create_data(name=name))
        assert exc.value.code == A2AErrorCode.A2A_NAME_CONFLICT


async def test_same_name_in_another_app_is_allowed(db, fake_app, svc):
    configure_factories(db)
    other = AppFactory()
    db.commit()
    await svc.create(fake_app.app_id, create_data())
    await svc.create(other.app_id, create_data())


async def test_card_url_change_rediscovers_and_replaces_snapshot(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data(selected_skill_ids=["s1"]))
    discovery.card = card_json(rpc="https://new.example/rpc", skills=("s1", "s3"))
    discovery.calls.clear()
    out = await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(card_url="https://new.example", confirmed_rpc_origin=None),
    )
    assert [c[0] for c in discovery.calls] == ["discover"]
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.card_url == "https://new.example/.well-known/agent-card.json"
    assert row.rpc_url == "https://new.example/rpc"
    assert {s["id"] for s in row.card_snapshot["info"]["skills"]} == {"s1", "s3"}
    assert out.card_url.startswith("https://new.example")


async def test_card_url_change_failure_leaves_the_row_untouched(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.exc = A2AClientAppError(A2AErrorCode.A2A_UNREACHABLE)
    with pytest.raises(A2AClientAppError):
        await svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(
                card_url=f"{CARD_URL}/v2", name="Renamed", send_files_enabled=True
            ),
        )
    row = row_of(db, fake_app.app_id, detail.id)
    assert (
        row.name == "Remote"
        and row.send_files_enabled is False
        and row.card_url.startswith(CARD_URL)
    )


async def test_card_url_change_to_unconfirmed_cross_origin_rpc_fails(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.card = card_json(rpc=OTHER_RPC)
    with pytest.raises(A2AClientAppError) as exc:
        await svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(card_url=f"{CARD_URL}/v2"),
        )
    assert exc.value.code == A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED
    assert row_of(db, fake_app.app_id, detail.id).rpc_url == RPC


# ------------------------------------------------------------------ tenant isolation


async def test_other_apps_connection_is_not_found_everywhere(db, fake_app, svc):
    configure_factories(db)
    other = AppFactory()
    db.commit()
    detail = await svc.create(other.app_id, create_data())
    mine = fake_app.app_id
    with pytest.raises(NotFoundError):
        svc.get(mine, detail.id)
    with pytest.raises(NotFoundError):
        svc.usage(mine, detail.id)
    with pytest.raises(NotFoundError):
        svc.delete(mine, detail.id)
    for call in (
        svc.update(mine, detail.id, A2AConnectionUpdate(name="x")),
        svc.test(mine, detail.id),
        svc.refresh(mine, detail.id),
    ):
        with pytest.raises(NotFoundError):
            await call
    assert svc.list(mine) == []
    assert svc.get(other.app_id, detail.id).name == "Remote"  # untouched


# ------------------------------------------------------------------- test / refresh


async def test_test_success_writes_status_columns(db, fake_app, adapter, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    row = row_of(db, fake_app.app_id, detail.id)
    row.last_verification_status, row.last_verification_error, row.last_verified_at = (
        "error",
        "A2A_TIMEOUT",
        None,
    )
    db.commit()

    resp = await svc.test(fake_app.app_id, detail.id)
    assert resp.status == "ok" and resp.error_code is None
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.last_verification_status == "ok" and row.last_verification_error is None
    assert row.last_verified_at == resp.checked_at
    assert (
        adapter.specs
        and adapter.specs[0].rpc_url == RPC
        and adapter.specs[0].card_url.startswith(CARD_URL)
    )


async def test_test_failure_records_only_the_code(db, fake_app, adapter, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    adapter.result = ProbeResult(ok=False, error_code=A2AErrorCode.A2A_AUTH_FAILED)
    resp = await svc.test(fake_app.app_id, detail.id)
    assert (resp.status, resp.error_code) == ("error", "A2A_AUTH_FAILED")
    row = row_of(db, fake_app.app_id, detail.id)
    assert (row.last_verification_status, row.last_verification_error) == (
        "error",
        "A2A_AUTH_FAILED",
    )


async def test_test_records_card_fetch_failure_without_raising(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.exc = A2AClientAppError(A2AErrorCode.A2A_UNREACHABLE)
    resp = await svc.test(fake_app.app_id, detail.id)
    assert resp.error_code == "A2A_UNREACHABLE"
    assert (
        row_of(db, fake_app.app_id, detail.id).last_verification_error
        == "A2A_UNREACHABLE"
    )


async def test_test_with_missing_credentials_makes_no_network_call(
    db, fake_app, discovery, adapter, svc
):
    detail = await svc.create(
        fake_app.app_id, create_data(auth={"scheme": "bearer", "token": "t"})
    )
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(auth={"scheme": "bearer", "token": ""}),
    )
    discovery.calls.clear()
    resp = await svc.test(fake_app.app_id, detail.id)
    assert resp.status == "error" and discovery.calls == [] and adapter.specs == []


async def test_refresh_persists_snapshot_and_reports_diff_without_dropping_selected_skills(
    db, fake_app, discovery, svc
):
    detail = await svc.create(
        fake_app.app_id, create_data(selected_skill_ids=["s1", "s2"])
    )
    discovery.card = card_json(skills=("s1", "s3"))
    discovery.calls.clear()

    resp = await svc.refresh(fake_app.app_id, detail.id)
    assert [c[0] for c in discovery.calls] == [
        "refresh"
    ]  # the service never re-diffs, discovery owns it
    assert resp.diff.removed_selected_skills == ["s2"] and resp.diff.has_changes
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.selected_skill_ids == ["s1", "s2"]  # kept, reported
    assert {s["id"] for s in row.card_snapshot["info"]["skills"]} == {"s1", "s3"}
    assert row.last_verification_status == "ok"
    assert resp.detail.selected_skill_ids == ["s1", "s2"]


async def test_refresh_never_repins_a_new_rpc_origin_and_keeps_the_old_snapshot(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    before = row_of(db, fake_app.app_id, detail.id).card_snapshot
    discovery.card = card_json(rpc=OTHER_RPC, skills=("s1", "s9"))

    resp = await svc.refresh(fake_app.app_id, detail.id)
    assert resp.diff.rpc_url_changed and resp.diff.rpc_origin_now_differs
    assert resp.detail.last_verification_status == "error"
    assert resp.detail.last_verification_error == "A2A_RPC_ORIGIN_NOT_CONFIRMED"
    row = row_of(db, fake_app.app_id, detail.id)
    assert (
        row.rpc_url == RPC and row.card_snapshot == before
    )  # nothing re-pinned, snapshot unchanged
    assert (row.last_verification_status, row.last_verification_error) == (
        "error",
        "A2A_RPC_ORIGIN_NOT_CONFIRMED",
    )


async def test_refresh_repins_a_path_change_inside_the_same_origin(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.card = card_json(rpc="https://agents.example/v2/rpc")
    resp = await svc.refresh(fake_app.app_id, detail.id)
    assert resp.diff.rpc_url_changed and not resp.diff.rpc_origin_now_differs
    assert (
        row_of(db, fake_app.app_id, detail.id).rpc_url
        == "https://agents.example/v2/rpc"
    )


async def test_refresh_failure_records_error_and_keeps_snapshot(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.exc = A2AClientAppError(A2AErrorCode.A2A_CARD_TOO_LARGE)
    with pytest.raises(A2AClientAppError):
        await svc.refresh(fake_app.app_id, detail.id)
    row = row_of(db, fake_app.app_id, detail.id)
    assert (row.last_verification_status, row.last_verification_error) == (
        "error",
        "A2A_CARD_TOO_LARGE",
    )
    assert row.card_snapshot["info"]["name"] == "Remote Agent" and row.rpc_url == RPC


async def test_refresh_to_an_unusable_card_keeps_the_working_snapshot(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.card = card_json(binding="GRPC")
    with pytest.raises(A2AClientAppError) as exc:
        await svc.refresh(fake_app.app_id, detail.id)
    assert exc.value.code == A2AErrorCode.A2A_NO_COMPATIBLE_BINDING
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.rpc_url == RPC and row.last_verification_status == "error"


# ------------------------------------------------------------------- kill switch


async def test_kill_switch_blocks_network_actions_but_not_local_ones(
    db, fake_app, discovery, adapter
):
    enabled = A2AConnectionService(db, discovery, adapter, make_cfg(enabled=True))
    detail = await enabled.create(fake_app.app_id, create_data())
    off = A2AConnectionService(db, discovery, adapter, make_cfg(enabled=False))
    discovery.calls.clear()

    for call in (
        off.create(fake_app.app_id, create_data(name="Other")),
        off.test(fake_app.app_id, detail.id),
        off.refresh(fake_app.app_id, detail.id),
        off.discover(fake_app.app_id, DiscoverRequest(card_url=CARD_URL)),
        off.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(card_url=f"{CARD_URL}/v2"),
        ),
    ):
        with pytest.raises(A2AClientAppError) as exc:
            await call
        assert (
            exc.value.code == A2AErrorCode.A2A_CLIENT_DISABLED
            and exc.value.status_code == 503
        )
    assert discovery.calls == []

    assert len(off.list(fake_app.app_id)) == 1
    assert off.get(fake_app.app_id, detail.id).name == "Remote"
    updated = await off.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(name="Renamed", send_files_enabled=True),
    )
    assert updated.name == "Renamed"
    off.delete(fake_app.app_id, detail.id)
    assert off.list(fake_app.app_id) == []


# ---------------------------------------------------------------- usage / delete


async def test_usage_and_used_by_count_exclude_internal_chat_agents(db, fake_app, svc):
    configure_factories(db)
    detail = await svc.create(fake_app.app_id, create_data())
    standard = AgentFactory(app=fake_app, name="Standard")
    internal = AgentFactory(app=fake_app, name="Hidden chat", kind="internal_chat")
    for agent in (standard, internal):
        svc.link_to_agent(agent.agent_id, [detail.id])

    usage = svc.usage(fake_app.app_id, detail.id)
    assert usage.count == 1 and [a.name for a in usage.agents] == ["Standard"]
    assert svc.list(fake_app.app_id)[0].used_by_count == 1


async def test_delete_removes_links_and_context_rows_and_keeps_the_agent(
    db, fake_app, svc
):
    from models.a2a_connection import A2AConnectionContext, AgentA2AConnection
    from models.agent import Agent
    from models.conversation import Conversation
    from repositories.a2a_connection_context_repository import (
        A2AConnectionContextRepository,
    )

    configure_factories(db)
    detail = await svc.create(fake_app.app_id, create_data())
    agent = AgentFactory(app=fake_app)
    conv = Conversation(agent_id=agent.agent_id, session_id="sess-delete")
    db.add(conv)
    db.commit()
    svc.link_to_agent(agent.agent_id, [detail.id])
    assert A2AConnectionContextRepository.upsert(
        db, agent.agent_id, conv.conversation_id, detail.id, "ctx-1"
    )
    db.commit()

    svc.delete(fake_app.app_id, detail.id)
    db.expire_all()
    assert db.execute(select(AgentA2AConnection)).scalars().all() == []
    assert db.execute(select(A2AConnectionContext)).scalars().all() == []
    assert (
        db.get(Agent, agent.agent_id) is not None
        and db.get(Conversation, conv.conversation_id) is not None
    )


# ------------------------------------------------------------------------ logging


async def test_admin_log_lines_carry_action_and_outcome_but_no_url_or_secret(
    fake_app, discovery, svc, log_lines
):
    detail = await svc.create(
        fake_app.app_id,
        create_data(auth={"scheme": "bearer", "token": "RAWSECRET-log"}),
    )
    discovery.exc = A2AClientAppError(A2AErrorCode.A2A_UNREACHABLE)
    await svc.test(fake_app.app_id, detail.id)
    with pytest.raises(A2AClientAppError):
        await svc.refresh(fake_app.app_id, detail.id)

    text = "\n".join(r.getMessage() for r in log_lines.records)
    assert "a2a.client.admin action=create outcome=ok" in text
    assert "a2a.client.admin action=test outcome=A2A_UNREACHABLE" in text
    assert "a2a.client.admin action=refresh outcome=A2A_UNREACHABLE" in text
    assert (
        "agents.example" not in text and "RAWSECRET" not in text and "http" not in text
    )


# ============================================================ review round 1 additions


@pytest.fixture
def second_service(db, adapter):
    """A second service on its own session over the same connection: 'someone else' writing meanwhile."""
    from sqlalchemy.orm import Session

    other = Session(bind=db.connection(), join_transaction_mode="create_savepoint")
    yield A2AConnectionService(other, FakeDiscovery(), adapter, make_cfg(enabled=True))
    other.close()


def gate(discovery):
    """Make ``discovery`` block in its network call until ``opened`` is set; ``entered`` fires on arrival."""
    entered, opened = asyncio.Event(), asyncio.Event()

    async def before(_name):
        entered.set()
        await opened.wait()

    discovery.before = before
    return entered, opened


# ------------------------------------------------- no stale write after the wait


async def test_update_after_wait_fails_409_when_someone_else_changed_the_row(
    db, fake_app, discovery, svc, second_service
):
    detail = await svc.create(fake_app.app_id, create_data())
    entered, opened = gate(discovery)
    task = asyncio.create_task(
        svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(card_url=f"{CARD_URL}/v2", name="Mine"),
        )
    )
    await entered.wait()
    await second_service.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(send_files_enabled=True)
    )
    opened.set()
    with pytest.raises(A2AClientAppError) as exc:
        await task
    assert (
        exc.value.code == A2AErrorCode.A2A_CONNECTION_CHANGED
        and exc.value.status_code == 409
    )
    row = row_of(db, fake_app.app_id, detail.id)
    assert (
        row.send_files_enabled is True
        and row.name == "Remote"
        and row.card_url.startswith(CARD_URL)
    )


async def test_refresh_after_wait_fails_409_and_keeps_the_other_writers_change(
    db, fake_app, discovery, svc, second_service
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.card = card_json(skills=("s1", "s3"))
    entered, opened = gate(discovery)
    task = asyncio.create_task(svc.refresh(fake_app.app_id, detail.id))
    await entered.wait()
    await second_service.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(description_override="theirs")
    )
    opened.set()
    with pytest.raises(A2AClientAppError) as exc:
        await task
    assert exc.value.code == A2AErrorCode.A2A_CONNECTION_CHANGED
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.description_override == "theirs"
    assert {s["id"] for s in row.card_snapshot["info"]["skills"]} == {
        "s1",
        "s2",
    }  # stale refresh not applied


async def test_test_result_is_returned_but_not_persisted_when_the_row_changed(
    db, fake_app, discovery, svc, second_service
):
    detail = await svc.create(fake_app.app_id, create_data())
    entered, opened = gate(discovery)
    discovery.exc = A2AClientAppError(A2AErrorCode.A2A_UNREACHABLE)
    task = asyncio.create_task(svc.test(fake_app.app_id, detail.id))
    await entered.wait()
    await second_service.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(send_files_enabled=True)
    )
    opened.set()
    resp = await task
    assert resp.error_code == "A2A_UNREACHABLE"
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.last_verification_status == "ok" and row.send_files_enabled is True


async def test_update_on_a_row_deleted_during_the_wait_is_not_found(
    fake_app, discovery, svc, second_service
):
    detail = await svc.create(fake_app.app_id, create_data())
    entered, opened = gate(discovery)
    task = asyncio.create_task(
        svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(card_url=f"{CARD_URL}/v2"),
        )
    )
    await entered.wait()
    second_service.delete(fake_app.app_id, detail.id)
    opened.set()
    with pytest.raises(NotFoundError):
        await task


async def test_refresh_and_test_on_a_row_deleted_during_the_wait(
    fake_app, discovery, svc, second_service
):
    detail = await svc.create(fake_app.app_id, create_data())
    entered, opened = gate(discovery)
    refresh = asyncio.create_task(svc.refresh(fake_app.app_id, detail.id))
    await entered.wait()
    second_service.delete(fake_app.app_id, detail.id)
    opened.set()
    with pytest.raises(NotFoundError):  # gone, not merely changed
        await refresh
    svc.db.commit()  # end the open transaction (the two test sessions share one connection)

    detail = await svc.create(fake_app.app_id, create_data())
    entered, opened = gate(discovery)
    test = asyncio.create_task(svc.test(fake_app.app_id, detail.id))
    await entered.wait()
    second_service.delete(fake_app.app_id, detail.id)
    opened.set()
    assert (await test).status == "ok"  # result returned, not persisted, no error


# ------------------------------------------ transaction released before the wait


async def test_no_transaction_is_held_during_any_network_wait(
    db, fake_app, discovery, svc
):
    seen: list[tuple[str, bool]] = []

    async def before(name):
        seen.append((name, db.in_transaction()))

    discovery.before = before
    detail = await svc.create(fake_app.app_id, create_data())
    await svc.discover(fake_app.app_id, DiscoverRequest(card_url=CARD_URL))
    await svc.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(card_url=f"{CARD_URL}/v2")
    )
    await svc.test(fake_app.app_id, detail.id)
    await svc.refresh(fake_app.app_id, detail.id)
    assert [n for n, _ in seen] == [
        "discover",
        "discover",
        "discover",
        "refresh",
        "refresh",
    ]
    assert not any(in_tx for _, in_tx in seen)


async def test_the_pool_connection_is_returned_before_the_wait(
    test_engine, discovery, adapter
):
    """A real engine session: while discovery waits, no pooled connection is checked out. The App does not
    exist, so the final insert fails with an FK violation, mapped to NotFound (nothing is committed)."""
    from sqlalchemy.orm import Session

    checked_out: list[int] = []
    baseline = test_engine.pool.checkedout()

    async def before(_name):
        checked_out.append(test_engine.pool.checkedout() - baseline)

    discovery.before = before
    session = Session(test_engine)
    try:
        svc = A2AConnectionService(session, discovery, adapter, make_cfg(enabled=True))
        with pytest.raises(NotFoundError):
            await svc.create(2_000_000_000, create_data())
    finally:
        session.close()
    assert checked_out == [0]


async def test_release_refuses_pending_changes(db, fake_app, svc):
    db.add(
        A2AConnection(
            app_id=fake_app.app_id,
            name="pending",
            tool_name="a2a_pending",
            card_url="https://x.example",
        )
    )
    with pytest.raises(RuntimeError):
        svc._release_transaction()
    db.rollback()


# ------------------------------------------------------- credential retargeting


async def make_with_secret(svc, app_id, **kw):
    return await svc.create(
        app_id,
        create_data(auth={"scheme": "bearer", "token": "tok-original-1234"}, **kw),
    )


async def test_card_origin_change_refuses_to_carry_the_stored_secret(
    db, fake_app, discovery, svc
):
    detail = await make_with_secret(svc, fake_app.app_id)
    discovery.card = card_json(rpc="https://new.example/rpc")
    discovery.calls.clear()
    for auth in (
        None,
        {"scheme": "bearer"},
        {"scheme": "bearer", "token": detail.auth.token},
        {"scheme": "bearer", "token": ""},
    ):
        data = A2AConnectionUpdate(
            card_url="https://new.example", **({} if auth is None else {"auth": auth})
        )
        with pytest.raises(ValidationError):
            await svc.update(fake_app.app_id, detail.id, data)
    assert discovery.calls == []  # refused before any credential could be sent
    assert row_of(db, fake_app.app_id, detail.id).card_url.startswith(CARD_URL)

    out = await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(
            card_url="https://new.example",
            auth={"scheme": "bearer", "token": "brand-new-token-1"},
        ),
    )
    assert (
        row_of(db, fake_app.app_id, detail.id).auth_config["token"]
        == "brand-new-token-1"
    )
    assert out.rpc_url == "https://new.example/rpc"


async def test_same_origin_card_path_change_keeps_the_stored_secret(
    db, fake_app, discovery, svc
):
    detail = await make_with_secret(svc, fake_app.app_id)
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(card_url=f"{CARD_URL}/other/card.json"),
    )
    assert (
        row_of(db, fake_app.app_id, detail.id).auth_config["token"]
        == "tok-original-1234"
    )


async def test_confirming_a_different_rpc_origin_requires_the_secret_again(
    db, fake_app, discovery, svc
):
    detail = await make_with_secret(svc, fake_app.app_id)
    discovery.card = card_json(rpc=OTHER_RPC)
    with pytest.raises(ValidationError):
        await svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(
                card_url=f"{CARD_URL}/v2",
                confirmed_rpc_origin="https://rpc.other.example:443",
            ),
        )
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(
            card_url=f"{CARD_URL}/v2",
            confirmed_rpc_origin="https://rpc.other.example:443",
            auth={"scheme": "bearer", "token": "brand-new-token-1"},
        ),
    )
    row = row_of(db, fake_app.app_id, detail.id)
    assert row.rpc_url == OTHER_RPC and row.auth_config["token"] == "brand-new-token-1"


async def test_rpc_origin_moving_to_the_card_origin_also_needs_the_secret_again(
    db, fake_app, discovery, svc
):
    discovery.card = card_json(rpc=OTHER_RPC)
    detail = await svc.create(
        fake_app.app_id,
        create_data(
            auth={"scheme": "bearer", "token": "tok-original-1234"},
            confirmed_rpc_origin="https://rpc.other.example",
        ),
    )
    discovery.card = card_json(
        rpc="https://agents.example/rpc"
    )  # now served from the card origin: no confirmation needed
    with pytest.raises(A2AClientAppError) as exc:
        await svc.update(
            fake_app.app_id, detail.id, A2AConnectionUpdate(card_url=f"{CARD_URL}/v2")
        )
    assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
    assert row_of(db, fake_app.app_id, detail.id).rpc_url == OTHER_RPC


async def test_flipping_apply_to_card_fetch_requires_the_secret_again(
    db, fake_app, svc
):
    detail = await svc.create(
        fake_app.app_id,
        create_data(auth={"scheme": "bearer", "token": "tok-original-1234"}),
    )
    flipped = {"scheme": "bearer", "token": detail.auth.token, "apply_to_card_fetch": True}
    for auth in (flipped, {**flipped, "token": None}):
        with pytest.raises(A2AClientAppError) as exc:
            await svc.update(fake_app.app_id, detail.id, A2AConnectionUpdate(auth=auth))
        assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
    stored = row_of(db, fake_app.app_id, detail.id).auth_config
    assert stored["token"] == "tok-original-1234" and not stored["apply_to_card_fetch"]
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(
            auth={"scheme": "bearer", "token": "tok-new-5678", "apply_to_card_fetch": True}
        ),
    )
    stored = row_of(db, fake_app.app_id, detail.id).auth_config
    assert stored["token"] == "tok-new-5678" and stored["apply_to_card_fetch"] is True


async def test_api_key_location_or_name_change_requires_the_real_value(
    db, fake_app, svc
):
    detail = await svc.create(
        fake_app.app_id,
        create_data(
            auth={
                "scheme": "api_key",
                "location": "header",
                "name": "X-Key",
                "value": "key-original-1234",
            }
        ),
    )
    for change in (
        {"location": "query", "name": "X-Key"},
        {"location": "header", "name": "X-Other"},
    ):
        with pytest.raises(A2AClientAppError) as exc:
            await svc.update(
                fake_app.app_id,
                detail.id,
                A2AConnectionUpdate(
                    auth={"scheme": "api_key", "value": detail.auth.value, **change}
                ),
            )
        assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
        with pytest.raises(A2AClientAppError) as exc:
            await svc.update(
                fake_app.app_id,
                detail.id,
                A2AConnectionUpdate(auth={"scheme": "api_key", **change}),
            )
        assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(
            auth={
                "scheme": "api_key",
                "location": "query",
                "name": "key",
                "value": "key-new-5678",
            }
        ),
    )
    assert row_of(db, fake_app.app_id, detail.id).auth_config["value"] == "key-new-5678"
    assert row_of(db, fake_app.app_id, detail.id).auth_config["name"] == "key"


async def test_no_secret_stored_means_nothing_to_re_enter(fake_app, discovery, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.card = card_json(rpc="https://new.example/rpc")
    await svc.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(card_url="https://new.example")
    )


# --------------------------------------------------- unexpected exceptions / misc


async def test_test_and_refresh_map_unexpected_exceptions_without_leaking_their_text(
    db, fake_app, discovery, svc, log_lines
):
    detail = await svc.create(fake_app.app_id, create_data())
    discovery.exc = RuntimeError("boom https://secret.example/?key=LEAKY")
    resp = await svc.test(fake_app.app_id, detail.id)
    assert resp.error_code == "A2A_PROTOCOL_ERROR"
    with pytest.raises(A2AClientAppError) as exc:
        await svc.refresh(fake_app.app_id, detail.id)
    assert exc.value.code == A2AErrorCode.A2A_PROTOCOL_ERROR
    assert (
        row_of(db, fake_app.app_id, detail.id).last_verification_error
        == "A2A_PROTOCOL_ERROR"
    )
    text = "\n".join(r.getMessage() for r in log_lines.records)
    assert (
        "RuntimeError" in text and "LEAKY" not in text and "secret.example" not in text
    )


async def test_cancellation_is_not_swallowed(fake_app, discovery, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    entered, _opened = gate(discovery)
    task = asyncio.create_task(svc.test(fake_app.app_id, detail.id))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_kill_switch_does_not_stop_test_of_an_unusable_snapshot_check_order(
    db, fake_app, discovery, adapter
):
    enabled = A2AConnectionService(db, discovery, adapter, make_cfg(enabled=True))
    detail = await enabled.create(fake_app.app_id, create_data())
    row = row_of(db, fake_app.app_id, detail.id)
    row.card_snapshot = {"info": "corrupt"}
    db.commit()
    off = A2AConnectionService(db, discovery, adapter, make_cfg(enabled=False))
    with pytest.raises(
        A2AClientAppError
    ) as exc:  # the kill switch wins, even for an unusable snapshot
        await off.test(fake_app.app_id, detail.id)
    assert exc.value.code == A2AErrorCode.A2A_CLIENT_DISABLED
    resp = await enabled.test(
        fake_app.app_id, detail.id
    )  # enabled: unusable snapshot, no network
    assert (resp.status, resp.error_code) == ("error", "A2A_INVALID_CARD")
    assert enabled.get(fake_app.app_id, detail.id).usable is False
    assert enabled.list(fake_app.app_id)[0].unusable_reason == "NO_SNAPSHOT"


async def test_update_with_card_url_change_sets_last_verified(
    db, fake_app, discovery, svc
):
    detail = await svc.create(fake_app.app_id, create_data())
    row = row_of(db, fake_app.app_id, detail.id)
    row.last_verification_status, row.last_verification_error, row.last_verified_at = (
        "error",
        "A2A_TIMEOUT",
        None,
    )
    db.commit()
    discovery.card = card_json(rpc="https://new.example/rpc")
    await svc.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(card_url="https://new.example")
    )
    row = row_of(db, fake_app.app_id, detail.id)
    assert (
        row.last_verification_status == "ok"
        and row.last_verified_at is not None
        and row.last_verification_error is None
    )


async def test_update_date_advances_on_every_write(db, fake_app, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    first = row_of(db, fake_app.app_id, detail.id).update_date
    await svc.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(send_files_enabled=True)
    )
    second = row_of(db, fake_app.app_id, detail.id).update_date
    await svc.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(send_files_enabled=False)
    )
    third = row_of(db, fake_app.app_id, detail.id).update_date
    assert first < second < third


async def test_detail_usage_count_is_for_this_connection_only(db, fake_app, svc):
    configure_factories(db)
    a = await svc.create(fake_app.app_id, create_data(name="A"))
    b = await svc.create(fake_app.app_id, create_data(name="B"))
    agent = AgentFactory(app=fake_app)
    db.commit()
    svc.link_to_agent(agent.agent_id, [a.id])
    assert svc.get(fake_app.app_id, a.id).used_by_count == 1
    assert svc.get(fake_app.app_id, b.id).used_by_count == 0


# ------------------------------------------------------------------ agent linking


async def test_link_to_agent_validates_and_replaces(db, fake_app, svc):
    configure_factories(db)
    other_app = AppFactory()
    db.commit()
    foreign = await svc.create(other_app.app_id, create_data(name="Foreign"))
    a = await svc.create(fake_app.app_id, create_data(name="A"))
    b = await svc.create(fake_app.app_id, create_data(name="B"))
    agent = AgentFactory(app=fake_app)
    db.commit()

    assert svc.link_to_agent(agent.agent_id, [a.id, b.id, a.id]) == [a.id, b.id]
    assert A2AConnectionRepository.links_for_agent(db, agent.agent_id) == sorted(
        [a.id, b.id]
    )
    for bad in ([foreign.id], [a.id, foreign.id], [999999]):
        with pytest.raises(
            A2AClientAppError
        ) as exc:  # foreign / unknown: 400, nothing written
            svc.link_to_agent(agent.agent_id, bad)
        assert (
            exc.value.code == A2AErrorCode.A2A_CONNECTION_NOT_FOUND
            and exc.value.status_code == 400
        )
        assert A2AConnectionRepository.links_for_agent(db, agent.agent_id) == sorted(
            [a.id, b.id]
        )
    assert svc.link_to_agent(agent.agent_id, []) == []
    assert A2AConnectionRepository.links_for_agent(db, agent.agent_id) == []
    with pytest.raises(NotFoundError):
        svc.link_to_agent(987654321, [a.id])


async def test_validate_ids_dedupes_and_rejects_foreign(db, fake_app, svc):
    configure_factories(db)
    other_app = AppFactory()
    db.commit()
    foreign = await svc.create(other_app.app_id, create_data(name="Foreign"))
    a = await svc.create(fake_app.app_id, create_data(name="A"))
    assert svc.validate_ids(fake_app.app_id, [a.id, a.id]) == [a.id]
    assert svc.validate_ids(fake_app.app_id, []) == []
    with pytest.raises(A2AClientAppError):
        svc.validate_ids(fake_app.app_id, [foreign.id])


async def test_link_fk_race_through_the_service_is_400_not_500(
    db, fake_app, svc, monkeypatch
):
    configure_factories(db)
    a = await svc.create(fake_app.app_id, create_data(name="A"))
    keep = await svc.create(fake_app.app_id, create_data(name="Keep"))
    agent = AgentFactory(app=fake_app)
    db.commit()
    svc.link_to_agent(agent.agent_id, [keep.id])
    ghost = a.id
    svc.delete(fake_app.app_id, ghost)
    monkeypatch.setattr(
        A2AConnectionRepository,
        "valid_ids_for_app",
        staticmethod(lambda db_, ids, app_id: set(ids)),
    )
    with pytest.raises(
        A2AClientAppError
    ) as exc:  # validation was stale: the insert hits the FK
        svc.link_to_agent(agent.agent_id, [ghost])
    assert (
        exc.value.code == A2AErrorCode.A2A_CONNECTION_NOT_FOUND
        and exc.value.status_code == 400
    )
    monkeypatch.undo()
    assert A2AConnectionRepository.links_for_agent(db, agent.agent_id) == [keep.id]


# ============================================================ review round 3 additions


async def test_missing_pin_with_secrets_counts_as_a_differing_pin(
    db, fake_app, discovery, svc
):
    detail = await svc.create(
        fake_app.app_id,
        create_data(auth={"scheme": "bearer", "token": "tok-original-1234"}),
    )
    row = row_of(db, fake_app.app_id, detail.id)
    row.rpc_url = ""
    db.commit()
    discovery.calls.clear()
    with pytest.raises(ValidationError):
        await svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(
                card_url=f"{CARD_URL}/v2", confirmed_rpc_origin=CARD_URL
            ),
        )
    assert discovery.calls == []  # refused before any credential could leave


async def test_write_distinguishes_gone_from_changed(db, fake_app, svc):
    detail = await svc.create(fake_app.app_id, create_data())
    stale = row_of(db, fake_app.app_id, detail.id).update_date
    await svc.update(
        fake_app.app_id, detail.id, A2AConnectionUpdate(send_files_enabled=True)
    )
    with pytest.raises(A2AClientAppError) as exc:
        svc._write(
            fake_app.app_id, detail.id, stale, {"send_files_enabled": False}, "update"
        )
    assert exc.value.code == A2AErrorCode.A2A_CONNECTION_CHANGED
    svc.delete(fake_app.app_id, detail.id)
    with pytest.raises(NotFoundError):
        svc._write(
            fake_app.app_id, detail.id, stale, {"send_files_enabled": False}, "update"
        )


async def test_link_to_agent_maps_a_deadlock_to_409(db, fake_app, svc, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from utils.error_handlers import ConflictError

    configure_factories(db)
    a = await svc.create(fake_app.app_id, create_data(name="A"))
    agent = AgentFactory(app=fake_app)
    db.commit()

    class Deadlock(Exception):
        pgcode = "40P01"

    def boom(*_a, **_kw):
        raise OperationalError("stmt", {}, Deadlock())

    monkeypatch.setattr(
        A2AConnectionRepository, "replace_links_for_agent", staticmethod(boom)
    )
    with pytest.raises(ConflictError) as exc:
        svc.link_to_agent(agent.agent_id, [a.id])
    assert exc.value.status_code == 409 and exc.value.error_code == "A2A_LINK_CONFLICT"


async def test_basic_username_change_requires_the_password_again(db, fake_app, svc):
    detail = await svc.create(
        fake_app.app_id,
        create_data(auth={"scheme": "basic", "username": "alice", "password": "pw-original-1"}),
    )
    for auth in (
        {"scheme": "basic", "username": "bob"},
        {"scheme": "basic", "username": "bob", "password": detail.auth.password},
    ):
        with pytest.raises(A2AClientAppError) as exc:
            await svc.update(fake_app.app_id, detail.id, A2AConnectionUpdate(auth=auth))
        assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
    stored = row_of(db, fake_app.app_id, detail.id).auth_config
    assert stored["username"] == "alice" and stored["password"] == "pw-original-1"
    await svc.update(
        fake_app.app_id,
        detail.id,
        A2AConnectionUpdate(auth={"scheme": "basic", "username": "bob", "password": "pw-new-2"}),
    )
    stored = row_of(db, fake_app.app_id, detail.id).auth_config
    assert stored["username"] == "bob" and stored["password"] == "pw-new-2"


async def test_api_key_name_change_without_the_value_is_credentials_required(db, fake_app, svc):
    detail = await svc.create(
        fake_app.app_id,
        create_data(
            auth={"scheme": "api_key", "location": "header", "name": "X-Key", "value": "key-original-1234"}
        ),
    )
    with pytest.raises(A2AClientAppError) as exc:
        await svc.update(
            fake_app.app_id,
            detail.id,
            A2AConnectionUpdate(auth={"scheme": "api_key", "location": "header", "name": "X-Other"}),
        )
    assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
    assert row_of(db, fake_app.app_id, detail.id).auth_config["name"] == "X-Key"
