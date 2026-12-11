"""Internal API of the input channels (AD-13): RBAC, tenancy, secret hygiene, errors, kill switch, limits (step_015).

Real PostgreSQL and the real ``teams_bot`` provider; Microsoft Entra is simulated (``Net``), so nothing leaves the
machine and the Teams connector is never contacted.
"""

from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace

import pytest
from connectors.core.settings import read_credentials
from connectors.registry import find_input_provider
from main import app as fastapi_app
from models.app_collaborator import CollaborationRole
from models.input_channel import InputChannel
from models.ocr_agent import OCRAgent
from routers.internal.input_channels import get_input_cfg
from services.input_channels import workflow_port
from services.rate_limit_service import rate_limit_service
from sqlalchemy import text
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

from tests.factories import AgentFactory, AppFactory, configure_factories
from tests.integration.routers.internal._eos_helpers import member_headers
from tests.unit.connectors.golden.golden_support import FIXTURES
from tests.unit.connectors.teams_bot.test_teams_bot_reply import (
    APP,
    SECRET,
    TENANT,
    Net,
)

pytestmark = pytest.mark.integration

OTHER_APP = "99999999-8888-7777-6666-555555555555"
OTHER_TENANT = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
BASE_URL = "https://bots.example.com"
LEAK = "SUPER-LEAK-PROVIDER-TEXT"
CONFIG = {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT}


def make_cfg(**over) -> InputChannelsConfig:
    base = get_input_channels_config()
    return InputChannelsConfig(**{**base.__dict__, "public_base_url": BASE_URL, **over})


@pytest.fixture
def cfg_holder():
    return {"cfg": make_cfg()}


@pytest.fixture(autouse=True)
def _wire(cfg_holder, monkeypatch):
    find_input_provider("teams_bot").reset_caches()
    rate_limit_service.reset_for_tests()
    # Pin the limiters' one-minute window: a minute rollover in the middle of a test cannot reset a counter.
    frozen = time.monotonic()
    monkeypatch.setattr(
        "services.rate_limit_service.time",
        SimpleNamespace(monotonic=lambda: frozen, time=time.time),
    )
    fastapi_app.dependency_overrides[get_input_cfg] = lambda: cfg_holder["cfg"]
    yield
    fastapi_app.dependency_overrides.pop(get_input_cfg, None)
    rate_limit_service.reset_for_tests()


@pytest.fixture
def net(monkeypatch):
    return Net(monkeypatch)


@pytest.fixture
def agent(db, fake_app, fake_ai_service):
    configure_factories(db)
    row = AgentFactory(app=fake_app, ai_service=fake_ai_service, name="Support agent")
    db.commit()
    return row


@pytest.fixture
def base(fake_app):
    return f"/internal/apps/{fake_app.app_id}"


@pytest.fixture
def member(db, fake_app):
    def make(role: CollaborationRole) -> dict:
        headers = member_headers(db, fake_app, role)
        db.commit()
        return headers

    return make


@pytest.fixture
def admin(member):
    return member(CollaborationRole.ADMINISTRATOR)


@pytest.fixture
def viewer(member):
    return member(CollaborationRole.VIEWER)


@pytest.fixture
def editor(member):
    return member(CollaborationRole.EDITOR)


def body(agent_id: int, name: str = "Support bot", **over) -> dict:
    return {
        "name": name,
        "provider_key": "teams_bot",
        "agent_id": agent_id,
        "public_config": dict(CONFIG),
        "credentials": {"client_secret": SECRET},
        **over,
    }


def create(client, base, admin, agent, name="Support bot", **over) -> dict:
    resp = client.post(
        f"{base}/input-channels", json=body(agent.agent_id, name, **over), headers=admin
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def assert_error(resp, status: int, code: str) -> dict:
    assert resp.status_code == status, resp.text
    payload = resp.json()
    assert payload["error_code"] == code, payload
    assert SECRET not in resp.text and LEAK not in resp.text
    return payload


# ------------------------------------------------------------------ AC-27 RBAC and tenancy


@pytest.mark.parametrize("who", ["viewer", "editor"])
def test_read_only_roles_read_everything_and_cannot_mutate(
    client, base, admin, agent, who, request, net
):
    headers = request.getfixturevalue(who)
    channel = create(client, base, admin, agent)
    cid = channel["id"]
    for path in (
        "input-channels",
        f"input-channels/{cid}",
        "input-channel-providers",
        "input-channels/agent-options",
    ):
        assert client.get(f"{base}/{path}", headers=headers).status_code == 200, path
    calls = [
        ("post", "input-channels", body(agent.agent_id, "other")),
        ("patch", f"input-channels/{cid}", {"name": "x"}),
        ("delete", f"input-channels/{cid}", None),
        ("post", f"input-channels/{cid}/test", None),
    ]
    for method, path, payload in calls:
        kwargs = {"json": payload} if payload is not None else {}
        resp = getattr(client, method)(f"{base}/{path}", headers=headers, **kwargs)
        assert resp.status_code == 403, (method, path, resp.status_code)
    assert (
        client.get(f"{base}/input-channels/{cid}", headers=admin).status_code == 200
    )  # untouched


def test_administrator_does_everything(client, base, admin, agent, net):
    channel = create(client, base, admin, agent)
    cid = channel["id"]
    assert (
        client.patch(
            f"{base}/input-channels/{cid}", json={"name": "renamed"}, headers=admin
        ).json()["name"]
        == "renamed"
    )
    assert client.post(f"{base}/input-channels/{cid}/test", headers=admin).json() == {
        "status": "ok"
    }
    assert (
        client.delete(f"{base}/input-channels/{cid}", headers=admin).status_code == 204
    )
    assert_error(
        client.get(f"{base}/input-channels/{cid}", headers=admin),
        404,
        "INPUT_CHANNEL_NOT_FOUND",
    )


def test_non_member_is_rejected(client, base, db, agent):
    from tests.factories import UserFactory
    from tests.integration.routers.internal._eos_helpers import headers_for

    configure_factories(db)
    user = UserFactory()
    db.commit()
    headers = headers_for(user)
    assert client.get(f"{base}/input-channels", headers=headers).status_code in (
        403,
        404,
    )
    assert client.post(
        f"{base}/input-channels", json=body(agent.agent_id), headers=headers
    ).status_code in (403, 404)


def test_channel_of_another_app_is_404_everywhere(client, base, admin, agent, db, net):
    configure_factories(db)
    other = AppFactory()
    db.commit()
    other_headers = member_headers(db, other, CollaborationRole.ADMINISTRATOR)
    db.commit()
    cid = create(client, base, admin, agent)["id"]
    other_base = f"/internal/apps/{other.app_id}"
    assert (
        client.get(f"{other_base}/input-channels", headers=other_headers).json()[
            "items"
        ]
        == []
    )
    for method, suffix, payload in [
        ("get", "", None),
        ("patch", "", {"name": "x"}),
        ("delete", "", None),
        ("post", "/test", None),
    ]:
        kwargs = {"json": payload} if payload is not None else {}
        resp = getattr(client, method)(
            f"{other_base}/input-channels/{cid}{suffix}",
            headers=other_headers,
            **kwargs,
        )
        assert_error(resp, 404, "INPUT_CHANNEL_NOT_FOUND")
    assert client.get(f"{base}/input-channels/{cid}", headers=admin).status_code == 200


# ------------------------------------------------------------------ AC-28 secrets are write-only


def test_no_response_or_error_carries_the_secret(
    client, base, admin, viewer, agent, net, db
):
    created = client.post(
        f"{base}/input-channels", json=body(agent.agent_id), headers=admin
    )
    assert created.status_code == 201 and SECRET not in created.text
    payload = created.json()
    assert payload["has_credentials"] is True and "credentials" not in payload
    cid = payload["id"]
    for resp in (
        client.get(f"{base}/input-channels", headers=viewer),
        client.get(f"{base}/input-channels/{cid}", headers=viewer),
        client.patch(
            f"{base}/input-channels/{cid}", json={"name": "n2"}, headers=admin
        ),
        client.post(f"{base}/input-channels/{cid}/test", headers=admin),
    ):
        assert resp.status_code == 200 and SECRET not in resp.text
    # Validation errors never echo the request body (422 is scrubbed; 400 are fixed messages).
    leaky = body(agent.agent_id, "leaky", unexpected=SECRET)
    leaky["credentials"] = {"client_secret": SECRET}
    resp = client.post(f"{base}/input-channels", json=leaky, headers=admin)
    assert resp.status_code == 422 and SECRET not in resp.text
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id, "bad", public_config={"app_type": "x"}),
        headers=admin,
    )
    assert_error(resp, 400, "INPUT_CHANNEL_INVALID_CONFIG")
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id, "bad", credentials={"client_secret": "badé"}),
        headers=admin,
    )
    assert_error(resp, 400, "INPUT_CHANNEL_INVALID_CONFIG")


def test_patch_without_secret_keeps_it_and_replacing_it_is_tested(
    client, base, admin, agent, net, db
):
    cid = create(client, base, admin, agent)["id"]
    cfg = {**CONFIG, "allowed_tenant_ids": [TENANT, OTHER_TENANT]}
    assert (
        client.patch(
            f"{base}/input-channels/{cid}", json={"public_config": cfg}, headers=admin
        ).status_code
        == 200
    )
    db.expire_all()
    assert read_credentials(db.get(InputChannel, cid).credentials) == {
        "client_secret": SECRET
    }
    assert len(net.entra_requests()) == 1  # the creation only: nothing to re-test
    resp = client.patch(
        f"{base}/input-channels/{cid}",
        json={"credentials": {"client_secret": "rotated-secret-1"}},
        headers=admin,
    )
    assert resp.status_code == 200 and len(net.entra_requests()) == 2
    db.expire_all()
    assert read_credentials(db.get(InputChannel, cid).credentials) == {
        "client_secret": "rotated-secret-1"
    }


def test_patch_changing_the_bot_app_id_without_a_secret_is_400(
    client, base, admin, agent, net, db
):
    cid = create(client, base, admin, agent)["id"]
    cfg = {**CONFIG, "bot_app_id": OTHER_APP, "allowed_tenant_ids": [TENANT]}
    resp = client.patch(
        f"{base}/input-channels/{cid}", json={"public_config": cfg}, headers=admin
    )
    assert_error(resp, 400, "INPUT_CHANNEL_CREDENTIALS_REQUIRED")
    db.expire_all()
    assert db.get(InputChannel, cid).public_config["bot_app_id"] == APP


@pytest.mark.parametrize(
    "credentials", [None, {}, {"client_secret": None}, {"client_secret": ""}]
)
def test_patch_cannot_clear_the_secret(client, base, admin, agent, net, credentials):
    cid = create(client, base, admin, agent)["id"]
    resp = client.patch(
        f"{base}/input-channels/{cid}", json={"credentials": credentials}, headers=admin
    )
    assert_error(resp, 400, "INPUT_CHANNEL_CREDENTIALS_REQUIRED")


def test_patch_null_for_a_required_field_is_422(client, base, admin, agent, net):
    cid = create(client, base, admin, agent)["id"]
    assert (
        client.patch(
            f"{base}/input-channels/{cid}", json={"name": None}, headers=admin
        ).status_code
        == 422
    )


# ------------------------------------------------------------------ AC-29 validation and uniqueness


def test_agent_must_belong_to_the_app_and_be_a_regular_agent(
    client, base, admin, agent, db, fake_app, fake_ai_service, app_chat_agent, net
):
    configure_factories(db)
    foreign = AgentFactory(app=AppFactory(), ai_service=fake_ai_service)
    ocr = OCRAgent(
        name="ocr",
        description="",
        app_id=fake_app.app_id,
        service_id=fake_ai_service.service_id,
        vision_service_id=fake_ai_service.service_id,
        system_prompt="",
        has_memory=False,
        temperature=0.7,
    )
    db.add(ocr)
    db.commit()
    for agent_id in (foreign.agent_id, app_chat_agent, ocr.agent_id, 987654321):
        resp = client.post(f"{base}/input-channels", json=body(agent_id), headers=admin)
        assert_error(resp, 400, "INPUT_CHANNEL_INVALID_AGENT")
    assert net.seen == []  # refused before any network call
    cid = create(client, base, admin, agent)["id"]
    resp = client.patch(
        f"{base}/input-channels/{cid}", json={"agent_id": app_chat_agent}, headers=admin
    )
    assert_error(resp, 400, "INPUT_CHANNEL_INVALID_AGENT")
    assert db.query(InputChannel).count() == 1


@pytest.mark.parametrize(
    "config",
    [
        {"app_type": "single_tenant", "bot_app_id": APP},
        {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": "not-a-guid"},
        {
            "app_type": "multi_tenant",
            "bot_app_id": "nope",
            "allowed_tenant_ids": [TENANT],
        },
        {"app_type": "multi_tenant", "bot_app_id": APP},
    ],
)
def test_invalid_provider_config_is_400_without_network(
    client, base, admin, agent, net, config
):
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id, public_config=config),
        headers=admin,
    )
    assert_error(resp, 400, "INPUT_CHANNEL_INVALID_CONFIG")
    assert net.seen == []


def test_unknown_provider_key_is_400(client, base, admin, agent, net):
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id, provider_key="nope"),
        headers=admin,
    )
    assert_error(resp, 400, "INPUT_CHANNEL_UNKNOWN_PROVIDER")


def test_same_bot_in_another_app_is_a_generic_409_and_the_session_stays_usable(
    client, base, admin, agent, db, fake_ai_service, net
):
    configure_factories(db)
    other = AppFactory()
    other_agent = AgentFactory(app=other, ai_service=fake_ai_service)
    db.commit()
    other_headers = member_headers(db, other, CollaborationRole.ADMINISTRATOR)
    db.commit()
    other_base = f"/internal/apps/{other.app_id}"
    assert (
        client.post(
            f"{other_base}/input-channels",
            json=body(other_agent.agent_id, "theirs"),
            headers=other_headers,
        ).status_code
        == 201
    )
    resp = client.post(
        f"{base}/input-channels", json=body(agent.agent_id, "mine"), headers=admin
    )
    payload = assert_error(resp, 409, "INPUT_CHANNEL_IDENTITY_CONFLICT")
    for word in (
        "theirs",
        str(other.app_id),
        other.name if hasattr(other, "name") else "-",
        "uq_",
    ):
        assert word not in json.dumps(payload)
    # The rolled-back transaction left the session healthy and nothing was saved for this App.
    assert client.get(f"{base}/input-channels", headers=admin).json()["items"] == []


def test_same_bot_twice_in_one_app_is_the_same_generic_409(
    client, base, admin, agent, net
):
    create(client, base, admin, agent, "first")
    resp = client.post(
        f"{base}/input-channels", json=body(agent.agent_id, "second"), headers=admin
    )
    assert_error(resp, 409, "INPUT_CHANNEL_IDENTITY_CONFLICT")


def test_duplicate_name_in_the_app_is_409(client, base, admin, agent, net):
    create(client, base, admin, agent, "same")
    cfg = {**CONFIG, "bot_app_id": OTHER_APP}
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id, "same", public_config=cfg),
        headers=admin,
    )
    assert_error(resp, 409, "INPUT_CHANNEL_NAME_CONFLICT")


# ------------------------------------------------------------------ AC-30 messaging endpoint


def test_messaging_endpoint_uses_the_configured_base_and_the_public_id(
    client, base, admin, agent, net
):
    channel = create(client, base, admin, agent)
    assert (
        channel["messaging_endpoint_url"]
        == f"{BASE_URL}/public/v1/channels/{channel['public_id']}/events"
    )
    assert str(uuid.UUID(channel["public_id"])) == channel["public_id"]
    assert f"/channels/{channel['id']}/" not in channel["messaging_endpoint_url"]


def test_messaging_endpoint_ignores_the_request_host(
    client, base, admin, agent, net, cfg_holder, monkeypatch
):
    cfg_holder["cfg"] = make_cfg(public_base_url=None)
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id),
        headers={**admin, "Host": "evil.example.net"},
    )
    assert resp.status_code == 201
    assert resp.json()["messaging_endpoint_url"] is None
    assert "evil" not in resp.text


# ------------------------------------------------------------------ AC-31 connection tests


def test_test_endpoint_outcomes_without_echo_and_without_the_connector(
    client, base, admin, agent, net
):
    import httpx

    cid = create(client, base, admin, agent)["id"]
    ok = client.post(f"{base}/input-channels/{cid}/test", headers=admin)
    assert ok.status_code == 200 and ok.json() == {"status": "ok"}
    net.entra = lambda req: httpx.Response(
        401, json={"error": "invalid_client", "error_description": LEAK}
    )
    bad = client.post(f"{base}/input-channels/{cid}/test", headers=admin)
    assert bad.status_code == 200 and bad.json() == {"status": "invalid_credentials"}
    assert LEAK not in bad.text and SECRET not in bad.text
    assert net.connector_requests() == []


def test_test_endpoint_is_rate_limited(client, base, admin, agent, net, cfg_holder):
    cfg_holder["cfg"] = make_cfg(test_rate_limit_per_minute=3)
    cid = create(client, base, admin, agent)["id"]  # spends one probe of the budget
    for _ in range(2):
        assert (
            client.post(f"{base}/input-channels/{cid}/test", headers=admin).status_code
            == 200
        )
    resp = client.post(f"{base}/input-channels/{cid}/test", headers=admin)
    assert_error(resp, 429, "INPUT_CHANNEL_RATE_LIMITED")
    assert "Retry-After" in resp.headers
    assert len(net.entra_requests()) == 3


def test_create_is_refused_and_not_saved_when_the_test_fails(
    client, base, admin, agent, net, db
):
    import httpx

    net.entra = lambda req: httpx.Response(
        400,
        json={
            "error": "invalid_request",
            "error_codes": [90002],
            "error_description": LEAK,
        },
    )
    resp = client.post(
        f"{base}/input-channels", json=body(agent.agent_id), headers=admin
    )
    assert_error(resp, 400, "INPUT_CHANNEL_CONNECTION_TEST_FAILED")
    assert db.query(InputChannel).count() == 0
    net.entra = lambda req: httpx.Response(
        401, json={"error": "invalid_client", "error_description": LEAK}
    )
    resp = client.post(
        f"{base}/input-channels", json=body(agent.agent_id), headers=admin
    )
    assert_error(resp, 400, "INPUT_CHANNEL_CONNECTION_TEST_FAILED")
    assert net.connector_requests() == []


def test_patch_to_a_missing_tenant_is_refused_and_the_row_unchanged(
    client, base, admin, agent, net, db
):
    import httpx

    cid = create(client, base, admin, agent)["id"]
    net.entra = lambda req: httpx.Response(
        400,
        json={
            "error": "invalid_request",
            "error_codes": [90002],
            "error_description": LEAK,
        },
    )
    cfg = {
        **CONFIG,
        "bot_tenant_id": OTHER_TENANT,
        "allowed_tenant_ids": [OTHER_TENANT],
    }
    resp = client.patch(
        f"{base}/input-channels/{cid}", json={"public_config": cfg}, headers=admin
    )
    assert_error(resp, 400, "INPUT_CHANNEL_CONNECTION_TEST_FAILED")
    db.expire_all()
    assert db.get(InputChannel, cid).public_config["bot_tenant_id"] == TENANT


# ------------------------------------------------------------------ AC-13 kill switch, flags


def test_kill_switch_off_reads_work_writes_that_need_the_provider_are_503(
    client, base, admin, viewer, agent, net, cfg_holder
):
    cid = create(client, base, admin, agent)["id"]
    cfg_holder["cfg"] = make_cfg(enabled=False)
    listing = client.get(f"{base}/input-channels", headers=viewer)
    assert listing.status_code == 200 and listing.json()["enabled"] is False
    assert client.get(f"{base}/input-channels/{cid}", headers=viewer).status_code == 200
    assert (
        client.get(f"{base}/input-channel-providers", headers=viewer).status_code == 200
    )
    assert_error(
        client.post(
            f"{base}/input-channels", json=body(agent.agent_id, "n2"), headers=admin
        ),
        503,
        "INPUT_CHANNELS_DISABLED",
    )
    assert_error(
        client.post(f"{base}/input-channels/{cid}/test", headers=admin),
        503,
        "INPUT_CHANNELS_DISABLED",
    )
    assert (
        client.patch(
            f"{base}/input-channels/{cid}", json={"enabled": False}, headers=admin
        ).json()["enabled"]
        is False
    )
    assert_error(
        client.patch(
            f"{base}/input-channels/{cid}", json={"enabled": True}, headers=admin
        ),
        503,
        "INPUT_CHANNELS_DISABLED",
    )
    assert (
        client.delete(f"{base}/input-channels/{cid}", headers=admin).status_code == 204
    )
    assert len(net.entra_requests()) == 1  # only the first creation


def test_listing_reports_enabled_and_processing_available(
    client, base, viewer, monkeypatch, cfg_holder
):
    monkeypatch.setattr(workflow_port, "is_available", lambda: True)
    data = client.get(f"{base}/input-channels", headers=viewer).json()
    assert data == {"enabled": True, "processing_available": True, "items": []}
    monkeypatch.setattr(workflow_port, "is_available", lambda: False)
    assert (
        client.get(f"{base}/input-channels", headers=viewer).json()[
            "processing_available"
        ]
        is False
    )


def test_unregistered_provider_is_listed_as_unsupported(
    client, base, admin, viewer, agent, fake_app, db, fake_user
):
    db.add(
        InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=fake_app.app_id,
            agent_id=agent.agent_id,
            provider_key="retired_provider",
            name="legacy",
            public_config={},
            created_by=fake_user.user_id,
        )
    )
    db.commit()
    item = client.get(f"{base}/input-channels", headers=viewer).json()["items"][0]
    assert item["provider_supported"] is False and item["provider_name"] is None
    assert item["has_credentials"] is False and item["agent_name"] == "Support agent"
    cid = item["id"]
    assert_error(
        client.post(f"{base}/input-channels/{cid}/test", headers=admin),
        400,
        "INPUT_CHANNEL_UNKNOWN_PROVIDER",
    )
    assert (
        client.patch(
            f"{base}/input-channels/{cid}", json={"name": "legacy 2"}, headers=admin
        ).status_code
        == 200
    )


# ------------------------------------------------------------------ cap per App


def test_creation_beyond_the_cap_is_409_and_counts_per_app(
    client, base, admin, agent, net, cfg_holder, db, fake_ai_service
):
    cfg_holder["cfg"] = make_cfg(max_channels_per_app=2)
    configure_factories(db)
    other = AppFactory()
    other_agent = AgentFactory(app=other, ai_service=fake_ai_service)
    db.commit()
    other_headers = member_headers(db, other, CollaborationRole.ADMINISTRATOR)
    db.commit()
    other_cfg = {**CONFIG, "bot_app_id": OTHER_APP}
    assert (
        client.post(
            f"/internal/apps/{other.app_id}/input-channels",
            json=body(other_agent.agent_id, "other", public_config=other_cfg),
            headers=other_headers,
        ).status_code
        == 201
    )  # another App's channel does not count
    create(client, base, admin, agent, "one")
    two_cfg = {**CONFIG, "bot_app_id": "12121212-3434-4545-8656-787878787878"}
    create(client, base, admin, agent, "two", public_config=two_cfg)
    three_cfg = {**CONFIG, "bot_app_id": "13131313-3434-4545-8656-787878787878"}
    seen = len(net.entra_requests())
    resp = client.post(
        f"{base}/input-channels",
        json=body(agent.agent_id, "three", public_config=three_cfg),
        headers=admin,
    )
    assert_error(resp, 409, "INPUT_CHANNEL_LIMIT_REACHED")
    assert len(net.entra_requests()) == seen  # refused before any network call
    assert len(client.get(f"{base}/input-channels", headers=admin).json()["items"]) == 2


def test_repository_locks_the_app_row_and_counts(db, fake_app, agent, fake_user):
    from repositories.input_channel_repository import InputChannelRepository as Repo

    assert Repo.lock_app_and_count(db, fake_app.app_id) == 0
    db.add(
        InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=fake_app.app_id,
            agent_id=agent.agent_id,
            provider_key="p",
            name="a",
            public_config={},
            created_by=fake_user.user_id,
        )
    )
    db.flush()
    assert Repo.lock_app_and_count(db, fake_app.app_id) == 1
    assert Repo.lock_app_and_count(db, 987654321) is None


# ------------------------------------------------------------------ providers and agent options


def test_providers_describe_the_registered_input_providers(client, base, viewer):
    items = client.get(f"{base}/input-channel-providers", headers=viewer).json()
    teams = next(i for i in items if i["key"] == "teams_bot")
    assert teams["name"] == "Microsoft Teams (Azure Bot)"
    caps = teams["capabilities"]
    assert caps["typing_indicator"] is True and caps["max_reply_chars"] == 7000
    assert (
        caps["reply_format"] == "markdown"
        and caps["mention_required_in_shared"] is True
    )
    assert caps["credential_bound_fields"] == ["bot_app_id"]
    assert set(caps["connection_test_fields"]) == {
        "app_type",
        "bot_tenant_id",
    }
    assert teams["config"]["credential_fields"] == [
        {"name": "client_secret", "required": True}
    ]
    assert "bot_app_id" in teams["config"]["public_config_schema"]["properties"]
    assert all(
        i["key"] != "webhook" and i["key"] != "teams_workflow" for i in items
    )  # outbound only


def test_agent_options_exclude_hidden_and_ocr_agents_and_report_tool_kinds(
    client, base, viewer, agent, db, fake_app, fake_ai_service, app_chat_agent
):
    configure_factories(db)
    tool = AgentFactory(
        app=fake_app, ai_service=fake_ai_service, name="Tool agent", is_tool=True
    )
    AgentFactory(
        app=fake_app,
        ai_service=fake_ai_service,
        name="Code agent",
        enable_code_interpreter=True,
    )
    db.add(
        OCRAgent(
            name="ocr",
            description="",
            app_id=fake_app.app_id,
            service_id=fake_ai_service.service_id,
            vision_service_id=fake_ai_service.service_id,
            system_prompt="",
            has_memory=False,
            temperature=0.7,
        )
    )
    db.flush()
    from models.agent import AgentTool

    db.add(AgentTool(agent_id=agent.agent_id, tool_id=tool.agent_id))
    db.commit()
    options = client.get(f"{base}/input-channels/agent-options", headers=viewer).json()
    by_name = {o["name"]: o for o in options}
    assert set(by_name) == {"Support agent", "Tool agent", "Code agent"}
    assert by_name["Support agent"]["tool_kinds"] == ["agent_tools"]
    assert by_name["Code agent"]["tool_kinds"] == ["code_interpreter"]
    assert by_name["Tool agent"]["tool_kinds"] == []
    assert app_chat_agent not in {o["id"] for o in options}


# ------------------------------------------------------------------ delete and lock timeout


def test_delete_purges_the_channel_and_sets_a_local_lock_timeout(
    client, base, admin, agent, net, db
):
    cid = create(client, base, admin, agent)["id"]
    assert (
        client.delete(f"{base}/input-channels/{cid}", headers=admin).status_code == 204
    )
    assert db.query(InputChannel).count() == 0
    assert (
        db.execute(text("SHOW lock_timeout")).scalar() == "5s"
    )  # SET LOCAL of the purge transaction
    assert_error(
        client.delete(f"{base}/input-channels/{cid}", headers=admin),
        404,
        "INPUT_CHANNEL_NOT_FOUND",
    )


def test_delete_of_a_busy_channel_is_a_retryable_409(
    client, base, admin, agent, net, db, monkeypatch
):
    from services.input_channels import channel_service
    from services.input_channels.purge import ChannelPurgeBusyError

    cid = create(client, base, admin, agent)["id"]

    def busy(session, channel):
        raise ChannelPurgeBusyError

    monkeypatch.setattr(channel_service, "purge_channel", busy)
    assert_error(
        client.delete(f"{base}/input-channels/{cid}", headers=admin),
        409,
        "INPUT_CHANNEL_BUSY",
    )
    monkeypatch.undo()
    assert db.query(InputChannel).count() == 1


# ------------------------------------------------------------------ AC-4 output providers untouched


def test_output_providers_response_matches_the_phase1_golden(client, base, viewer):
    resp = client.get(f"{base}/output-providers", headers=viewer)
    assert resp.status_code == 200
    expected = json.loads(
        (FIXTURES / "output_providers_response.json").read_text(encoding="utf-8")
    )
    assert resp.json() == expected
