"""TeamsBotProvider wired into the inbound contract: AC-2, AC-3, AC-4, AC-6, AC-48 and the settings union."""

import asyncio
import gc
import json
import socket
import time
import weakref

import httpx
import pytest
from connectors import registry
from connectors.core.contracts import Direction
from connectors.core.inbound import RawInboundRequest
from connectors.core.inbound_types import (
    ConnectionTestStatus,
    InboundAuthError,
    InboundEventKind,
    InboundScope,
    InboundUnavailableError,
    ReplyResult,
    ReplyStatus,
)
from connectors.core.registry import InboundProviderNotFoundError
from connectors.providers.teams_bot.auth import KeySource
from connectors.providers.teams_bot.config import (
    TeamsBotPublicConfig,
    parse_teams_bot_settings,
)
from connectors.providers.teams_bot.constants import (
    ENTRA_KEY_DOWNLOADS_PER_MINUTE,
    ENTRA_KEY_DOWNLOADS_RESERVED,
)
from connectors.providers.teams_bot.provider import (
    ENTRA_CACHE_MAX_ENTRIES,
    TeamsBotProvider,
    _DownloadBudget,
)

from tests.support.connectors import teams_bot_fakes as tb

from ..conformance.env import make_env
from ..conformance.kits.teams_bot import TeamsBotKit

SCOPE = InboundScope(app_id=1, channel_id=1)
MULTI = {
    "app_type": "multi_tenant",
    "bot_app_id": tb.APP_ID,
    "allowed_tenant_ids": [tb.TENANT_ID],
}


class Rig:
    def __init__(self, monkeypatch):
        self.env = make_env(monkeypatch)
        self.kit = TeamsBotKit()
        self.kit.install(self.env)
        self.provider = registry.get_input_provider("teams_bot")
        example = self.provider.example_channel()
        self.settings = self.provider.parse_channel_settings(
            example.public_config, example.credentials
        )
        self.fake = self.kit.fake
        self.seen = self.env.mock_http(
            lambda r: self.fake.handle(r) or httpx.Response(599)
        )

    def request(self, token: str, body: dict | None = None) -> RawInboundRequest:
        payload = json.dumps(tb.activity() if body is None else body).encode()
        return RawInboundRequest(
            "POST", "/teams", {"Authorization": f"Bearer {token}"}, {}, payload
        )

    async def verify(self, token: str, settings=None, body: dict | None = None):
        return await self.provider.verify(
            self.request(token, body), settings or self.settings, SCOPE
        )

    async def rejected(self, token: str, settings=None) -> None:
        with pytest.raises(InboundAuthError):
            await self.verify(token, settings)

    def downloads(self, host: str) -> list[tuple[str, str, str]]:
        return self.fake.hosts(host)


@pytest.fixture
def rig(monkeypatch):
    return Rig(monkeypatch)


def multi_settings(rig):
    return rig.provider.parse_channel_settings(MULTI, {"client_secret": tb.SECRET})


@pytest.mark.asyncio
async def test_valid_token_verifies_and_parses_the_body(rig):
    verified = await rig.verify(tb.make_token())
    message = rig.provider.parse(verified, scope=SCOPE)
    assert message.kind is InboundEventKind.MESSAGE and message.reply_ref is not None
    assert message.text == tb.activity()["text"]


@pytest.mark.asyncio
async def test_claims_are_identity_only_and_never_carry_the_message(rig):
    text = "message-content-marker-4e7a"
    verified = await rig.verify(tb.make_token(), body=tb.activity(text=text))
    assert set(verified.claims) == {"iss", "aud", "kid", "serviceUrl"}
    for rendered in (
        repr(verified),
        str(verified),
        repr(dict(verified.claims)),
        json.dumps(dict(verified.claims)),
    ):
        assert text not in rendered
    assert rig.provider.parse(verified, scope=SCOPE).text == text


@pytest.mark.asyncio
async def test_invalid_body_in_parse_is_a_clean_value_error(rig, monkeypatch):
    verified = await rig.verify(tb.make_token())

    class Stub:
        request = RawInboundRequest("POST", "/t", {}, {}, b'{"a": 1, "a": 2}')

    for body in (b'{"a": 1, "a": 2}', b"[]", b"\xff", b"[" * 10_000 + b"]" * 10_000):
        Stub.request = RawInboundRequest("POST", "/t", {}, {}, body)
        with pytest.raises(ValueError):
            rig.provider._parse_verified(Stub)
    monkeypatch.setattr(
        "connectors.providers.teams_bot.provider.load_activity_body",
        lambda body: (_ for _ in ()).throw(ValueError("x")),
    )
    with pytest.raises(ValueError, match="Malformed inbound payload"):
        rig.provider.parse(verified, scope=SCOPE)


@pytest.mark.asyncio
async def test_duplicate_json_keys_are_rejected_by_verify(rig):
    body = (
        b'{"type": "message", "type": "typing", "channelId": "msteams", "serviceUrl": "'
        + tb.SERVICE_URL.encode()
        + b'"}'
    )
    raw = RawInboundRequest(
        "POST", "/t", {"Authorization": f"Bearer {tb.make_token()}"}, {}, body
    )
    with pytest.raises(InboundAuthError):
        await rig.provider.verify(raw, rig.settings, SCOPE)


# ---- AC-2: no synchronous network I/O on the event loop ---------------------------------------
@pytest.mark.asyncio
async def test_warm_cache_verifies_without_any_socket_or_dns(rig, monkeypatch):
    await rig.verify(tb.make_token())  # warms the Bot Framework key cache

    def forbidden(*args, **kwargs):
        raise AssertionError("synchronous network I/O attempted")

    # Scope the patches so they are undone before fixture teardown: on Windows,
    # asyncio's socketpair() connects to 127.0.0.1 during loop shutdown.
    count = len(rig.seen)
    with monkeypatch.context() as patched:
        patched.setattr(socket, "getaddrinfo", forbidden)
        patched.setattr(socket, "create_connection", forbidden)
        patched.setattr(socket.socket, "connect", forbidden)
        assert await rig.verify(tb.make_token()) is not None
    assert len(rig.seen) == count


@pytest.mark.asyncio
async def test_cold_cache_with_failing_download_is_unavailable_not_an_auth_error(rig):
    """Keys that cannot be downloaded say nothing about the request: a retryable signal, not a rejection."""
    rig.fake.fail_keys = True
    with pytest.raises(InboundUnavailableError) as exc:
        await rig.verify(tb.make_token())
    assert not isinstance(exc.value, InboundAuthError)
    assert str(exc.value) == "inbound verification temporarily unavailable"
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


# ---- AC-6: verification end to end --------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_kwargs",
    [
        {"key_name": "wrong"},  # bad signature
        {"audience": tb.OTHER_APP_ID},  # wrong audience
        {
            "service_url": "https://smba.trafficmanager.net/other/"
        },  # serviceUrl differs from the activity
        {"service_url": None},
        {"expires_in": -3600},
    ],
)
async def test_invalid_tokens_are_rejected(rig, token_kwargs):
    await rig.rejected(tb.make_token(**token_kwargs))


@pytest.mark.asyncio
async def test_unknown_kid_causes_at_most_one_download(rig):
    for _ in range(3):
        await rig.rejected(tb.make_token(kid="unknown-kid"))
    keys = [r for r in rig.downloads(tb.BF_HOST) if r[2] == tb.BF_JWKS_PATH]
    assert len(keys) == 1


@pytest.mark.asyncio
async def test_garbage_and_missing_authorization_download_nothing(rig):
    for header in ("Bearer not-a-jwt", "Basic abc", "Bearer "):
        raw = RawInboundRequest("POST", "/t", {"Authorization": header}, {}, b"{}")
        with pytest.raises(InboundAuthError):
            await rig.provider.verify(raw, rig.settings, SCOPE)
    with pytest.raises(InboundAuthError):
        await rig.provider.verify(
            RawInboundRequest("POST", "/t", {}, {}, b"{}"), rig.settings, SCOPE
        )
    assert rig.fake.requests == []


# ---- AC-48: issuer selects the key source ---------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True])
async def test_entra_token_of_the_bot_tenant_uses_only_the_entra_keys(rig, v2):
    token = tb.make_token(issuer=tb.entra_issuer(v2=v2), tid=tb.TENANT_ID)
    assert await rig.verify(token) is not None
    assert rig.downloads(tb.BF_HOST) == []
    assert rig.downloads(tb.ENTRA_HOST) == [
        (tb.ENTRA_HOST, "GET", f"/{tb.TENANT_ID}/discovery/v2.0/keys")
    ]


@pytest.mark.asyncio
async def test_entra_token_with_a_foreign_tid_is_rejected_using_only_the_bot_tenant_keys(
    rig,
):
    await rig.rejected(
        tb.make_token(issuer=tb.entra_issuer(v2=True), tid=tb.OTHER_TENANT_ID)
    )
    assert {path for _, _, path in rig.fake.requests} <= {
        f"/{tb.TENANT_ID}/discovery/v2.0/keys"
    }


@pytest.mark.asyncio
async def test_other_tenant_issuer_makes_no_request_at_all(rig):
    await rig.rejected(
        tb.make_token(
            issuer=tb.entra_issuer(tb.OTHER_TENANT_ID), tid=tb.OTHER_TENANT_ID
        )
    )
    assert rig.fake.requests == []


@pytest.mark.asyncio
async def test_entra_issuer_on_a_multi_tenant_channel_is_rejected_without_network(rig):
    await rig.rejected(
        tb.make_token(issuer=tb.entra_issuer(), tid=tb.TENANT_ID), multi_settings(rig)
    )
    assert rig.fake.requests == []


@pytest.mark.asyncio
async def test_multi_tenant_channel_accepts_bot_framework_tokens(rig):
    assert await rig.verify(tb.make_token(), multi_settings(rig)) is not None


@pytest.mark.asyncio
async def test_keys_of_the_other_source_are_never_accepted(rig):
    # Bot Framework issuer signed by an Entra key, and Entra issuer signed by a Bot Framework key.
    await rig.rejected(tb.make_token(key_name="entra", kid=tb.ENTRA_KID))
    await rig.rejected(
        tb.make_token(
            issuer=tb.entra_issuer(), tid=tb.TENANT_ID, key_name="bf", kid=tb.BF_KID
        )
    )


@pytest.mark.asyncio
async def test_bot_framework_key_without_msteams_endorsement_is_refused(
    rig, monkeypatch
):
    monkeypatch.setattr(
        tb,
        "bot_framework_jwks",
        lambda: {"keys": [tb.jwk("bf", tb.BF_KID, endorsements=["webchat"])]},
    )
    await rig.rejected(tb.make_token())


def test_entra_key_caches_are_per_configured_tenant_and_bounded(rig, monkeypatch):
    monkeypatch.setattr(
        "connectors.providers.teams_bot.provider.ENTRA_CACHE_MAX_ENTRIES", 2
    )
    provider = rig.provider

    def cfg(tenant: str) -> TeamsBotPublicConfig:
        return TeamsBotPublicConfig(
            app_type="single_tenant", bot_app_id=tb.APP_ID, bot_tenant_id=tenant
        )

    tenants = [f"0000000{i}-0000-4000-8000-000000000000" for i in range(3)]
    caches = [provider._keys_cache(KeySource.ENTRA, cfg(t)) for t in tenants]
    assert len({id(c) for c in caches}) == 3
    assert len(provider._entra_keys) == 2 and tenants[0] not in provider._entra_keys
    assert provider._keys_cache(KeySource.ENTRA, cfg(tenants[2])) is caches[2]
    assert (
        provider._keys_cache(KeySource.ENTRA, cfg(tenants[0])) is not caches[0]
    )  # evicted: a new cache object
    assert (
        provider._keys_cache(KeySource.BOT_FRAMEWORK, cfg(tenants[0]))
        is provider._bot_framework_keys
    )


# ---- provider surface ----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_test_connection_uses_the_token_probe(rig):
    result = await rig.provider.test_connection(rig.settings)
    assert result.status is ConnectionTestStatus.OK
    rig.fake.reject_credentials = True
    assert (
        await rig.provider.test_connection(rig.settings)
    ).status is ConnectionTestStatus.INVALID_CREDENTIALS


def test_identity_and_credential_bound_fields(rig):
    assert rig.provider.provider_identity(rig.settings) == tb.APP_ID
    assert rig.provider.descriptor.inbound.credential_bound_fields == ("bot_app_id",)
    assert rig.provider.descriptor.inbound.connection_test_fields == ("app_type", "bot_tenant_id")


def test_describe_config_lists_the_secret_and_the_example_parses(rig):
    description = rig.provider.describe_config()
    assert [(f.name, f.required) for f in description.credential_fields] == [
        ("client_secret", True)
    ]
    assert "bot_app_id" in description.public_config_schema["properties"]


# ---- AC-3 / AC-4: registry ----------------------------------------------------------------------
def test_registry_returns_the_registered_instance():
    provider = registry.get_input_provider("teams_bot")
    assert isinstance(provider, TeamsBotProvider)
    assert registry.find_input_provider("teams_bot") is provider
    assert provider in registry.list_input_providers()


def test_unknown_input_providers():
    with pytest.raises(InboundProviderNotFoundError):
        registry.get_input_provider("webhook")  # outbound only
    assert registry.find_input_provider("x") is None
    assert registry.find_input_provider(None) is None


def test_teams_bot_stays_out_of_the_outbound_lists():
    keys = {p.descriptor.key for p in registry.list_output_providers()}
    assert "teams_bot" not in keys and {"teams_workflow", "webhook"} <= keys
    assert (
        Direction.OUTBOUND
        not in registry.get_input_provider("teams_bot").descriptor.directions
    )
    assert registry.get_input_provider("teams_bot").descriptor.outbound is None
    assert "teams_bot" in registry.registered_keys()


# ---- global Entra download budget (item: LRU eviction must not reset the throttle) ------------------------------
@pytest.mark.asyncio
async def test_rotating_over_more_tenants_than_the_lru_cannot_exceed_the_download_budget(
    rig,
):
    rig.fake.any_tenant = True
    provider = rig.provider
    frozen = _DownloadBudget(ENTRA_KEY_DOWNLOADS_PER_MINUTE, clock=lambda: 0.0)
    provider._entra_budget = frozen
    tenants = [
        f"{i:08x}-0000-4000-8000-000000000000"
        for i in range(ENTRA_CACHE_MAX_ENTRIES + 1)
    ]
    channels = [
        provider.parse_channel_settings(
            {"app_type": "single_tenant", "bot_app_id": tb.APP_ID, "bot_tenant_id": t},
            {"client_secret": tb.SECRET},
        )
        for t in tenants
    ]
    tokens = [tb.make_token(issuer=tb.entra_issuer(t), tid=t) for t in tenants]
    accepted = 0
    for _ in range(2):
        for settings, token in zip(channels, tokens, strict=True):
            try:
                await rig.verify(token, settings)
                accepted += 1
            except (InboundAuthError, InboundUnavailableError):
                pass  # over budget: deferred (unavailable), never accepted
    downloads = [r for r in rig.downloads(tb.ENTRA_HOST) if r[1] == "GET"]
    assert len(downloads) == ENTRA_KEY_DOWNLOADS_PER_MINUTE
    assert (
        0 < accepted <= 2 * ENTRA_KEY_DOWNLOADS_PER_MINUTE
    )  # everything over budget failed closed


def test_download_budget_refills_over_time():
    now = [0.0]
    budget = _DownloadBudget(30, clock=lambda: now[0])
    assert sum(budget.take() for _ in range(40)) == 30
    now[0] += 2.0  # 0.5 tokens per second
    assert sum(budget.take() for _ in range(5)) == 1


def test_never_succeeded_caches_cannot_touch_the_reserve_and_cannot_starve_established_ones():
    now = [0.0]
    budget = _DownloadBudget(30, ENTRA_KEY_DOWNLOADS_RESERVED, clock=lambda: now[0])
    established = 0
    cold_served = 0
    for _second in range(120):
        now[0] += 1.0
        for _ in range(
            40
        ):  # 40 caches that never succeeded poll at the throttle edge, every second
            cold_served += budget.take(established=False)
        established += budget.take(
            established=True
        )  # a known tenant needs one refresh per second at most
    assert (
        established >= 120 / 6 - 1
    )  # the reserve alone refills 10 per minute: a bounded wait, never starved
    assert cold_served <= 20 + 120 * 20 / 60 + 1  # the shared share only


def test_cold_cache_is_denied_when_only_the_reserve_is_left(rig):
    cache = rig.provider._keys_cache(
        KeySource.ENTRA, _cfg("00000001-0000-4000-8000-000000000000")
    )
    budget = rig.provider._entra_budget
    while budget.take(established=False):
        pass
    assert cache._download_allowed() is False and not cache.has_succeeded
    assert (
        budget.take(established=True) is True
    )  # the reserve is intact for caches that hold keys


def _cfg(tenant):
    return TeamsBotPublicConfig(
        app_type="single_tenant", bot_app_id=tb.APP_ID, bot_tenant_id=tenant
    )


def test_lru_evicts_caches_without_keys_first_and_keeps_those_with_usable_keys(
    rig, monkeypatch
):
    monkeypatch.setattr(
        "connectors.providers.teams_bot.provider.ENTRA_CACHE_MAX_ENTRIES", 3
    )
    provider = rig.provider
    t = [f"0000000{i}-0000-4000-8000-000000000000" for i in range(6)]
    caches = {x: provider._keys_cache(KeySource.ENTRA, _cfg(x)) for x in t[:3]}
    caches[t[0]]._fetched_at = time.monotonic()  # the oldest one holds keys
    provider._keys_cache(KeySource.ENTRA, _cfg(t[3]))
    assert list(provider._entra_keys) == [
        t[0],
        t[2],
        t[3],
    ]  # t[1] (never succeeded) went first
    provider._keys_cache(KeySource.ENTRA, _cfg(t[4]))
    assert list(provider._entra_keys) == [t[0], t[3], t[4]]
    for c in provider._entra_keys.values():
        c._fetched_at = time.monotonic()  # now every cached tenant holds keys
    # Every other tenant holds keys: the newcomer is admitted and the least recently used one goes.
    provider._keys_cache(KeySource.ENTRA, _cfg(t[5]))
    assert list(provider._entra_keys) == [t[3], t[4], t[5]]


def test_token_client_releases_loop_slots_after_contention(rig):
    client = rig.provider._token_client
    refs = []

    async def contend():
        refs.append(weakref.ref(asyncio.get_running_loop()))
        await asyncio.gather(*(client.get_token(rig.settings, 1) for _ in range(4)))

    asyncio.run(contend())
    gc.collect()
    assert client._slots == {} and refs[0]() is None


# ---- scope reaches the senders; token cache is per channel ------------------------------------------------------
@pytest.mark.asyncio
async def test_send_hooks_delegate_with_typed_settings_and_the_channel_scope(
    rig, monkeypatch
):
    calls = []

    async def fake_reply(token_client, settings, channel_id, data, text):
        calls.append(("reply", token_client, settings, channel_id, dict(data), text))
        return ReplyResult(ReplyStatus.ACCEPTED)

    async def fake_typing(token_client, settings, channel_id, data):
        calls.append(("typing", token_client, settings, channel_id, dict(data)))
        return ReplyResult(ReplyStatus.ACCEPTED)

    monkeypatch.setattr(
        "connectors.providers.teams_bot.provider.send_teams_reply", fake_reply
    )
    monkeypatch.setattr(
        "connectors.providers.teams_bot.provider.send_teams_typing", fake_typing
    )
    scope = InboundScope(app_id=3, channel_id=77)
    data = {"service_url": tb.SERVICE_URL, "conversation_id": "c1", "activity_id": "a1"}
    ref = rig.provider.restore_reply_reference(scope, data)
    assert (
        await rig.provider.send_reply(rig.settings, scope, ref, "hi")
    ).status is ReplyStatus.ACCEPTED
    assert (
        await rig.provider.send_typing(rig.settings, scope, ref)
    ).status is ReplyStatus.ACCEPTED
    assert [(c[0], c[3]) for c in calls] == [("reply", 77), ("typing", 77)]
    assert all(
        c[1] is rig.provider._token_client and c[2] is rig.settings and c[4] == data
        for c in calls
    )


@pytest.mark.asyncio
async def test_same_credentials_on_two_channels_have_separate_tokens_and_invalidation(
    rig,
):
    client = rig.provider._token_client
    posts = lambda: len([r for r in rig.fake.requests if r[1] == "POST"])
    await client.get_token(rig.settings, 1)
    await client.get_token(rig.settings, 2)
    assert posts() == 2 and len(client._tokens) == 2
    client.invalidate(rig.settings, 1)
    await client.get_token(rig.settings, 2)  # still cached
    assert posts() == 2
    await client.get_token(rig.settings, 1)  # refetched
    assert posts() == 3


def test_settings_errors_carry_no_exception_chain():
    ok = {"client_secret": tb.SECRET}
    bad_config = {
        "app_type": "single_tenant",
        "bot_app_id": tb.APP_ID,
        "bot_tenant_id": tb.TENANT_ID,
        "x": "y",
    }
    for call in (
        lambda: parse_teams_bot_settings(bad_config, ok),
        lambda: parse_teams_bot_settings(
            {
                "app_type": "single_tenant",
                "bot_app_id": tb.APP_ID,
                "bot_tenant_id": tb.TENANT_ID,
            },
            {"client_secret": ""},
        ),
    ):
        with pytest.raises(ValueError) as exc:
            call()
        assert exc.value.__context__ is None and exc.value.__cause__ is None
