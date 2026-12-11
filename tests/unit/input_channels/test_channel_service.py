"""``InputChannelService`` rules with the real ``teams_bot`` provider, a fake repository and a simulated Entra.

No database: the repository is replaced by an in-memory fake that mimics the contract the service relies on
(flush-only writes, unique violations as ``IntegrityError`` with a SQLSTATE). The Entra token endpoint is
served by the ``Net`` helper of the Teams reply tests; nothing real is reached.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from connectors.registry import find_input_provider
from models.input_channel import InputChannel
from schemas.input_channel_schemas import InputChannelCreate, InputChannelUpdate
from services.conversation_service import ConversationService
from services.input_channels import api_errors as codes
from services.input_channels import channel_service as svc_module
from services.input_channels.api_errors import InputChannelError
from services.input_channels.channel_service import InputChannelService
from services.input_channels.purge import ChannelPurgeBusyError
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

from tests.unit.connectors.teams_bot.test_teams_bot_reply import (
    APP,
    SECRET,
    TENANT,
    Net,
)

OTHER_APP = "99999999-8888-7777-6666-555555555555"
OTHER_TENANT = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CONFIG = {"app_type": "single_tenant", "bot_app_id": APP, "bot_tenant_id": TENANT}
LEAK = "SUPER-LEAK-PROVIDER-TEXT"


class _Orig(Exception):
    def __init__(self, pgcode: str, constraint: str | None = None):
        super().__init__(LEAK)
        self.pgcode = pgcode
        self.diag = SimpleNamespace(constraint_name=constraint)


def operational(pgcode: str) -> OperationalError:
    return OperationalError("SELECT secret", {"p": LEAK}, _Orig(pgcode))


def integrity(pgcode: str, constraint: str | None = None) -> IntegrityError:
    return IntegrityError("INSERT", {}, _Orig(pgcode, constraint))


class FakeRepo:
    """In-memory stand-in for ``InputChannelRepository`` (same call shape as the service uses)."""

    def __init__(self) -> None:
        self.rows: dict[int, InputChannel] = {}
        self.app_of_agent = {1: 7}
        self.eligible = {1}
        self.cap_lock_count: int | None = (
            None  # overrides the count seen under the lock
        )
        self.create_error: IntegrityError | None = None
        self.lock_calls = 0
        self.calls: list[str] = []
        self.re_read_hook = None
        self.lock_error: DBAPIError | None = None
        self.for_update_calls = 0

    def get_for_app(self, db, app_id, channel_id, *, for_update=False):
        if for_update:
            self.for_update_calls += 1
            if self.lock_error is not None:
                raise self.lock_error
            if self.re_read_hook is not None:
                self.re_read_hook(self.rows[channel_id])
        row = self.rows.get(channel_id)
        return row if row is not None and row.app_id == app_id else None

    def list_for_app(self, db, app_id):
        return sorted(
            (r for r in self.rows.values() if r.app_id == app_id), key=lambda r: r.id
        )

    def agent_names(self, db, ids):
        return {i: f"agent-{i}" for i in ids}

    def name_exists(self, db, app_id, name, *, exclude_id=None):
        return any(
            r.app_id == app_id and r.name == name and r.id != exclude_id
            for r in self.rows.values()
        )

    def count_for_app(self, db, app_id):
        return sum(1 for r in self.rows.values() if r.app_id == app_id)

    def lock_app_and_count(self, db, app_id):
        self.lock_calls += 1
        if self.lock_error is not None:
            raise self.lock_error
        return (
            self.count_for_app(db, app_id)
            if self.cap_lock_count is None
            else self.cap_lock_count
        )

    def set_local_lock_timeout(self, db, value=None):
        self.calls.append("lock_timeout")
        return "0"

    def get_eligible_agent(self, db, app_id, agent_id):
        return object() if agent_id in self.eligible else None

    def create(self, db, channel):
        if self.create_error is not None:
            raise self.create_error
        channel.id = max(self.rows, default=0) + 1
        channel.created_at = channel.updated_at = NOW
        self.rows[channel.id] = channel
        return channel

    def save(self, db, channel):
        self.calls.append("save")
        return channel


class FakeDb:
    def __init__(self) -> None:
        self.new, self.dirty, self.deleted = [], [], []
        self.commits = 0
        self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def make_cfg(**over) -> InputChannelsConfig:
    base = get_input_channels_config()
    values = {**base.__dict__, "public_base_url": "https://bots.example.com", **over}
    return InputChannelsConfig(**values)


@pytest.fixture
def net(monkeypatch):
    find_input_provider("teams_bot").reset_caches()
    return Net(monkeypatch)


@pytest.fixture
def repo(monkeypatch):
    fake = FakeRepo()
    fake.cancelled = []
    monkeypatch.setattr(svc_module, "Repo", fake)

    # The event registry needs a real database (covered by tests/integration/input_channels): record the call.
    def record_cancel(db, channel_id):
        fake.calls.append("cancel")
        fake.cancelled.append(channel_id)
        return 0

    monkeypatch.setattr(svc_module, "cancel_queued_for_channel", record_cancel)
    return fake


@pytest.fixture
def db():
    return FakeDb()


@pytest.fixture
def service(db, repo):
    return InputChannelService(db, make_cfg())


def create_body(**over) -> InputChannelCreate:
    body = {
        "name": "Support bot",
        "provider_key": "teams_bot",
        "agent_id": 1,
        "public_config": dict(CONFIG),
        "credentials": {"client_secret": SECRET},
    }
    return InputChannelCreate(**{**body, **over})


def seed(repo, *, app_id=7, **over) -> InputChannel:
    from connectors.core.settings import normalize_credentials

    row = InputChannel(
        id=len(repo.rows) + 1,
        public_id="0f8fad5b-d9cb-469f-a165-70867728950e",
        app_id=app_id,
        agent_id=1,
        provider_key="teams_bot",
        provider_identity=APP,
        name=f"seed-{len(repo.rows)}",
        enabled=True,
        reply_language="en",
        public_config={**CONFIG, "allowed_tenant_ids": [TENANT]},
        created_by=3,
        created_at=NOW,
        updated_at=NOW,
    )
    row.credentials = normalize_credentials({"client_secret": SECRET})
    for key, value in over.items():
        setattr(row, key, value)
    repo.rows[row.id] = row
    return row


async def expect(coro, code: str) -> InputChannelError:
    with pytest.raises(InputChannelError) as caught:
        await coro
    assert caught.value.code == code
    return caught.value


# ------------------------------------------------------------------ create


@pytest.mark.asyncio
async def test_create_tests_the_connection_then_saves_once(service, repo, db, net):
    read = await service.create(7, create_body(), created_by=3)
    assert len(net.entra_requests()) == 1
    assert db.commits == 1
    assert read.has_credentials is True
    assert read.provider_supported is True
    assert read.provider_name == "Microsoft Teams (Azure Bot)"
    assert read.agent_name == "agent-1"
    assert (
        read.messaging_endpoint_url
        == f"https://bots.example.com/public/v1/channels/{read.public_id}/events"
    )
    assert read.messaging_endpoint_url.endswith(f"/channels/{read.public_id}/events")
    row = repo.rows[read.id]
    assert row.provider_identity == APP
    assert row.created_by == 3
    assert SECRET not in read.model_dump_json()


@pytest.mark.asyncio
async def test_create_requires_credentials_before_any_network(service, net):
    await expect(
        service.create(7, create_body(credentials=None), 3), codes.CREDENTIALS_REQUIRED
    )
    await expect(
        service.create(7, create_body(credentials={}), 3), codes.CREDENTIALS_REQUIRED
    )
    await expect(
        service.create(7, create_body(credentials={"client_secret": "  "}), 3),
        codes.CREDENTIALS_REQUIRED,
    )
    assert net.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {
            "app_type": "single_tenant",
            "bot_app_id": APP,
        },  # single tenant without tenant
        {
            "app_type": "single_tenant",
            "bot_app_id": "not-a-guid",
            "bot_tenant_id": TENANT,
        },
        {"app_type": "multi_tenant", "bot_app_id": APP, "extra": 1},
        {},
    ],
)
async def test_create_invalid_config_is_a_fixed_400_without_network(
    service, net, config
):
    error = await expect(
        service.create(7, create_body(public_config=config), 3), codes.INVALID_CONFIG
    )
    assert error.status_code == 400
    assert SECRET not in error.message
    assert net.seen == []


@pytest.mark.asyncio
async def test_create_unknown_provider_and_ineligible_agent(service, repo, net):
    await expect(
        service.create(7, create_body(provider_key="nope"), 3), codes.UNKNOWN_PROVIDER
    )
    repo.eligible = set()
    await expect(service.create(7, create_body(), 3), codes.INVALID_AGENT)
    assert net.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            401, json={"error": "invalid_client", "error_description": LEAK}
        ),
        httpx.Response(
            400,
            json={
                "error": "invalid_request",
                "error_codes": [90002],
                "error_description": LEAK,
            },
        ),
        httpx.Response(503, text=LEAK),
    ],
)
async def test_create_refuses_to_save_when_the_test_fails(
    service, repo, db, net, caplog, response
):
    caplog.set_level(logging.DEBUG)
    net.entra = lambda req: response
    error = await expect(
        service.create(7, create_body(), 3), codes.CONNECTION_TEST_FAILED
    )
    assert error.status_code == 400
    assert LEAK not in error.message and SECRET not in error.message
    assert LEAK not in caplog.text and SECRET not in caplog.text
    assert repo.rows == {} and db.commits == 0


@pytest.mark.asyncio
async def test_kill_switch_blocks_create_before_any_work(repo, db, net):
    service = InputChannelService(db, make_cfg(enabled=False))
    error = await expect(service.create(7, create_body(), 3), codes.DISABLED)
    assert error.status_code == 503
    assert net.seen == [] and db.commits == 0


@pytest.mark.asyncio
async def test_before_network_runs_first_and_can_stop_the_call(service, net):
    def deny():
        raise InputChannelError(codes.BUSY)

    await expect(service.create(7, create_body(), 3, before_network=deny), codes.BUSY)
    assert net.seen == []


@pytest.mark.asyncio
async def test_cap_precheck_refuses_without_network(repo, db, net):
    service = InputChannelService(db, make_cfg(max_channels_per_app=1))
    seed(repo)
    error = await expect(
        service.create(7, create_body(name="second"), 3), codes.LIMIT_REACHED
    )
    assert error.status_code == 409
    assert net.seen == []


@pytest.mark.asyncio
async def test_cap_is_rechecked_under_the_app_lock(repo, db, net):
    """A concurrent creation fills the App between the cheap pre-check and the locked count."""
    service = InputChannelService(db, make_cfg(max_channels_per_app=2))
    repo.cap_lock_count = 2
    await expect(service.create(7, create_body(), 3), codes.LIMIT_REACHED)
    assert repo.lock_calls == 1 and db.commits == 0 and db.rollbacks >= 1
    assert repo.rows == {}


@pytest.mark.asyncio
async def test_cap_counts_per_app(repo, db, net):
    service = InputChannelService(db, make_cfg(max_channels_per_app=1))
    seed(repo, app_id=8)  # another App's channel does not count
    await service.create(7, create_body(), 3)


@pytest.mark.asyncio
async def test_duplicate_name_in_the_app_is_a_409_before_network(service, repo, net):
    seed(repo, name="Support bot")
    await expect(service.create(7, create_body(), 3), codes.NAME_CONFLICT)
    assert net.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (integrity("23505", "uq_input_channel_app_name"), codes.NAME_CONFLICT),
        (
            integrity("23505", "uq_input_channel_provider_identity"),
            codes.IDENTITY_CONFLICT,
        ),
        (integrity("23505", "uq_input_channel_public_id"), codes.IDENTITY_CONFLICT),
        (integrity("23503", "input_channel_agent_id_fkey"), codes.INVALID_AGENT),
    ],
)
async def test_integrity_errors_roll_back_and_map(service, repo, db, net, error, code):
    repo.create_error = error
    raised = await expect(service.create(7, create_body(), 3), code)
    assert db.rollbacks >= 1 and db.commits == 0
    assert LEAK not in raised.message
    assert raised.__cause__ is None and raised.__suppress_context__


@pytest.mark.asyncio
async def test_identity_conflict_message_does_not_say_which_key_or_app(
    service, repo, net
):
    repo.create_error = integrity("23505", "uq_input_channel_provider_identity")
    first = await expect(service.create(7, create_body(), 3), codes.IDENTITY_CONFLICT)
    repo.create_error = integrity("23505", "uq_input_channel_public_id")
    second = await expect(service.create(7, create_body(), 3), codes.IDENTITY_CONFLICT)
    assert first.message == second.message
    for word in ("app", "identity", "bot", "uq_", "provider"):
        assert word not in first.message.lower().replace("this channel", "")


# ------------------------------------------------------------------ update


@pytest.mark.asyncio
async def test_patch_without_config_changes_needs_no_network(service, repo, db, net):
    row = seed(repo)
    read = await service.update(
        7, row.id, InputChannelUpdate(name="renamed", reply_language="es")
    )
    assert read.name == "renamed" and read.reply_language == "es"
    assert net.seen == [] and db.commits == 1


@pytest.mark.asyncio
async def test_patch_keeps_credentials_when_omitted(service, repo, net):
    from connectors.core.settings import read_credentials

    row = seed(repo)
    await service.update(
        7,
        row.id,
        InputChannelUpdate(public_config={**CONFIG, "allowed_tenant_ids": [TENANT]}),
    )
    assert read_credentials(row.credentials) == {"client_secret": SECRET}
    assert net.seen == []  # same account and tenant: nothing to re-test


@pytest.mark.asyncio
async def test_patch_changing_the_bot_app_id_needs_new_credentials(service, repo, net):
    row = seed(repo)
    cfg = {**CONFIG, "bot_app_id": OTHER_APP, "allowed_tenant_ids": [TENANT]}
    await expect(
        service.update(7, row.id, InputChannelUpdate(public_config=cfg)),
        codes.CREDENTIALS_REQUIRED,
    )
    assert net.seen == []
    assert row.public_config["bot_app_id"] == APP


@pytest.mark.asyncio
async def test_patch_changing_the_bot_app_id_with_credentials_tests_and_saves(
    service, repo, net
):
    from connectors.core.settings import read_credentials

    row = seed(repo)
    cfg = {**CONFIG, "bot_app_id": OTHER_APP, "allowed_tenant_ids": [TENANT]}
    await service.update(
        7,
        row.id,
        InputChannelUpdate(
            public_config=cfg, credentials={"client_secret": "another-secret-1"}
        ),
    )
    assert len(net.entra_requests()) == 1
    assert row.provider_identity == OTHER_APP
    assert read_credentials(row.credentials) == {"client_secret": "another-secret-1"}


@pytest.mark.asyncio
async def test_patch_changing_the_tenant_tests_the_connection_without_new_secret(
    service, repo, net
):
    row = seed(repo)
    cfg = {
        **CONFIG,
        "bot_tenant_id": OTHER_TENANT,
        "allowed_tenant_ids": [OTHER_TENANT],
    }
    await service.update(7, row.id, InputChannelUpdate(public_config=cfg))
    assert len(net.entra_requests()) == 1
    assert row.public_config["bot_tenant_id"] == OTHER_TENANT


@pytest.mark.asyncio
async def test_patch_to_a_tenant_that_does_not_exist_is_refused_and_not_saved(
    service, repo, db, net
):
    row = seed(repo)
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
    error = await expect(
        service.update(7, row.id, InputChannelUpdate(public_config=cfg)),
        codes.CONNECTION_TEST_FAILED,
    )
    assert LEAK not in error.message
    assert row.public_config["bot_tenant_id"] == TENANT and db.commits == 0


@pytest.mark.asyncio
async def test_patch_changing_only_the_allowed_tenants_needs_no_test(
    service, repo, net
):
    row = seed(repo)
    cfg = {**CONFIG, "allowed_tenant_ids": [TENANT, OTHER_TENANT]}
    await service.update(7, row.id, InputChannelUpdate(public_config=cfg))
    assert net.seen == []
    assert row.public_config["allowed_tenant_ids"] == [TENANT, OTHER_TENANT]


@pytest.mark.asyncio
async def test_patch_replacing_the_secret_tests_it(service, repo, net):
    row = seed(repo)
    net.entra = lambda req: httpx.Response(401, json={"error": "invalid_client"})
    await expect(
        service.update(
            7,
            row.id,
            InputChannelUpdate(credentials={"client_secret": "wrong-secret-1"}),
        ),
        codes.CONNECTION_TEST_FAILED,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [None, {}, {"client_secret": None}, {"client_secret": ""}, {"client_secret": " "}],
)
async def test_patch_cannot_clear_the_secret(service, repo, net, credentials):
    row = seed(repo)
    await expect(
        service.update(7, row.id, InputChannelUpdate(credentials=credentials)),
        codes.CREDENTIALS_REQUIRED,
    )
    assert net.seen == []


@pytest.mark.asyncio
async def test_patch_unknown_channel_or_other_app_is_404(service, repo, net):
    row = seed(repo, app_id=8)
    error = await expect(
        service.update(7, row.id, InputChannelUpdate(name="x")), codes.NOT_FOUND
    )
    assert error.status_code == 404


@pytest.mark.asyncio
async def test_patch_agent_must_be_eligible_and_name_free(service, repo, net):
    row = seed(repo)
    seed(repo, name="taken")
    repo.eligible = {1}
    await expect(
        service.update(7, row.id, InputChannelUpdate(agent_id=2)), codes.INVALID_AGENT
    )
    await expect(
        service.update(7, row.id, InputChannelUpdate(name="taken")), codes.NAME_CONFLICT
    )
    await service.update(
        7, row.id, InputChannelUpdate(name=row.name, agent_id=1)
    )  # unchanged values are fine


@pytest.mark.asyncio
async def test_kill_switch_blocks_enabling_and_tests_but_not_disabling(repo, db, net):
    service = InputChannelService(db, make_cfg(enabled=False))
    row = seed(repo, enabled=False)
    await expect(
        service.update(7, row.id, InputChannelUpdate(enabled=True)), codes.DISABLED
    )
    cfg = {
        **CONFIG,
        "bot_tenant_id": OTHER_TENANT,
        "allowed_tenant_ids": [OTHER_TENANT],
    }
    await expect(
        service.update(7, row.id, InputChannelUpdate(public_config=cfg)), codes.DISABLED
    )
    row.enabled = True
    read = await service.update(7, row.id, InputChannelUpdate(enabled=False))
    assert read.enabled is False and net.seen == []


@pytest.mark.asyncio
async def test_only_disabling_cancels_the_queued_events_in_the_same_transaction(service, repo, db, net):
    row = seed(repo)
    db.commit = lambda: repo.calls.append("commit")
    await service.update(7, row.id, InputChannelUpdate(name="renamed"))
    assert repo.cancelled == []
    repo.calls.clear()
    read = await service.update(7, row.id, InputChannelUpdate(enabled=False))
    assert read.enabled is False and repo.cancelled == [row.id]
    # Bounded waits first, then the channel UPDATE, then the cancellation, then ONE commit (same transaction).
    assert repo.calls == ["lock_timeout", "save", "cancel", "commit"]


@pytest.mark.asyncio
async def test_concurrent_change_during_the_network_wait_is_refused(
    service, repo, db, net
):
    row = seed(repo)

    def meanwhile(current):
        current.name = "changed by someone else"

    repo.re_read_hook = meanwhile
    cfg = {
        **CONFIG,
        "bot_tenant_id": OTHER_TENANT,
        "allowed_tenant_ids": [OTHER_TENANT],
    }
    error = await expect(
        service.update(7, row.id, InputChannelUpdate(public_config=cfg)), codes.CHANGED
    )
    assert error.status_code == 409 and db.commits == 0
    assert row.public_config["bot_tenant_id"] == TENANT


@pytest.mark.asyncio
async def test_unregistered_provider_row_can_be_renamed_and_disabled_only(
    service, repo, net
):
    row = seed(repo, provider_key="retired_provider")
    read = await service.update(
        7, row.id, InputChannelUpdate(name="legacy", enabled=False)
    )
    assert read.provider_supported is False and read.provider_name is None
    await expect(
        service.update(7, row.id, InputChannelUpdate(enabled=True)),
        codes.UNKNOWN_PROVIDER,
    )
    await expect(
        service.update(7, row.id, InputChannelUpdate(public_config=dict(CONFIG))),
        codes.UNKNOWN_PROVIDER,
    )


def test_update_schema_distinguishes_omitted_from_null():
    assert InputChannelUpdate().model_fields_set == set()
    assert InputChannelUpdate(credentials=None).model_fields_set == {"credentials"}
    for field in ("name", "agent_id", "enabled", "reply_language", "public_config"):
        with pytest.raises(ValueError):
            InputChannelUpdate(**{field: None})


# ------------------------------------------------------------- list, test, delete


def test_list_marks_unsupported_providers_and_reports_flags(repo, db, monkeypatch):
    seed(repo)
    seed(repo, provider_key="retired_provider")
    monkeypatch.setattr(svc_module.workflow_port, "is_available", lambda: True)
    result = InputChannelService(db, make_cfg()).list(7)
    assert result.enabled is True and result.processing_available is True
    assert [i.provider_supported for i in result.items] == [True, False]
    assert all(i.has_credentials for i in result.items)
    monkeypatch.setattr(svc_module.workflow_port, "is_available", lambda: False)
    assert (
        InputChannelService(db, make_cfg(enabled=False)).list(7).processing_available
        is False
    )


def test_endpoint_url_never_uses_the_request_host(monkeypatch):
    from services.input_channels.dto import messaging_endpoint_url

    monkeypatch.delenv("FRONTEND_URL", raising=False)
    assert messaging_endpoint_url("abc", make_cfg(public_base_url=None)) is None
    monkeypatch.setenv("FRONTEND_URL", "https://front.example.com/")
    assert messaging_endpoint_url("abc", make_cfg(public_base_url=None)) == (
        "https://front.example.com/public/v1/channels/abc/events"
    )
    assert (
        messaging_endpoint_url("abc", make_cfg())
        == "https://bots.example.com/public/v1/channels/abc/events"
    )


@pytest.mark.asyncio
async def test_test_returns_a_fixed_status_without_echo(service, repo, db, net):
    row = seed(repo)
    calls = []
    assert (
        await service.test(7, row.id, before_network=lambda: calls.append(1))
    ).status == "ok"
    net.entra = lambda req: httpx.Response(
        401, json={"error": "invalid_client", "error_description": LEAK}
    )
    result = await service.test(7, row.id)
    assert result.status == "invalid_credentials"
    assert (
        LEAK not in result.model_dump_json() and SECRET not in result.model_dump_json()
    )
    assert calls == [1]
    assert net.connector_requests() == []  # never the Teams connector


@pytest.mark.asyncio
async def test_test_requires_the_switch_and_a_registered_provider(repo, db, net):
    row = seed(repo)
    await expect(
        InputChannelService(db, make_cfg(enabled=False)).test(7, row.id), codes.DISABLED
    )
    legacy = seed(repo, provider_key="retired_provider")
    await expect(
        InputChannelService(db, make_cfg()).test(7, legacy.id), codes.UNKNOWN_PROVIDER
    )
    await expect(InputChannelService(db, make_cfg()).test(7, 999), codes.NOT_FOUND)
    assert net.seen == []


@pytest.mark.asyncio
async def test_delete_hands_the_threads_to_the_cleanup_from_the_event_loop(
    service, repo, monkeypatch
):
    """Checkpoint deletion is loop-bound: it must be scheduled with the main loop running, never via asyncio.run
    from a worker thread (that would drive the shared checkpointer pool from a foreign loop)."""
    import asyncio
    import threading

    row = seed(repo)
    seen = {}
    main_thread = threading.get_ident()
    monkeypatch.setattr(
        svc_module,
        "purge_channel",
        lambda db, channel: (
            seen.update(purge_thread=threading.get_ident()) or [(1, "thread-a")]
        ),
    )

    def hand_over(items):
        seen["items"] = list(items)
        seen["loop"] = (
            asyncio.get_running_loop()
        )  # raises RuntimeError without a running loop
        seen["thread"] = threading.get_ident()

    monkeypatch.setattr(
        ConversationService,
        "delete_thread_histories_in_background",
        staticmethod(hand_over),
    )
    await service.delete(7, row.id)
    assert seen["items"] == [(1, "thread-a")]
    assert seen["loop"] is asyncio.get_running_loop() and seen["thread"] == main_thread
    assert (
        seen["purge_thread"] != main_thread
    )  # the blocking purge ran in a worker thread


@pytest.mark.asyncio
async def test_delete_maps_a_busy_purge_to_a_retryable_409(service, repo, monkeypatch):
    row = seed(repo)

    def busy(db, channel):
        raise ChannelPurgeBusyError

    monkeypatch.setattr(svc_module, "purge_channel", busy)
    with pytest.raises(InputChannelError) as caught:
        await service.delete(7, row.id)
    assert caught.value.code == codes.BUSY and caught.value.status_code == 409
    assert caught.value.__suppress_context__


@pytest.mark.asyncio
async def test_delete_works_with_the_kill_switch_off_and_404s_foreign_channels(
    repo, db, monkeypatch
):
    service = InputChannelService(db, make_cfg(enabled=False))
    own, foreign = seed(repo), seed(repo, app_id=8)
    monkeypatch.setattr(svc_module, "purge_channel", lambda db, channel: [])
    await service.delete(7, own.id)
    with pytest.raises(InputChannelError) as caught:
        await service.delete(7, foreign.id)
    assert caught.value.code == codes.NOT_FOUND


@pytest.mark.asyncio
async def test_create_and_update_go_through_the_offload_path_with_a_stub_provider(
    repo, db, monkeypatch
):
    """The real ``_offload`` (worker threads) end to end, with a provider double and no network."""
    import threading
    from types import SimpleNamespace

    from connectors.core.inbound_types import ConnectionTestResult, ConnectionTestStatus

    threads = set()

    class Stub:
        descriptor = SimpleNamespace(
            name="Stub",
            inbound=SimpleNamespace(
                credential_bound_fields=("bot_app_id",), connection_test_fields=()
            ),
        )

        def provider_identity(self, settings):
            return "stub-identity"

        async def test_connection(self, settings, scope=None):
            threads.add(threading.get_ident())
            return ConnectionTestResult(ConnectionTestStatus.OK)

    stub = Stub()
    from services.input_channels import config_change, connection_test

    for module in (svc_module, config_change, connection_test):
        monkeypatch.setattr(
            module, "find_input_provider", lambda key: stub, raising=False
        )
    monkeypatch.setattr(
        config_change,
        "parse_input_channel_settings",
        lambda key, cfg, creds: svc_settings(cfg, creds),
    )
    service = InputChannelService(db, make_cfg())
    main = threading.get_ident()
    read = await service.create(
        7,
        create_body(provider_key="stub", public_config={"bot_app_id": "x"}),
        created_by=3,
    )
    assert (
        read.name == "Support bot"
        and repo.rows[read.id].provider_identity == "stub-identity"
    )
    changed = await service.update(7, read.id, InputChannelUpdate(name="renamed"))
    assert changed.name == "renamed"
    assert threads == {
        main
    }  # the provider call runs on the event loop, not in a worker


def svc_settings(public_config, credentials):
    class _Settings:
        def public_config_json(self):
            return dict(public_config)

        def credentials_json(self):
            return dict(credentials)

    return _Settings()


# ------------------------------------------------- fix round 1: locks, secrets, timeouts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pgcode", "code"),
    [("55P03", codes.BUSY), ("40P01", codes.BUSY), ("08006", codes.INTERNAL_ERROR)],
)
async def test_database_errors_under_the_app_lock_map_to_fixed_errors(
    service, repo, db, net, pgcode, code
):
    repo.lock_error = operational(pgcode)
    error = await expect(service.create(7, create_body(), 3), code)
    assert db.rollbacks >= 1 and db.commits == 0
    assert LEAK not in error.message and SECRET not in error.message
    assert error.__cause__ is None and error.__suppress_context__


@pytest.mark.asyncio
async def test_a_lock_timeout_on_the_patch_reread_is_a_retryable_409(
    service, repo, net
):
    row = seed(repo)
    repo.lock_error = operational("55P03")
    cfg = {**CONFIG, "allowed_tenant_ids": [TENANT, OTHER_TENANT]}
    error = await expect(
        service.update(7, row.id, InputChannelUpdate(public_config=cfg)), codes.BUSY
    )
    assert error.status_code == 409


@pytest.mark.asyncio
async def test_patch_of_config_agent_or_credentials_always_rereads_under_a_lock(
    service, repo, db, net
):
    row = seed(repo)
    repo.eligible = {1, 2}
    await service.update(
        7, row.id, InputChannelUpdate(agent_id=2)
    )  # no probe on this path
    assert repo.for_update_calls == 1 and net.seen == []
    await service.update(
        7, row.id, InputChannelUpdate(name="plain rename")
    )  # not a config change: no lock
    assert repo.for_update_calls == 1


@pytest.mark.asyncio
async def test_concurrent_change_without_a_probe_is_refused_and_rolled_back(
    service, repo, db, net
):
    row = seed(repo)
    repo.eligible = {1, 2}
    repo.re_read_hook = lambda current: (
        setattr(current, "agent_id", 1) or setattr(current, "name", "other")
    )
    await expect(
        service.update(7, row.id, InputChannelUpdate(agent_id=2)), codes.CHANGED
    )
    assert db.rollbacks >= 1 and db.commits == 0


@pytest.mark.asyncio
async def test_enabling_an_enabled_channel_under_the_kill_switch_is_a_no_op_not_a_503(
    repo, db, net
):
    service = InputChannelService(db, make_cfg(enabled=False))
    row = seed(repo, enabled=True)
    read = await service.update(
        7, row.id, InputChannelUpdate(enabled=True, name="still works")
    )
    assert read.enabled is True and read.name == "still works"


def test_request_secrets_never_appear_in_repr_or_str():
    for model in (
        create_body(),
        InputChannelUpdate(credentials={"client_secret": SECRET}),
    ):
        assert SECRET not in repr(model) and SECRET not in str(model)
        assert "credentials" not in repr(model)
        assert SECRET not in model.model_dump_json(exclude={"credentials"})


@pytest.mark.asyncio
async def test_provider_test_has_an_overall_timeout(monkeypatch):
    import asyncio

    from connectors.core.inbound_types import ConnectionTestStatus
    from services.input_channels import connection_test

    class Hanging:
        async def test_connection(self, settings, scope=None):
            await asyncio.sleep(30)

    monkeypatch.setattr(connection_test, "TEST_TIMEOUT_S", 0.05)
    status = await connection_test.run_connection_test(Hanging(), object())
    assert status is ConnectionTestStatus.NETWORK_ERROR


def test_availability_probe_only_swallows_import_errors_quietly(monkeypatch):
    import sys
    import types

    from services.input_channels import workflow_port

    module = types.ModuleType("scheduling.periodic_agent_task")

    def broken():
        raise RuntimeError(LEAK)

    module.dbos_running = broken
    monkeypatch.setitem(sys.modules, "scheduling.periodic_agent_task", module)
    monkeypatch.setattr(workflow_port, "_logged_unexpected", False)
    logged: list = []
    monkeypatch.setattr(
        workflow_port.logger, "warning", lambda *args: logged.append(args)
    )
    assert (
        workflow_port.is_available() is False and workflow_port.is_available() is False
    )
    assert len(logged) == 1 and LEAK not in str(logged)
    monkeypatch.setitem(
        sys.modules, "scheduling.periodic_agent_task", None
    )  # import raises ImportError
    assert workflow_port.is_available() is False


def test_provider_budget_is_per_app_and_user_and_also_per_user_across_apps():
    from routers.controls.rate_limit import RateLimitExceededError
    from routers.internal.input_channels import _spend_test_budget
    from services.rate_limit_service import rate_limit_service

    rate_limit_service.reset_for_tests()
    try:
        auth = SimpleNamespace(identity=SimpleNamespace(id="u-1"))
        cfg = make_cfg(
            test_rate_limit_per_minute=2
        )  # per (App, user): 2; per user: 2 * 3 = 6
        for app_id in (1, 2, 3):
            consume = _spend_test_budget(app_id, auth, cfg)
            consume()
            consume()
            with pytest.raises(RateLimitExceededError) as per_app:
                consume()  # the per (App, user) key is spent
            assert (
                per_app.value.status_code == 429
                and per_app.value.error_code == codes.RATE_LIMITED
            )
        # Each App used its 2 calls = 6 calls of the user, plus the three refused ones never reach the second key.
        with pytest.raises(RateLimitExceededError):
            _spend_test_budget(
                4, auth, cfg
            )()  # a fresh App, but the user-level budget is gone
        other = SimpleNamespace(identity=SimpleNamespace(id="u-2"))
        _spend_test_budget(4, other, cfg)()  # budgets are not shared between users
    finally:
        rate_limit_service.reset_for_tests()
