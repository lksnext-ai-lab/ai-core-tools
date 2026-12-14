"""Export / import of A2A connections, agents and full apps (step_017: FR-11, AC-46)."""

from __future__ import annotations

import io
import json

import pytest
from models.a2a_connection import A2AConnection
from models.agent import Agent
from models.app_collaborator import CollaborationRole
from repositories.a2a_connection_repository import A2AConnectionRepository as Repo
from schemas.export_schemas import (
    A2AConnectionExportFileSchema,
    ExportA2AConnectionAuthSchema,
)
from schemas.import_schemas import ConflictMode
from services.a2a_client.card_policy import resolve_card_url, select_interface
from services.a2a_client.export_service import A2AConnectionExportService
from services.a2a_client.import_service import A2AConnectionImportService
from services.a2a_client.runtime_specs import build_snapshot, usability_of_row
from services.a2a_client.sdk_adapter import parse_card
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from services.full_app_export_service import FullAppExportService
from services.full_app_import_service import FullAppImportService
from utils.error_handlers import ConflictError, ValidationError

from tests.factories import (
    AgentFactory,
    AIServiceFactory,
    AppFactory,
    configure_factories,
)
from tests.integration.routers.internal._eos_helpers import member_headers

from ._support import CARD_URL, RPC, card_json, make_cfg

pytestmark = pytest.mark.integration

SECRETS = {
    "api_key": {
        "scheme": "api_key",
        "location": "header",
        "name": "X-Key",
        "value": "SECRET-VALUE-1",
    },
    "bearer": {"scheme": "bearer", "token": "SECRET-TOKEN-2"},
    "basic": {"scheme": "basic", "username": "alice", "password": "SECRET-PASS-3"},
    "none": {"scheme": "none"},
}


def make_row(
    db, app, name="remote", auth=None, rpc=RPC, card_url=CARD_URL, **extra
) -> A2AConnection:
    info, raw = parse_card(card_json(rpc=rpc))
    selected = select_interface(info)
    row = A2AConnection(
        app_id=app.app_id,
        name=name,
        tool_name=f"a2a_{name}",
        card_url=card_url,
        card_final_url="https://elsewhere.example/card",
        auth_config=auth or {"scheme": "none"},
        card_snapshot=build_snapshot(info, raw),
        rpc_url=selected.rpc_url,
        rpc_binding=selected.binding,
        rpc_protocol_version=selected.protocol_version,
        rpc_tenant=selected.tenant,
        selected_skill_ids=["s1"],
        description_override="my description",
        send_files_enabled=True,
        last_verification_status="ok",
        **extra,
    )
    Repo.create(db, row)
    return row


def export_file(db, app, row) -> dict:
    data = A2AConnectionExportService(db).export_a2a_connection(row.id, app.app_id)
    return json.loads(data.model_dump_json())


def importer(db) -> A2AConnectionImportService:
    return A2AConnectionImportService(db, make_cfg())


def do_import(db, app, data: dict, **kw):
    return importer(db).import_a2a_connection(
        A2AConnectionExportFileSchema(**data), app.app_id, **kw
    )


@pytest.fixture
def target(db, fake_app):
    configure_factories(db)
    return AppFactory()


@pytest.fixture(autouse=True)
def _factories(db):
    configure_factories(db)


# ------------------------------------------------------------------ export


@pytest.mark.parametrize("scheme", list(SECRETS))
def test_export_has_no_secret_for_any_scheme(db, fake_app, scheme):
    row = make_row(db, fake_app, auth=SECRETS[scheme])
    text = json.dumps(export_file(db, fake_app, row))
    assert "SECRET-" not in text
    data = json.loads(text)["a2a_connection"]
    assert data["auth"]["scheme"] == scheme
    assert (
        data["auth"]["value"] is None
        and data["auth"]["token"] is None
        and data["auth"]["password"] is None
    )
    if scheme == "api_key":
        assert data["auth"]["name"] == "X-Key" and data["auth"]["location"] == "header"
    if scheme == "basic":
        assert data["auth"]["username"] == "alice"


def test_export_ignores_unknown_secret_keys_in_auth_config(db, fake_app):
    row = make_row(
        db,
        fake_app,
        auth={"scheme": "bearer", "token": "SECRET-T", "future_secret": "SECRET-F"},
    )
    assert "SECRET-" not in json.dumps(export_file(db, fake_app, row))


def test_export_other_app_is_not_found(db, fake_app, target):
    from utils.error_handlers import NotFoundError

    row = make_row(db, fake_app)
    with pytest.raises(NotFoundError):
        A2AConnectionExportService(db).export_a2a_connection(row.id, target.app_id)


# ------------------------------------------------------------------ import


def test_import_into_other_app_is_unusable_and_safe(db, fake_app, target):
    row = make_row(db, fake_app, auth=SECRETS["bearer"])
    summary = do_import(db, target, export_file(db, fake_app, row))
    assert summary.created
    imported = Repo.get(db, target.app_id, summary.component_id)
    assert imported.send_files_enabled is False
    assert (
        imported.last_verified_at is None and imported.last_verification_status is None
    )
    assert imported.tool_name == "a2a_remote"
    assert imported.card_final_url is None
    assert (imported.auth_config.get("token") or "") == ""
    assert usability_of_row(imported) == (False, "MISSING_CREDENTIALS")
    assert any("needs credentials" in w for w in summary.warnings)
    assert imported.rpc_url == RPC  # same origin as the card: pinned


@pytest.mark.parametrize("scheme", ["api_key", "basic"])
def test_import_needing_credentials_for_each_scheme(db, fake_app, target, scheme):
    row = make_row(db, fake_app, auth=SECRETS[scheme])
    summary = do_import(db, target, export_file(db, fake_app, row))
    assert (
        usability_of_row(Repo.get(db, target.app_id, summary.component_id))[1]
        == "MISSING_CREDENTIALS"
    )


def test_import_no_auth_is_unverified_until_the_live_card_is_fetched(
    db, fake_app, target
):
    row = make_row(db, fake_app)
    summary = do_import(db, target, export_file(db, fake_app, row))
    imported = Repo.get(db, target.app_id, summary.component_id)
    assert imported.card_fetched_at is None
    assert usability_of_row(imported) == (False, "NOT_VERIFIED")
    assert not any("needs credentials" in w for w in summary.warnings)


def test_description_override_is_not_imported(db, fake_app, target):
    row = make_row(db, fake_app)
    data = export_file(db, fake_app, row)
    assert data["a2a_connection"]["description_override"] == "my description"
    summary = do_import(db, target, data)
    assert (
        Repo.get(db, target.app_id, summary.component_id).description_override is None
    )
    assert any("Description override not imported" in w for w in summary.warnings)


@pytest.mark.parametrize("secret", ["SECRET-IN-FILE", "****", "abcd...wxyz"])
def test_file_with_secrets_or_masked_placeholders_is_not_stored(
    db, fake_app, target, secret
):
    data = export_file(
        db, fake_app, make_row(db, fake_app, auth={"scheme": "bearer", "token": "x"})
    )
    data["a2a_connection"]["auth"]["token"] = secret
    summary = do_import(db, target, data)
    imported = Repo.get(db, target.app_id, summary.component_id)
    assert (imported.auth_config.get("token") or "") == ""
    assert secret not in json.dumps(imported.auth_config)
    assert any("ignored" in w for w in summary.warnings)


def test_send_files_forced_off_even_if_file_says_on(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    assert data["a2a_connection"]["send_files_enabled"] is True
    summary = do_import(db, target, data)
    assert Repo.get(db, target.app_id, summary.component_id).send_files_enabled is False


def test_cross_origin_rpc_is_imported_unpinned(db, fake_app, target):
    other = "https://rpc.other.example/rpc"
    row = make_row(db, fake_app, rpc=other)
    data = export_file(db, fake_app, row)
    summary = do_import(db, target, data)
    imported = Repo.get(db, target.app_id, summary.component_id)
    assert not imported.rpc_url
    assert usability_of_row(imported)[0] is False
    assert any("RPC origin confirmation" in w for w in summary.warnings)


def test_tampered_rpc_url_is_rejected(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    data["a2a_connection"]["rpc_url"] = "https://evil.example/rpc"
    with pytest.raises(ValidationError):
        do_import(db, target, data)
    assert Repo.get_by_name(db, target.app_id, "remote") is None


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1/rpc", "http://169.254.169.254/latest", "ftp://x.example/rpc"],
)
def test_private_literal_rpc_url_is_rejected(db, fake_app, target, url):
    data = export_file(db, fake_app, make_row(db, fake_app))
    data["a2a_connection"]["rpc_url"] = url
    with pytest.raises(ValidationError):
        do_import(db, target, data)


def test_private_literal_in_card_and_url_is_rejected(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    data["a2a_connection"]["card_url"] = "http://169.254.169.254/card.json"
    with pytest.raises(ValidationError):
        do_import(db, target, data)


@pytest.mark.parametrize(
    "url",
    [
        "https://agents.example/card?key=SECRET",
        "https://user:pw@agents.example/card",
        "https://agents.example/c#f",
    ],
)
def test_card_url_with_query_or_userinfo_is_rejected(db, fake_app, target, url):
    data = export_file(db, fake_app, make_row(db, fake_app))
    data["a2a_connection"]["card_url"] = url
    with pytest.raises(ValidationError):
        do_import(db, target, data)


def test_invalid_raw_card_is_rejected(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    data["a2a_connection"]["raw_card"] = {"nope": 1}
    with pytest.raises(ValidationError):
        do_import(db, target, data)
    data["a2a_connection"]["raw_card"] = {}
    with pytest.raises(ValidationError):
        do_import(db, target, data)


def test_name_conflict_modes(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    first = do_import(db, target, data)
    with pytest.raises(ConflictError):
        do_import(db, target, data)
    renamed = do_import(db, target, data, conflict_mode=ConflictMode.RENAME)
    assert (
        renamed.component_name != "remote"
        and renamed.component_id != first.component_id
    )
    again = do_import(db, target, data, conflict_mode=ConflictMode.OVERRIDE)
    assert again.component_id == first.component_id and not again.created


def test_override_keeps_secrets_only_for_same_target(db, fake_app, target):
    # The stored form of a card URL is the resolved one (what discovery saves).
    existing = make_row(
        db,
        target,
        name="remote",
        auth={"scheme": "bearer", "token": "KEEP-ME"},
        card_url=resolve_card_url(CARD_URL),
    )
    data = export_file(
        db, fake_app, make_row(db, fake_app, auth={"scheme": "bearer", "token": "x"})
    )
    do_import(db, target, data, conflict_mode=ConflictMode.OVERRIDE)
    db.refresh(existing)
    assert existing.auth_config["token"] == "KEEP-ME"
    assert existing.send_files_enabled is False
    data["a2a_connection"]["card_url"] = "https://other-card.example"
    data["a2a_connection"]["rpc_url"] = None
    do_import(db, target, data, conflict_mode=ConflictMode.OVERRIDE)
    db.refresh(existing)
    assert (existing.auth_config.get("token") or "") == ""


# ------------------------------------------------------------------ agents


def _agent_with_link(db, app, conn):
    agent = AgentFactory(
        app=app,
        name="linker",
        ai_service=AIServiceFactory(app=app, description="gpt-4"),
    )
    db.flush()
    Repo.replace_links_for_agent(db, agent.agent_id, [conn.id])
    db.flush()
    db.expire_all()
    return agent


def _import_agent(db, target, export, **kw):
    return AgentImportService(db).import_agent(
        export, target.app_id, ConflictMode.FAIL, **kw
    )


def test_agent_bundle_creates_and_links_connection(db, fake_app, target):
    conn = make_row(db, fake_app, auth=SECRETS["bearer"])
    agent = _agent_with_link(db, fake_app, conn)
    export = AgentExportService(db).export_agent(agent.agent_id, fake_app.app_id)
    assert [r.connection_name for r in export.agent.agent_a2a_refs] == ["remote"]
    assert [c.name for c in export.a2a_connections] == ["remote"]
    assert "SECRET-" not in export.model_dump_json()

    summary = _import_agent(db, target, export)
    imported = Repo.get_by_name(db, target.app_id, "remote")
    assert imported is not None and imported.id != conn.id
    assert Repo.links_for_agent(db, summary.component_id) == [imported.id]
    assert any("needs credentials" in w for w in summary.warnings)


def test_agent_import_links_existing_same_name_connection_without_duplicating(
    db, fake_app, target
):
    conn = make_row(db, fake_app)
    agent = _agent_with_link(db, fake_app, conn)
    export = AgentExportService(db).export_agent(agent.agent_id, fake_app.app_id)
    mine = make_row(
        db, target, name="remote", auth={"scheme": "bearer", "token": "MINE"}
    )
    summary = _import_agent(db, target, export)
    assert Repo.links_for_agent(db, summary.component_id) == [mine.id]
    assert len(Repo.list_by_app(db, target.app_id)) == 1
    db.refresh(mine)
    assert mine.auth_config["token"] == "MINE"


def test_agent_import_never_links_same_name_connection_of_another_app(
    db, fake_app, target
):
    conn = make_row(db, fake_app)
    agent = _agent_with_link(db, fake_app, conn)
    export = AgentExportService(db).export_agent(agent.agent_id, fake_app.app_id)
    third = AppFactory()
    db.flush()
    make_row(db, third, name="remote")
    summary = _import_agent(db, target, export, import_bundled_a2a_connections=False)
    assert Repo.links_for_agent(db, summary.component_id) == []
    assert any("not found" in w for w in summary.warnings)


# ------------------------------------------------------------------ full app


def test_full_app_round_trip_imports_connections_before_agents(db, fake_app):
    conn = make_row(db, fake_app, auth=SECRETS["api_key"])
    make_row(db, fake_app, name="second", rpc="https://rpc.other.example/rpc")
    agent = _agent_with_link(db, fake_app, conn)
    db.flush()
    export = FullAppExportService(db).export_full_app(
        fake_app.app_id, fake_app.owner_id
    )
    assert {c.name for c in export.a2a_connections} == {"remote", "second"}
    assert "SECRET-" not in export.model_dump_json()
    assert [
        r.connection_name
        for a in export.agents
        if a.name == agent.name
        for r in a.agent_a2a_refs
    ] == ["remote"]

    summary = FullAppImportService(db).import_full_app(
        export, fake_app.owner_id, ConflictMode.FAIL, new_name="Round trip app"
    )
    assert not summary.total_errors
    assert summary.components_imported["a2a_connections"] == 2
    rows = {c.name: c for c in Repo.list_by_app(db, summary.app_id)}
    assert set(rows) == {"remote", "second"}
    assert usability_of_row(rows["remote"])[1] == "MISSING_CREDENTIALS"
    assert not rows["second"].rpc_url
    new_agent = (
        db.query(Agent)
        .filter(Agent.app_id == summary.app_id, Agent.name == agent.name)
        .one()
    )
    assert Repo.links_for_agent(db, new_agent.agent_id) == [rows["remote"].id]


def test_full_app_skips_a_tampered_connection_with_warning(db, fake_app):
    make_row(db, fake_app)
    export = FullAppExportService(db).export_full_app(
        fake_app.app_id, fake_app.owner_id
    )
    export.a2a_connections[0].rpc_url = "https://evil.example/rpc"
    summary = FullAppImportService(db).import_full_app(
        export, fake_app.owner_id, ConflictMode.FAIL, new_name="Tampered app"
    )
    assert Repo.list_by_app(db, summary.app_id) == []
    assert any("was not imported" in w for w in summary.total_warnings)


# ------------------------------------------------------------------ router


@pytest.fixture
def base(fake_app):
    return f"/internal/apps/{fake_app.app_id}/a2a-connections"


@pytest.fixture
def member(db, fake_app):
    def make(role):
        headers = member_headers(db, fake_app, role)
        db.commit()
        return headers

    return make


def test_router_rbac_and_round_trip(client, db, fake_app, base, member):
    row = make_row(db, fake_app, auth=SECRETS["bearer"])
    db.commit()
    viewer, editor, admin = (
        member(r)
        for r in (
            CollaborationRole.VIEWER,
            CollaborationRole.EDITOR,
            CollaborationRole.ADMINISTRATOR,
        )
    )

    # A connection that uses authentication is exported by administrators only.
    assert client.post(f"{base}/{row.id}/export", headers=viewer).status_code == 403
    assert client.post(f"{base}/{row.id}/export", headers=editor).status_code == 403
    resp = client.post(f"{base}/{row.id}/export", headers=admin)
    assert resp.status_code == 200 and "SECRET-" not in resp.text
    body = resp.json()
    open_row = make_row(db, fake_app, name="open")
    db.commit()
    assert (
        client.post(f"{base}/{open_row.id}/export", headers=viewer).status_code == 200
    )

    def upload(headers):
        params = {"conflict_mode": "rename"}
        return client.post(
            f"{base}/import",
            headers=headers,
            params=params,
            files={
                "file": (
                    "c.json",
                    io.BytesIO(json.dumps(body).encode()),
                    "application/json",
                )
            },
        )

    for who in (viewer, editor):
        assert upload(who).status_code == 403
    ok = upload(admin)
    assert ok.status_code == 201, ok.text
    assert ok.json()["summary"]["created"] is True
    bad = client.post(
        f"{base}/import",
        headers=admin,
        files={"file": ("c.json", io.BytesIO(b"not json"), "application/json")},
    )
    assert bad.status_code == 400
    tampered = json.loads(json.dumps(body))
    tampered["a2a_connection"]["rpc_url"] = "https://evil.example/rpc"
    resp = client.post(
        f"{base}/import",
        headers=admin,
        params={"conflict_mode": "rename"},
        files={
            "file": (
                "c.json",
                io.BytesIO(json.dumps(tampered).encode()),
                "application/json",
            )
        },
    )
    assert resp.status_code == 400
    assert "evil" not in resp.text


def test_router_export_is_tenant_scoped(client, db, fake_app, member):
    row = make_row(db, fake_app)
    other = AppFactory()
    db.flush()
    viewer_of_other = member_headers(db, other, CollaborationRole.VIEWER)
    db.commit()
    resp = client.post(
        f"/internal/apps/{other.app_id}/a2a-connections/{row.id}/export",
        headers=viewer_of_other,
    )
    assert resp.status_code == 404


@pytest.fixture
def small_cfg():
    from main import app as fastapi_app
    from routers.internal.a2a_connections import get_a2a_cfg

    cfg = make_cfg(card_max_bytes=1024)
    fastapi_app.dependency_overrides[get_a2a_cfg] = lambda: cfg
    yield cfg
    fastapi_app.dependency_overrides.pop(get_a2a_cfg, None)


def test_router_oversized_upload_is_400(client, db, fake_app, base, member, small_cfg):
    admin = member(CollaborationRole.ADMINISTRATOR)
    big = b'{"x": "' + b"a" * (200 * 1024) + b'"}'
    resp = client.post(
        f"{base}/import",
        headers=admin,
        files={"file": ("c.json", io.BytesIO(big), "application/json")},
    )
    assert resp.status_code == 400


def test_router_deeply_nested_json_is_400(client, db, fake_app, base, member):
    admin = member(CollaborationRole.ADMINISTRATOR)
    deep = b"[" * 50000 + b"]" * 50000
    resp = client.post(
        f"{base}/import",
        headers=admin,
        files={"file": ("c.json", io.BytesIO(deep), "application/json")},
    )
    assert resp.status_code == 400


def test_deeply_nested_raw_card_is_rejected(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    nested: dict = {}
    cursor = nested
    for _ in range(100):
        cursor["a"] = {}
        cursor = cursor["a"]
    data["a2a_connection"]["raw_card"] = nested
    with pytest.raises(ValidationError):
        do_import(db, target, data)


def test_trailing_dot_metadata_ip_literal_fails_the_structural_check():
    from utils.ssrf_guard import SsrfPolicy

    assert SsrfPolicy().check_url_structural("http://169.254.169.254./card") is not None
    assert SsrfPolicy().check_url_structural("https://agents.example/card") is None


def test_trailing_dot_metadata_ip_is_rejected_on_import(db, fake_app, target):
    data = export_file(db, fake_app, make_row(db, fake_app))
    data["a2a_connection"]["card_url"] = "http://169.254.169.254./card"
    with pytest.raises(ValidationError):
        do_import(db, target, data)


# ------------------------------------------------------ verification (NOT_VERIFIED) and update


def _svc(db, discovery):
    from services.a2a_client.connection_service import A2AConnectionService

    from ._support import FakeAdapter

    return A2AConnectionService(db, discovery, FakeAdapter(), make_cfg(enabled=True))


def _imported(db, fake_app, target, rpc=RPC, scheme="bearer"):
    row = make_row(
        db,
        fake_app,
        rpc=rpc,
        auth={"scheme": scheme, "token": "x"} if scheme == "bearer" else None,
    )
    summary = do_import(db, target, export_file(db, fake_app, row))
    db.commit()
    return summary.component_id


async def test_secrets_added_to_an_imported_row_rediscover_and_verify(
    db, fake_app, target
):
    from schemas.a2a_connection_schemas import A2AConnectionUpdate

    from ._support import FakeDiscovery

    cid = _imported(db, fake_app, target)
    discovery = FakeDiscovery(card_json())
    spent: list[int] = []
    detail = await _svc(db, discovery).update(
        target.app_id,
        cid,
        A2AConnectionUpdate(auth={"scheme": "bearer", "token": "real-token-1"}),
        before_network=lambda: spent.append(1),
    )
    assert [c[0] for c in discovery.calls] == ["discover"] and spent == [1]
    assert detail.usable is True
    row = Repo.get(db, target.app_id, cid)
    assert (
        row.card_fetched_at is not None and row.auth_config["token"] == "real-token-1"
    )


async def test_secrets_on_an_imported_row_are_rejected_when_the_live_interface_differs(
    db, fake_app, target
):
    from schemas.a2a_connection_schemas import A2AConnectionUpdate

    from ._support import FakeDiscovery

    cid = _imported(db, fake_app, target)
    moved = FakeDiscovery(card_json(rpc="https://agents.example/other-path"))
    update = A2AConnectionUpdate(auth={"scheme": "bearer", "token": "real-token-1"})
    from services.a2a_client.codes import A2AErrorCode
    from services.a2a_client.errors import A2AClientAppError

    with pytest.raises(A2AClientAppError) as exc:
        await _svc(db, moved).update(target.app_id, cid, update)
    assert exc.value.code == A2AErrorCode.A2A_RPC_ORIGIN_NOT_CONFIRMED
    row = Repo.get(db, target.app_id, cid)
    assert (row.auth_config.get("token") or "") == "" and row.rpc_url == RPC
    # Origin confirmed but credentials not re-entered while the row holds a secret: they are required again.
    row = Repo.get(db, target.app_id, cid)
    row.auth_config = {**row.auth_config, "token": "stale-secret-1"}
    db.commit()
    only_confirm = A2AConnectionUpdate(confirmed_rpc_origin="https://agents.example")
    with pytest.raises(A2AClientAppError) as exc:
        await _svc(db, moved).update(target.app_id, cid, only_confirm)
    assert exc.value.code == A2AErrorCode.A2A_CREDENTIALS_REQUIRED
    row = Repo.get(db, target.app_id, cid)
    row.auth_config = {**row.auth_config, "token": ""}
    db.commit()
    # The normal confirm + re-entered credentials path accepts the new endpoint.
    confirmed = A2AConnectionUpdate(
        auth={"scheme": "bearer", "token": "real-token-1"},
        confirmed_rpc_origin="https://agents.example",
    )
    await _svc(db, moved).update(target.app_id, cid, confirmed)
    row = Repo.get(db, target.app_id, cid)
    assert (
        row.rpc_url == "https://agents.example/other-path"
        and row.auth_config["token"] == "real-token-1"
    )


@pytest.mark.parametrize("with_card_url", [False, True])
async def test_unpinned_row_is_rediscovered_and_pinned_on_confirmation(
    db, fake_app, target, with_card_url
):
    from schemas.a2a_connection_schemas import A2AConnectionUpdate

    from ._support import FakeDiscovery

    other = "https://rpc.other.example/rpc"
    cid = _imported(db, fake_app, target, rpc=other)
    assert not Repo.get(db, target.app_id, cid).rpc_url
    discovery = FakeDiscovery(card_json(rpc=other))
    spent: list[int] = []
    fields = {
        "confirmed_rpc_origin": "https://rpc.other.example",
        "auth": {"scheme": "bearer", "token": "tok-1"},
    }
    if with_card_url:
        fields["card_url"] = CARD_URL
    await _svc(db, discovery).update(
        target.app_id,
        cid,
        A2AConnectionUpdate(**fields),
        before_network=lambda: spent.append(1),
    )
    assert len(discovery.calls) == 1 and spent == [1]
    row = Repo.get(db, target.app_id, cid)
    assert row.rpc_url == other and row.card_fetched_at is not None


async def test_unpinned_row_without_confirmation_is_not_pinned(db, fake_app, target):
    from schemas.a2a_connection_schemas import A2AConnectionUpdate
    from services.a2a_client.errors import A2AClientAppError

    from ._support import FakeDiscovery

    other = "https://rpc.other.example/rpc"
    cid = _imported(db, fake_app, target, rpc=other, scheme="none")
    with pytest.raises(A2AClientAppError):
        await _svc(db, FakeDiscovery(card_json(rpc=other))).update(
            target.app_id, cid, A2AConnectionUpdate(card_url=CARD_URL)
        )


async def test_verified_pinned_row_with_only_confirmed_origin_makes_no_network_call(
    db, fake_app
):
    from datetime import UTC, datetime

    from schemas.a2a_connection_schemas import A2AConnectionUpdate

    from ._support import FakeDiscovery

    row = make_row(db, fake_app, card_fetched_at=datetime.now(UTC))
    db.commit()
    discovery = FakeDiscovery(card_json())
    spent: list[int] = []
    await _svc(db, discovery).update(
        fake_app.app_id,
        row.id,
        A2AConnectionUpdate(confirmed_rpc_origin="https://agents.example"),
        before_network=lambda: spent.append(1),
    )
    assert discovery.calls == [] and spent == []


def test_override_drops_secrets_for_same_origin_but_different_rpc_path(
    db, fake_app, target
):
    existing = make_row(
        db, target, name="remote", auth={"scheme": "bearer", "token": "KEEP-ME"}
    )
    data = export_file(
        db,
        fake_app,
        make_row(
            db, fake_app, rpc="https://agents.example/v2/rpc", auth=SECRETS["bearer"]
        ),
    )
    summary = do_import(db, target, data, conflict_mode=ConflictMode.OVERRIDE)
    db.refresh(existing)
    assert (existing.auth_config.get("token") or "") == ""
    assert any("needs credentials" in w for w in summary.warnings)


@pytest.mark.parametrize(
    ("stored", "incoming"),
    [
        (
            {
                "scheme": "api_key",
                "location": "header",
                "name": "X-Old",
                "value": "KEEP-ME",
            },
            SECRETS["api_key"],
        ),
        (
            {"scheme": "basic", "username": "bob", "password": "KEEP-ME"},
            SECRETS["basic"],
        ),
        (
            {"scheme": "bearer", "token": "KEEP-ME", "apply_to_card_fetch": True},
            SECRETS["bearer"],
        ),
    ],
)
def test_override_drops_secrets_when_key_name_username_or_card_fetch_flag_changed(
    db, fake_app, target, stored, incoming
):
    existing = make_row(db, target, name="remote", auth=stored)
    data = export_file(db, fake_app, make_row(db, fake_app, auth=incoming))
    do_import(db, target, data, conflict_mode=ConflictMode.OVERRIDE)
    db.refresh(existing)
    assert "KEEP-ME" not in json.dumps(existing.auth_config)


# ------------------------------------------------------------ previews, selection, agent override


def test_agent_preview_lists_connections_with_their_warnings(db, fake_app, target):
    conn = make_row(db, fake_app, auth=SECRETS["bearer"])
    make_row(db, fake_app, name="open")
    agent = _agent_with_link(db, fake_app, conn)
    export = AgentExportService(db).export_agent(agent.agent_id, fake_app.app_id)
    export.a2a_connections.append(
        export.a2a_connections[0].model_copy(
            update={"name": "tampered", "rpc_url": "https://evil.example/x"}
        )
    )
    export.a2a_connections.append(
        export.a2a_connections[0].model_copy(
            update={
                "name": "plain",
                "auth": ExportA2AConnectionAuthSchema(scheme="none"),
                "raw_card": export.a2a_connections[0].raw_card,
            }
        )
    )
    preview = AgentImportService(db).preview_import(export, target.app_id)
    by_name = {c.component_name: c for c in preview.a2a_connections}
    assert (
        any("needs credentials" in w for w in by_name["remote"].warnings)
        and by_name["remote"].needs_api_key
    )
    assert any("Will not be imported" in w for w in by_name["tampered"].warnings)
    assert not by_name["plain"].needs_api_key and not any(
        "credentials" in w for w in by_name["plain"].warnings
    )


def test_full_app_preview_and_component_selection(db, fake_app):
    make_row(db, fake_app, auth=SECRETS["bearer"])
    export = FullAppExportService(db).export_full_app(
        fake_app.app_id, fake_app.owner_id
    )
    preview = FullAppImportService(db).preview_import(export, fake_app.owner_id)
    assert [c.component_name for c in preview.a2a_connections] == ["remote"]
    assert preview.component_counts["a2a_connections"] == 1
    assert preview.a2a_connections[0].needs_api_key

    kept = FullAppImportService(db).import_full_app(
        export,
        fake_app.owner_id,
        ConflictMode.FAIL,
        new_name="Selected",
        component_selection={"a2a_connection": ["remote"]},
    )
    assert kept.components_imported["a2a_connections"] == 1
    dropped = FullAppImportService(db).import_full_app(
        export,
        fake_app.owner_id,
        ConflictMode.FAIL,
        new_name="Deselected",
        component_selection={"agent": []},
    )
    assert dropped.components_imported["a2a_connections"] == 0
    assert Repo.list_by_app(db, dropped.app_id) == []


def test_agent_override_replaces_then_clears_links(db, fake_app, target):
    source_conn = make_row(db, fake_app, name="remote")
    source_agent = _agent_with_link(db, fake_app, source_conn)
    export = AgentExportService(db).export_agent(source_agent.agent_id, fake_app.app_id)

    old = make_row(db, target, name="old")
    mine = AgentFactory(
        app=target,
        name="linker",
        ai_service=AIServiceFactory(app=target, description="gpt-4"),
    )
    db.flush()
    Repo.replace_links_for_agent(db, mine.agent_id, [old.id])
    db.flush()
    service = AIServiceFactory(app=target, description="gpt-4")
    db.flush()

    AgentImportService(db).import_agent(
        export,
        target.app_id,
        ConflictMode.OVERRIDE,
        selected_ai_service_id=service.service_id,
    )
    remote = Repo.get_by_name(db, target.app_id, "remote")
    db.expire_all()
    assert Repo.links_for_agent(db, mine.agent_id) == [remote.id]

    export.agent.agent_a2a_refs = []
    export.a2a_connections = []
    AgentImportService(db).import_agent(
        export,
        target.app_id,
        ConflictMode.OVERRIDE,
        selected_ai_service_id=service.service_id,
    )
    db.expire_all()
    assert Repo.links_for_agent(db, mine.agent_id) == []


# ------------------------------------------------------------ round 3


def test_import_forces_apply_to_card_fetch_off_with_a_warning(db, fake_app, target):
    row = make_row(
        db,
        fake_app,
        auth={"scheme": "bearer", "token": "x", "apply_to_card_fetch": True},
    )
    data = export_file(db, fake_app, row)
    assert data["a2a_connection"]["auth"]["apply_to_card_fetch"] is True
    summary = do_import(db, target, data)
    imported = Repo.get(db, target.app_id, summary.component_id)
    assert imported.auth_config["apply_to_card_fetch"] is False
    assert any("card fetch" in w for w in summary.warnings)


def test_override_requires_the_exact_card_url_to_keep_secrets(db, fake_app, target):
    existing = make_row(
        db,
        target,
        name="remote",
        auth={"scheme": "bearer", "token": "KEEP-ME"},
        card_url="https://agents.example/other",
    )
    data = export_file(db, fake_app, make_row(db, fake_app, auth=SECRETS["bearer"]))
    do_import(db, target, data, conflict_mode=ConflictMode.OVERRIDE)
    db.refresh(existing)
    assert (existing.auth_config.get("token") or "") == ""


async def test_test_on_an_unverified_imported_row_reports_not_verified(
    db, fake_app, target
):
    from services.a2a_client.errors import A2AErrorCode

    from ._support import FakeDiscovery

    cid = _imported(db, fake_app, target, scheme="none")
    result = await _svc(db, FakeDiscovery(card_json())).test(target.app_id, cid)
    assert (
        result.status == "error" and result.error_code == A2AErrorCode.A2A_NOT_VERIFIED
    )


def test_not_verified_code_has_a_message_and_status():
    from services.a2a_client.codes import HTTP_STATUS, MESSAGES, A2AErrorCode

    assert HTTP_STATUS[A2AErrorCode.A2A_NOT_VERIFIED] == 422
    assert "Refresh it first" in MESSAGES[A2AErrorCode.A2A_NOT_VERIFIED]


def test_agent_export_below_administrator_bundles_only_no_auth_connections(
    db, fake_app
):
    secured = make_row(db, fake_app, name="secured", auth=SECRETS["bearer"])
    open_conn = make_row(db, fake_app, name="open")
    agent = _agent_with_link(db, fake_app, secured)
    Repo.replace_links_for_agent(db, agent.agent_id, [secured.id, open_conn.id])
    db.flush()
    db.expire_all()
    full = AgentExportService(db).export_agent(agent.agent_id, fake_app.app_id)
    assert {c.name for c in full.a2a_connections} == {"secured", "open"}
    limited = AgentExportService(db).export_agent(
        agent.agent_id, fake_app.app_id, include_authenticated_a2a=False
    )
    assert {c.name for c in limited.a2a_connections} == {"open"}
    assert {r.connection_name for r in limited.agent.agent_a2a_refs} == {
        "secured",
        "open",
    }


def test_full_app_export_below_administrator_omits_authenticated_connections(
    db, fake_app
):
    make_row(db, fake_app, name="secured", auth=SECRETS["bearer"])
    make_row(db, fake_app, name="open")
    limited = FullAppExportService(db).export_full_app(
        fake_app.app_id, fake_app.owner_id, include_authenticated_a2a=False
    )
    assert [c.name for c in limited.a2a_connections] == ["open"]


def test_agent_export_route_bundles_by_role(client, db, fake_app, member):
    secured = make_row(db, fake_app, name="secured", auth=SECRETS["bearer"])
    agent = _agent_with_link(db, fake_app, secured)
    db.commit()
    viewer = member(CollaborationRole.VIEWER)
    admin = member(CollaborationRole.ADMINISTRATOR)
    url = f"/internal/apps/{fake_app.app_id}/agents/{agent.agent_id}/export"
    low = client.post(url, headers=viewer)
    high = client.post(url, headers=admin)
    assert low.status_code == 200 and high.status_code == 200
    assert (
        low.json()["a2a_connections"] == []
        and len(low.json()["agent"]["agent_a2a_refs"]) == 1
    )
    assert [c["name"] for c in high.json()["a2a_connections"]] == ["secured"]
