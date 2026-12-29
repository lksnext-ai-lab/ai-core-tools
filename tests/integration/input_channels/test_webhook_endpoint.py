"""Public webhook of the input channels, rejection side (AC-6, AC-7, AC-8, AC-10, AC-11, AC-13) (step_017).

The accepted flow, enqueueing, limits, notices, logs and the disable race are in ``test_webhook_flow.py``.
"""

from __future__ import annotations

import json
import uuid

import pytest
from db.database import SessionLocal
from models.agent import Agent
from services.input_channels import ingest

from tests.integration.input_channels.webhook_support import capture_app_logs, hook  # noqa: F401 - fixture
from tests.support.connectors import teams_bot_fakes as tb

pytestmark = pytest.mark.integration

NOT_FOUND = {"detail": "Not Found"}
UNAUTHORIZED = {"detail": "Unauthorized"}


def assert_nothing_happened(hook) -> None:  # noqa: F811
    assert hook.events() == []
    assert hook.enqueuer.calls == []


# ------------------------------------------------------------------ AC-10: uniform 404


def test_every_unusable_address_gives_the_same_404(hook):  # noqa: F811
    responses = {"unknown": hook.post(public_id=str(uuid.uuid4()))}
    responses["malformed"] = hook.post(public_id="not-a-uuid")
    responses["uppercase"] = hook.post(public_id=hook.public_id.upper())
    hook.update_channel(provider_key="no_such_provider")
    responses["provider_not_registered"] = hook.post()
    hook.update_channel(provider_key="teams_bot", enabled=False)
    responses["disabled"] = hook.post()
    for name, resp in responses.items():
        assert resp.status_code == 404, name
        assert resp.json() == NOT_FOUND, name
    assert len({(r.status_code, r.text) for r in responses.values()}) == 1
    assert_nothing_happened(hook)
    assert hook.fake.requests == []  # nothing was verified: no key downloads


def test_deleted_agent_gives_the_same_404(hook):  # noqa: F811
    s = SessionLocal()
    try:
        s.query(Agent).filter_by(agent_id=hook.ids["agent"]).delete()  # the channel cascades away
        s.commit()
    finally:
        s.close()
    resp = hook.post()
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert hook.enqueuer.calls == []


def test_unreadable_configuration_is_a_404_recorded_once_a_minute(hook):  # noqa: F811
    hook.update_channel(public_config={"app_type": "nonsense"})
    for _ in range(3):
        resp = hook.post()
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    channel = hook.channel()
    assert channel.last_error_code == "CONFIG_INVALID"
    first = channel.last_error_at
    hook.post()
    assert hook.channel().last_error_at == first  # one write per channel and code per minute
    assert_nothing_happened(hook)


# ------------------------------------------------------------------ AC-13: kill switch


def test_kill_switch_answers_404_for_any_public_id(hook):  # noqa: F811
    hook.configure(enabled=False)
    for public_id in (hook.public_id, str(uuid.uuid4()), "garbage"):
        resp = hook.post(public_id=public_id)
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert_nothing_happened(hook)
    assert hook.fake.requests == []


# ------------------------------------------------------------------ AC-11: caps before parsing / verifying


def test_oversized_body_is_413_without_parsing_json(hook, monkeypatch):  # noqa: F811
    hook.configure(max_body_bytes=2000)
    calls = []
    real = json.loads
    monkeypatch.setattr(json, "loads", lambda *a, **k: calls.append(1) or real(*a, **k))
    resp = hook.post(b"{" + b" " * 5000 + b"}")
    assert resp.status_code == 413
    assert calls == []
    assert_nothing_happened(hook)
    assert hook.fake.requests == []


def test_provider_body_cap_is_413_before_verification(hook):  # noqa: F811
    hook.configure(max_body_bytes=1_000_000)
    resp = hook.post(hook.message(text="x" * 300_000))
    assert resp.status_code == 413
    assert hook.fake.requests == []  # nothing was verified: no key downloads
    assert_nothing_happened(hook)


def test_ip_budget_answers_429_before_verification(hook, monkeypatch):  # noqa: F811
    hook.configure(ip_rate_limit_per_minute=1)
    assert hook.post().status_code == 200
    verified = []
    real = ingest._verify

    async def spy(*args, **kwargs):
        verified.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(ingest, "_verify", spy)
    resp = hook.post()
    assert resp.status_code == 429
    assert resp.json() == {"detail": "Too Many Requests"} and int(resp.headers["Retry-After"]) >= 1
    assert verified == []
    assert len(hook.events()) == 1


def test_one_channels_flood_does_not_limit_another_channel_from_the_same_ip(hook):  # noqa: F811
    other = hook.add_channel()
    hook.configure(ip_rate_limit_per_minute=3)
    assert [hook.post().status_code for _ in range(3)] == [200, 200, 200]
    assert hook.post().status_code == 429
    assert hook.post(public_id=other).status_code != 429  # its own (ip, channel) budget


def tracked(namespace: str) -> int:
    from services.rate_limit_service import rate_limit_service

    return rate_limit_service._key_ns_tracked.get(namespace, 0)


def test_random_public_ids_never_allocate_per_channel_limiter_keys(hook):  # noqa: F811
    hook.configure(ip_rate_limit_per_minute=1000)
    statuses = {hook.post(public_id=str(uuid.uuid4())).status_code for _ in range(8)}
    assert statuses == {404}
    assert tracked("ic_ipch") == 0  # attacker-chosen ids allocate nothing per channel
    assert tracked("ic_unres") == 1  # one key per IP, whatever the ids
    assert hook.post().status_code == 200
    assert tracked("ic_ipch") == 1  # only a real channel allocates one


def test_unresolved_floods_are_capped_at_the_configured_limit(hook):  # noqa: F811
    hook.configure(ip_rate_limit_per_minute=3)
    statuses = [hook.post(public_id=str(uuid.uuid4())).status_code for _ in range(5)]
    assert statuses == [404, 404, 404, 429, 429]


def test_once_the_ceiling_is_spent_rotating_ids_allocate_no_keys(hook):  # noqa: F811
    from services.input_channels import rate_limits
    from services.rate_limit_service import rate_limit_service

    hook.configure(ip_rate_limit_per_minute=1)
    ceiling = rate_limits.IP_CEILING_MULTIPLIER
    for _ in range(ceiling):
        rate_limit_service.check_and_consume_key("ic_ceil:testclient", ceiling)
    before = (tracked("ic_unres"), tracked("ic_ipch"), tracked("ic_ceil"))
    statuses = {hook.post(public_id=str(uuid.uuid4())).status_code for _ in range(5)}
    statuses.add(hook.post().status_code)
    assert statuses == {429}
    assert (tracked("ic_unres"), tracked("ic_ipch"), tracked("ic_ceil")) == before


def test_a_channel_over_its_budget_does_not_charge_the_ceiling(hook):  # noqa: F811
    from services.rate_limit_service import rate_limit_service

    hook.configure(ip_rate_limit_per_minute=2)
    assert [hook.post().status_code for _ in range(4)] == [200, 200, 429, 429]
    assert rate_limit_service._key_counts["ic_ceil:testclient"] == 2


def test_malformed_public_ids_share_the_plain_per_ip_budget(hook):  # noqa: F811
    hook.configure(ip_rate_limit_per_minute=2)
    assert [hook.post(public_id=f"bad-{i}").status_code for i in range(3)] == [404, 404, 429]


def test_error_answers_use_standard_phrases_and_503_asks_for_a_retry(hook):  # noqa: F811
    hook.configure(max_body_bytes=2000)
    resp = hook.post(b"{" + b" " * 5000 + b"}")
    assert resp.status_code == 413 and set(resp.json()) == {"detail"}
    hook.configure(max_body_bytes=262144)
    hook.state["available"] = False
    resp = hook.post()
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "5"


def test_ambiguous_authorization_header_is_400(hook):  # noqa: F811
    raw = hook.client.build_request(
        "POST",
        f"/public/v1/channels/{hook.public_id}/events",
        content=json.dumps(hook.message()).encode(),
        headers=[("Authorization", f"Bearer {tb.make_token()}"), ("authorization", "Bearer second")],
    )
    resp = hook.client.send(raw)
    assert resp.status_code == 400 and resp.json() == {"detail": "Bad Request"}
    assert_nothing_happened(hook)


# ------------------------------------------------------------------ AC-6: authentication failures


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("no_token", {"token": False}),
        ("wrong_key", {"token": "WRONG_KEY"}),
        ("wrong_audience", {"token": "WRONG_AUD"}),
        ("expired", {"token": "EXPIRED"}),
        ("garbage", {"token": "not.a.jwt"}),
    ],
)
def test_authentication_failures_are_a_uniform_401(hook, name, kwargs):  # noqa: F811
    tokens = {
        "WRONG_KEY": tb.make_token(key_name="wrong"),
        "WRONG_AUD": tb.make_token(audience=tb.OTHER_APP_ID),
        "EXPIRED": tb.make_token(expires_in=-3600),
    }
    token = kwargs["token"]
    if token is not False:
        kwargs = {"token": tokens.get(token, token)}
    resp = hook.post(**kwargs)
    assert (resp.status_code, resp.json()) == (401, UNAUTHORIZED)
    assert_nothing_happened(hook)
    assert hook.channel().last_error_code in {"AUTH_REJECTED", "TOKEN_EXPIRED"}


def test_unauthenticated_error_writes_are_limited_to_one_per_minute(hook):  # noqa: F811
    assert hook.post(token="not.a.jwt").status_code == 401
    first = hook.channel().last_error_at
    assert first is not None
    for _ in range(5):
        assert hook.post(token="not.a.jwt").status_code == 401
    assert hook.channel().last_error_at == first


# ------------------------------------------------------------------ AC-7: tenant outside the allow-list


def test_tenant_outside_the_allow_list_is_403_without_state_or_connector_calls(hook):  # noqa: F811
    hook.seen.clear()
    resp = hook.post(hook.message(tenant=tb.OTHER_TENANT_ID))
    assert (resp.status_code, resp.json()) == (403, {"detail": "Forbidden"})
    assert_nothing_happened(hook)
    assert hook.channel().last_error_code == "ACCESS_DENIED"
    assert [r for r in hook.seen if r.url.host == "smba.trafficmanager.net"] == []
    # No per-sender state before the access check: the sender's budget is untouched.
    hook.configure(sender_rate_limit_per_minute=1)
    assert hook.post().status_code == 200
    # The sender's single message of the minute is still available: the denied one spent no budget.
    assert [c["notice"] for c in hook.enqueuer.calls] == [False]


# ------------------------------------------------------------------ AC-8: events that are not messages


@pytest.mark.parametrize(
    "activity",
    [
        {"type": "typing"},
        {"type": "conversationUpdate"},
        {"type": "invoke"},
        {"type": "messageReaction"},
    ],
)
def test_ignorable_activity_types_register_nothing(hook, activity):  # noqa: F811
    resp = hook.post(hook.message(**activity))
    assert resp.status_code == 200 and resp.content == b""
    assert_nothing_happened(hook)


def test_unsupported_channel_id_registers_nothing(hook):  # noqa: F811
    resp = hook.post(hook.message(channelId="webchat"))
    assert resp.status_code in (200, 401)
    assert_nothing_happened(hook)


def test_group_message_not_addressed_to_the_bot_is_ignored(hook):  # noqa: F811
    conversation = {"id": "19:group@thread.v2", "conversationType": "groupChat", "tenantId": tb.TENANT_ID}
    resp = hook.post(hook.message(conversation=conversation))
    assert resp.status_code == 200
    assert_nothing_happened(hook)


# ------------------------------------------------------------------ eligibility of the agent (uniform 404)


def _make_foreign_agent(hook):  # noqa: F811
    from models.app import App

    s = SessionLocal()
    try:
        app = App(name=f"Other {uuid.uuid4().hex[:8]}", slug=f"other-{uuid.uuid4().hex[:8]}",
                  owner_id=hook.ids["user"], agent_rate_limit=0, max_file_size_mb=10)
        s.add(app)
        s.flush()
        agent = Agent(name="foreign", app_id=app.app_id)
        s.add(agent)
        s.commit()
        return app.app_id, agent.agent_id
    finally:
        s.close()


@pytest.mark.parametrize("case", ["internal_chat", "ocr_agent", "other_app"])
def test_existing_but_ineligible_agent_gives_the_same_404(hook, case, monkeypatch):  # noqa: F811
    from models.app import App
    from models.input_channel import InputChannel

    foreign_app = None
    s = SessionLocal()
    try:
        if case == "other_app":
            foreign_app, foreign_agent = _make_foreign_agent(hook)
            s.query(InputChannel).filter_by(id=hook.channel_id).update({"agent_id": foreign_agent})
        elif case == "internal_chat":
            s.query(Agent).filter_by(agent_id=hook.ids["agent"]).update({"kind": "internal_chat"})
        else:
            s.query(Agent).filter_by(agent_id=hook.ids["agent"]).update({"type": "ocr_agent"})
        s.commit()
    finally:
        s.close()
    verified = []
    real = ingest._verify

    async def spy(*args, **kwargs):
        verified.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(ingest, "_verify", spy)
    try:
        resp = hook.post()
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
        assert verified == [] and hook.enqueuer.calls == [] and hook.events() == []
    finally:
        if foreign_app is not None:
            s = SessionLocal()
            try:
                s.query(InputChannel).filter_by(id=hook.channel_id).delete()
                s.query(Agent).filter_by(app_id=foreign_app).delete()
                s.query(App).filter_by(app_id=foreign_app).delete()
                s.commit()
            finally:
                s.close()


# ------------------------------------------------------------------ keys unavailable is not an authentication failure


def test_signing_keys_unavailable_is_a_retryable_503_that_records_nothing(hook):  # noqa: F811
    hook.fake.fail_keys = True
    resp = hook.post()
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    assert resp.headers["Retry-After"] == "5"
    assert_nothing_happened(hook)
    # Shown on the channel (rate limited) so a misconfigured tenant does not fail silently forever.
    assert hook.channel().last_error_code == "PROVIDER_UNAVAILABLE"
    hook.fake.fail_keys = False
    hook.kit._provider.reset_caches()  # leave the cold-start backoff of the failed download behind
    assert hook.post().status_code == 200


def test_verify_deadline_is_a_retryable_503(hook, monkeypatch):  # noqa: F811
    import asyncio

    from connectors.providers.teams_bot.provider import TeamsBotProvider

    async def slow(self, raw, settings):
        await asyncio.sleep(5)

    monkeypatch.setattr(TeamsBotProvider, "_prepare_authentication", slow)
    monkeypatch.setattr(ingest, "VERIFY_DEADLINE_S", 0.05)
    resp = hook.post()
    assert resp.status_code == 503
    assert_nothing_happened(hook)
    assert hook.channel().last_error_code == "PROVIDER_UNAVAILABLE"


def test_malformed_payload_after_verification_is_rejected_payload(hook, monkeypatch):  # noqa: F811
    from connectors.providers.teams_bot.provider import TeamsBotProvider
    def boom(self, verified):
        raise KeyError("attacker shaped")

    monkeypatch.setattr(TeamsBotProvider, "_parse_verified", boom)
    with capture_app_logs() as lines:
        resp = hook.post()
    assert (resp.status_code, resp.json()) == (400, {"detail": "Bad Request"})
    assert any("outcome=rejected_payload" in line for line in lines)
    assert_nothing_happened(hook)


# ------------------------------------------------------------------ denied floods still count toward the ceiling


def test_unresolved_flood_trips_preflight_and_stops_database_lookups(hook, monkeypatch):  # noqa: F811
    from services.input_channels import ingest_target

    limit = 2
    hook.configure(ip_rate_limit_per_minute=limit)
    lookups = []
    real = ingest_target.resolve_target
    monkeypatch.setattr(ingest, "resolve_target", lambda *a, **k: lookups.append(1) or real(*a, **k))
    ceiling = limit * 10
    for _ in range(ceiling):
        assert hook.post(public_id=str(uuid.uuid4())).status_code in (404, 429)
    reached = len(lookups)
    assert reached <= ceiling
    # The ceiling is spent: no further request reads a body or looks anything up.
    for _ in range(20):
        assert hook.post(public_id=str(uuid.uuid4())).status_code == 429
    assert len(lookups) == reached


def test_over_budget_real_channel_is_refused_before_body_and_lookup_while_another_passes(hook, monkeypatch):  # noqa: F811
    from routers.public.v1 import input_channel_events as router_module
    from services.input_channels import ingest_target

    other = hook.add_channel()
    hook.configure(ip_rate_limit_per_minute=1)
    assert hook.post().status_code == 200
    lookups, reads = [], []
    real_lookup, real_read = ingest_target.resolve_target, router_module.read_body_capped

    async def spy_read(*a, **k):
        reads.append(1)
        return await real_read(*a, **k)

    monkeypatch.setattr(ingest, "resolve_target", lambda *a, **k: lookups.append(1) or real_lookup(*a, **k))
    monkeypatch.setattr(router_module, "read_body_capped", spy_read)
    resp = hook.post()
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) >= 1
    assert lookups == [] and reads == []
    assert hook.post(public_id=other).status_code != 429  # the shared ceiling was not spent by the hot channel
