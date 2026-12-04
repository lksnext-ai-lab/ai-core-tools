"""CardFetcher and A2ADiscoveryService with a fake fetch, fake adapter and fake DNS resolver."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
from dataclasses import replace

import pytest
from services.a2a_client import card_fetcher, discovery_service
from services.a2a_client.card_fetcher import CardFetcher
from services.a2a_client.card_policy import WarningCode
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.discovery_service import A2ADiscoveryService
from services.a2a_client.errors import A2AClientAppError
from services.a2a_client.sdk_adapter import A2ASdkAdapter, parse_card
from services.a2a_client.types import A2AConnectionSpec, AuthScheme, ConnectionAuth
from utils import ssrf_guard
from utils.a2a_client_config import get_a2a_client_config
from utils.ssrf_guard import (
    FetchedFile,
    FetchStatusError,
    FetchTimeoutError,
    FetchTooLargeError,
    FetchUnresolvableError,
    SsrfBlockedError,
    SsrfPolicy,
)

CARD_HOST = "agents.example"
RPC = "https://agents.example/rpc"
NONE = ConnectionAuth()
BEARER = ConnectionAuth(scheme=AuthScheme.BEARER, token="tok")
QUERY_KEY = ConnectionAuth(
    scheme=AuthScheme.API_KEY,
    api_key_location="query",
    api_key_name="key",
    api_key_value="SECRETKEY",
    apply_to_card_fetch=True,
)


def card_json(rpc=RPC, version="1.0", binding="JSONRPC", **extra):
    data = {
        "name": "Remote",
        "description": "d",
        "version": "1",
        "supportedInterfaces": [
            {"url": rpc, "protocolBinding": binding, "protocolVersion": version}
        ],
        "capabilities": {},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "s1", "name": "S", "description": "d", "tags": ["t"]}],
    }
    data.update(extra)
    return data


class FakeFetch:
    def __init__(self, body=None, *, exc=None, final_url=None):
        self.body = body
        self.exc = exc
        self.final_url = final_url
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, url, **kw):
        self.calls.append((url, kw))
        if self.exc:
            raise self.exc
        content = (
            self.body
            if isinstance(self.body, bytes)
            else json.dumps(self.body).encode()
        )
        return FetchedFile(
            content=content,
            media_type="application/json",
            filename=None,
            final_url=self.final_url or url,
        )


class FakeAdapter:
    """Real card parsing, scripted extended card."""

    def __init__(self, extended=None, extended_exc=None):
        self.extended = extended
        self.extended_exc = extended_exc
        self.extended_specs: list[A2AConnectionSpec] = []

    def parse_card(self, data):
        return parse_card(data)

    def with_interfaces_of(self, ext_raw, public_raw):
        return A2ASdkAdapter.with_interfaces_of(ext_raw, public_raw)

    async def fetch_extended_card(self, spec):
        self.extended_specs.append(spec)
        if self.extended_exc:
            raise self.extended_exc
        return parse_card(self.extended)


@pytest.fixture
def resolver(monkeypatch):
    """Fake DNS: host -> list of IPs (default public)."""
    table: dict[str, list[str]] = {}

    async def fake(host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return table.get(host, ["93.184.216.34"])
        return [host]  # an IP literal resolves to itself

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", fake)
    return table


def make_cfg(**kw):
    return replace(get_a2a_client_config(), **kw)


def service(body=None, *, cfg=None, fetch=None, adapter=None):
    cfg = cfg or make_cfg()
    fetch = fetch or FakeFetch(body)
    adapter = adapter or FakeAdapter()
    return A2ADiscoveryService(CardFetcher(cfg, fetch), adapter, cfg), fetch, adapter


# ------------------------------------------------------------------ discover


async def test_discover_full_card_v1(resolver):
    svc, fetch, _ = service(card_json())
    result = await svc.discover(
        "https://agents.example/.well-known/agent-card.json", NONE
    )
    assert result.usable and result.error is None
    assert result.selected_interface.rpc_url == RPC
    assert result.preview["usable"] and result.preview["name"] == "Remote"
    assert result.preview["rpc_origin_differs"] is False
    assert result.preview["skills"][0]["id"] == "s1"
    assert fetch.calls[0][0] == "https://agents.example/.well-known/agent-card.json"


async def test_base_url_resolves_well_known(resolver):
    svc, fetch, _ = service(card_json())
    await svc.discover("https://agents.example/", NONE)
    assert fetch.calls[0][0] == "https://agents.example/.well-known/agent-card.json"
    kw = fetch.calls[0][1]
    assert kw["max_bytes"] == make_cfg().card_max_bytes
    assert kw["policy"] is make_cfg().ssrf_policy


async def test_different_rpc_origin_is_flagged_not_rejected(resolver):
    svc, _, _ = service(card_json(rpc="https://rpc.other-host.example/x"))
    result = await svc.discover("https://agents.example", NONE)
    assert result.usable and result.preview["rpc_origin_differs"] is True


async def test_grpc_only_returns_unusable_result(resolver):
    svc, _, _ = service(card_json(binding="GRPC"))
    result = await svc.discover("https://agents.example", NONE)
    assert not result.usable
    assert result.error == A2AErrorCode.A2A_NO_COMPATIBLE_BINDING
    assert result.preview["usable"] is False


async def test_v02_only_returns_unsupported_version(resolver):
    svc, _, _ = service(card_json(version="0.2.0"))
    result = await svc.discover("https://agents.example", NONE)
    assert result.error == A2AErrorCode.A2A_UNSUPPORTED_PROTOCOL_VERSION


async def test_v03_legacy_card_is_usable(resolver):
    legacy = {
        "name": "Old",
        "description": "d",
        "url": RPC,
        "version": "1",
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "capabilities": {},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [],
    }
    svc, _, _ = service(legacy)
    result = await svc.discover("https://agents.example", NONE)
    assert result.usable and result.selected_interface.legacy


async def test_blocked_rpc_url_rejected(resolver):
    resolver["agents.example"] = ["93.184.216.34"]
    resolver["internal.example"] = ["10.0.0.5"]
    svc, _, _ = service(card_json(rpc="https://internal.example/rpc"))
    with pytest.raises(A2AClientAppError) as exc:
        await svc.discover("https://agents.example", NONE)
    assert exc.value.code == A2AErrorCode.A2A_BLOCKED_DESTINATION


@pytest.mark.parametrize(
    "rpc",
    ["https://169.254.169.254/rpc", "https://127.0.0.1/rpc", "https://10.1.2.3/rpc"],
)
async def test_blocked_rpc_ip_literals(resolver, rpc):
    svc, _, _ = service(card_json(rpc=rpc))
    with pytest.raises(A2AClientAppError) as exc:
        await svc.discover("https://agents.example", NONE)
    assert exc.value.code == A2AErrorCode.A2A_BLOCKED_DESTINATION


async def test_rpc_to_private_host_allowed_only_when_allowlisted(resolver):
    resolver["intranet.example"] = ["10.0.0.5"]
    body = card_json(rpc="https://intranet.example/rpc")
    svc, _, _ = service(body)
    with pytest.raises(A2AClientAppError):
        await svc.discover("https://agents.example", NONE)
    cfg = make_cfg(
        ssrf_policy=SsrfPolicy(
            allowed_private_hosts=frozenset({"intranet.example"}),
            allowed_schemes=("https", "http"),
            plain_http_only_for_allowlisted=True,
        )
    )
    svc2, _, _ = service(body, cfg=cfg)
    assert (await svc2.discover("https://agents.example", NONE)).usable


async def test_rpc_dns_failure_is_unreachable(resolver, monkeypatch):
    async def boom(host):
        raise __import__("socket").gaierror("nope")

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", boom)
    svc, _, _ = service(card_json())
    with pytest.raises(A2AClientAppError) as exc:
        await svc.discover("https://agents.example", NONE)
    assert exc.value.code == A2AErrorCode.A2A_UNREACHABLE


async def test_plain_http_rpc_blocked_unless_allowlisted(resolver):
    svc, _, _ = service(card_json(rpc="http://agents.example/rpc"))
    with pytest.raises(A2AClientAppError) as exc:
        await svc.discover("https://agents.example", NONE)
    assert exc.value.code == A2AErrorCode.A2A_BLOCKED_DESTINATION


async def test_disabled_kill_switch_does_not_fetch(resolver):
    fetch = FakeFetch(card_json())
    svc, _, _ = service(fetch=fetch, cfg=make_cfg(enabled=False))
    with pytest.raises(A2AClientAppError) as exc:
        await svc.discover("https://agents.example", NONE)
    assert exc.value.code == A2AErrorCode.A2A_CLIENT_DISABLED
    assert fetch.calls == []


async def test_oauth_only_card_warns_but_is_usable(resolver):
    body = card_json(
        securitySchemes={"o": {"oauth2SecurityScheme": {"flows": {}}}},
        securityRequirements=[{"schemes": {"o": {"list": []}}}],
    )
    svc, _, _ = service(body)
    result = await svc.discover("https://agents.example", NONE)
    assert result.usable
    assert [w.code for w in result.warnings] == [WarningCode.AUTH_UNSUPPORTED_SCHEME]


async def test_100kb_description_card_parses(resolver):
    body = card_json(description="x" * 100_000)
    svc, _, _ = service(body)
    result = await svc.discover("https://agents.example", NONE)
    assert result.usable and len(result.info.description) == 100_000


# ------------------------------------------------------------ fetch errors


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (SsrfBlockedError("x"), A2AErrorCode.A2A_BLOCKED_DESTINATION),
        (FetchUnresolvableError("x"), A2AErrorCode.A2A_UNREACHABLE),
        (FetchTooLargeError("x"), A2AErrorCode.A2A_CARD_TOO_LARGE),
        (FetchStatusError("x", status=401), A2AErrorCode.A2A_AUTH_FAILED),
        (FetchStatusError("x", status=403), A2AErrorCode.A2A_AUTH_FAILED),
        (FetchStatusError("x", status=404), A2AErrorCode.A2A_UNREACHABLE),
        (FetchTimeoutError("x"), A2AErrorCode.A2A_UNREACHABLE),
    ],
)
async def test_fetch_error_mapping(resolver, exc, code):
    svc, _, _ = service(fetch=FakeFetch(exc=exc))
    with pytest.raises(A2AClientAppError) as caught:
        await svc.discover("https://agents.example", NONE)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "body", [b"<html>nope</html>", b"[1, 2]", b'"str"', b"\xff\xfe", b""]
)
async def test_non_json_or_non_object_is_invalid_card(resolver, body):
    svc, _, _ = service(fetch=FakeFetch(body))
    with pytest.raises(A2AClientAppError) as caught:
        await svc.discover("https://agents.example", NONE)
    assert caught.value.code == A2AErrorCode.A2A_INVALID_CARD


async def test_json_object_without_name_is_invalid_card(resolver):
    svc, _, _ = service({"description": "no name"})
    with pytest.raises(A2AClientAppError) as caught:
        await svc.discover("https://agents.example", NONE)
    assert caught.value.code == A2AErrorCode.A2A_INVALID_CARD


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("ftp://agents.example", A2AErrorCode.A2A_INVALID_URL),
        ("https:///nohost", A2AErrorCode.A2A_INVALID_URL),
        ("http://agents.example", A2AErrorCode.A2A_BLOCKED_DESTINATION),
        ("http://169.254.169.254/latest", A2AErrorCode.A2A_BLOCKED_DESTINATION),
    ],
)
async def test_card_url_scheme_checks(resolver, url, code):
    fetch = FakeFetch(card_json())
    svc, _, _ = service(fetch=fetch)
    with pytest.raises(A2AClientAppError) as caught:
        await svc.discover(url, NONE)
    assert caught.value.code == code
    assert fetch.calls == []


async def test_private_card_host_with_and_without_allowlist_through_real_fetch(
    monkeypatch,
):
    """AC-50/51 at unit level: the real fetch_bytes runs, DNS is faked, the transport is never reached when blocked."""

    async def fake_resolve(host):
        return ["10.0.0.5"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", fake_resolve)
    cfg = make_cfg()
    blocked = A2ADiscoveryService(CardFetcher(cfg), FakeAdapter(), cfg)
    with pytest.raises(A2AClientAppError) as caught:
        await blocked.discover("https://intranet.example", NONE)
    assert caught.value.code == A2AErrorCode.A2A_BLOCKED_DESTINATION

    allowed_policy = SsrfPolicy(
        allowed_private_hosts=frozenset({"intranet.example"}),
        allowed_schemes=("https", "http"),
        plain_http_only_for_allowlisted=True,
    )
    seen = {}

    async def fake_fetch(url, **kw):
        # An allowlisted host passes the policy's IP check; mirror what the pinned backend decides.
        seen["ok"] = kw["policy"].permits_ip("10.0.0.5", "intranet.example")
        return FetchedFile(
            content=json.dumps(card_json(rpc="https://intranet.example/rpc")).encode(),
            media_type=None,
            filename=None,
            final_url=url,
        )

    cfg2 = make_cfg(ssrf_policy=allowed_policy)
    ok = A2ADiscoveryService(CardFetcher(cfg2, fake_fetch), FakeAdapter(), cfg2)
    assert (await ok.discover("https://intranet.example", NONE)).usable
    assert seen["ok"] is True


# ------------------------------------------------------- secrets / redaction


async def test_query_key_is_used_for_fetch_but_never_stored_or_logged(resolver, caplog):
    caplog.set_level(logging.DEBUG)
    discovery_service.logger.addHandler(caplog.handler)
    card_fetcher.logger.addHandler(caplog.handler)
    try:
        fetch = FakeFetch(
            card_json(),
            final_url="https://agents.example/.well-known/agent-card.json?key=SECRETKEY&x=1",
        )
        svc, _, _ = service(fetch=fetch)
        result = await svc.discover("https://agents.example/", QUERY_KEY)
    finally:
        discovery_service.logger.removeHandler(caplog.handler)
        card_fetcher.logger.removeHandler(caplog.handler)
    assert "key=SECRETKEY" in fetch.calls[0][0]  # the key reaches the card request
    assert result.final_url == "https://agents.example/.well-known/agent-card.json"
    assert "SECRETKEY" not in repr(result) + json.dumps(result.preview)
    assert "SECRETKEY" not in caplog.text
    assert "SECRETKEY" not in repr(QUERY_KEY)


async def test_failure_logs_origin_and_path_only(resolver, caplog):
    card_fetcher.logger.addHandler(caplog.handler)
    try:
        svc, _, _ = service(
            fetch=FakeFetch(exc=FetchStatusError("boom SECRETKEY", status=500))
        )
        with pytest.raises(A2AClientAppError):
            await svc.discover("https://agents.example/base?key=SECRETKEY", QUERY_KEY)
    finally:
        card_fetcher.logger.removeHandler(caplog.handler)
    assert "SECRETKEY" not in caplog.text
    assert "FetchStatusError" in caplog.text
    assert "agents.example/base/.well-known/agent-card.json" in caplog.text


async def test_auth_headers_only_when_apply_to_card_fetch(resolver):
    svc, fetch, _ = service(card_json())
    await svc.discover("https://agents.example", BEARER)
    assert fetch.calls[0][1]["headers"] is None
    svc, fetch, _ = service(card_json())
    await svc.discover(
        "https://agents.example", replace(BEARER, apply_to_card_fetch=True)
    )
    assert fetch.calls[0][1]["headers"] == {"Authorization": "Bearer tok"}


async def test_invalid_header_auth_fails_closed(resolver):
    svc, fetch, _ = service(card_json())
    bad = ConnectionAuth(
        scheme=AuthScheme.BEARER, token="a\r\nX: y", apply_to_card_fetch=True
    )
    with pytest.raises(A2AClientAppError) as caught:
        await svc.discover("https://agents.example", bad)
    assert caught.value.code == A2AErrorCode.A2A_AUTH_FAILED
    assert fetch.calls == []


# ------------------------------------------------------------- extended card


def extended_body(rpc=RPC, **extra):
    return card_json(rpc=rpc, capabilities={"extendedAgentCard": True}, **extra)


async def test_extended_card_used_when_declared_and_credentialed(resolver):
    public = card_json(capabilities={"extendedAgentCard": True})
    ext = extended_body(
        skills=[{"id": "secret", "name": "Secret", "description": "d", "tags": []}]
    )
    svc, _, adapter = service(public, adapter=FakeAdapter(extended=ext))
    result = await svc.discover("https://agents.example", BEARER)
    assert [s["id"] for s in result.preview["skills"]] == ["secret"]
    assert (
        adapter.extended_specs[0].card_final_url
        == "https://agents.example/.well-known/agent-card.json"
    )


async def test_extended_card_not_requested_without_credentials_or_declaration(resolver):
    adapter = FakeAdapter(extended=extended_body())
    svc, _, _ = service(
        card_json(capabilities={"extendedAgentCard": True}), adapter=adapter
    )
    await svc.discover("https://agents.example", NONE)
    svc, _, _ = service(card_json(), adapter=adapter)
    await svc.discover("https://agents.example", BEARER)
    assert adapter.extended_specs == []


async def test_extended_card_rpc_url_is_revalidated(resolver):
    resolver["evil.example"] = ["169.254.169.254"]
    public = card_json(capabilities={"extendedAgentCard": True})
    svc, _, _ = service(
        public,
        adapter=FakeAdapter(extended=extended_body(rpc="https://evil.example/rpc")),
    )
    result = await svc.discover("https://agents.example", BEARER)
    # The extended card cannot redirect the RPC: public card kept, admin warned.
    assert result.selected_interface.rpc_url == RPC
    assert WarningCode.EXTENDED_CARD_UNAVAILABLE in [w.code for w in result.warnings]


async def test_extended_card_without_usable_interface_is_ignored(resolver):
    public = card_json(capabilities={"extendedAgentCard": True})
    svc, _, _ = service(
        public, adapter=FakeAdapter(extended=extended_body(binding="GRPC"))
    )
    result = await svc.discover("https://agents.example", BEARER)
    assert result.selected_interface.rpc_url == RPC
    assert WarningCode.EXTENDED_CARD_UNAVAILABLE in [w.code for w in result.warnings]


async def test_extended_card_failure_degrades_to_public_card(resolver):
    public = card_json(capabilities={"extendedAgentCard": True})
    adapter = FakeAdapter(extended_exc=A2AClientAppError(A2AErrorCode.A2A_AUTH_FAILED))
    svc, _, _ = service(public, adapter=adapter)
    result = await svc.discover("https://agents.example", BEARER)
    assert result.usable and result.info.name == "Remote"
    assert WarningCode.EXTENDED_CARD_UNAVAILABLE in [w.code for w in result.warnings]


async def test_extended_card_echo_keeps_public_interface_list(resolver):
    public = card_json(capabilities={"extendedAgentCard": True})
    public["supportedInterfaces"].append(
        {
            "url": "https://agents.example/other",
            "protocolBinding": "GRPC",
            "protocolVersion": "1.0",
        }
    )
    # SDK echo: the pinned card, a single interface.
    svc, _, _ = service(public, adapter=FakeAdapter(extended=extended_body()))
    result = await svc.discover("https://agents.example", BEARER)
    assert len(result.info.interfaces) == 2
    assert len(result.preview["interfaces"]) == 2


# --------------------------------------------------------------------- refresh


OLD_SKILLS = [
    {"id": "s1", "name": "S", "description": "d", "tags": []},
    {"id": "gone", "name": "G", "description": "d", "tags": []},
]
OTHER_RPC = "https://rpc.other-host.example/x"


def old_info():
    return parse_card(card_json(skills=OLD_SKILLS))[0]


async def refresh(body, *, auth=NONE, adapter=None, selected=("s1", "gone")):
    svc, _, adapter = service(body, adapter=adapter)
    result, diff = await svc.refresh(
        "https://agents.example",
        auth,
        old_info=old_info(),
        old_rpc_url=RPC,
        selected_skill_ids=selected,
    )
    return result, diff, adapter


async def test_refresh_reports_removed_selected_skills(resolver):
    _, diff, _ = await refresh(card_json())
    assert diff.removed_selected_skills == ("gone",)
    assert not diff.rpc_url_changed


async def test_refresh_reports_rpc_url_change_same_origin(resolver):
    _, diff, _ = await refresh(
        card_json(rpc="https://agents.example/v2/rpc", skills=OLD_SKILLS)
    )
    assert diff.rpc_url_changed and not diff.rpc_origin_now_differs


async def test_refresh_reports_origin_now_differs(resolver):
    result, diff, _ = await refresh(card_json(rpc=OTHER_RPC, skills=OLD_SKILLS))
    assert result.usable
    assert diff.rpc_url_changed and diff.rpc_origin_now_differs


async def test_refresh_with_unusable_card_has_no_false_origin_flag(resolver):
    result, diff, _ = await refresh(card_json(binding="GRPC", skills=OLD_SKILLS))
    assert not result.usable
    assert diff.rpc_url_changed
    assert not diff.rpc_origin_now_differs


async def test_refresh_never_sends_credentials_to_a_new_rpc_origin(resolver):
    adapter = FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    body = card_json(
        rpc=OTHER_RPC, capabilities={"extendedAgentCard": True}, skills=OLD_SKILLS
    )
    result, diff, adapter = await refresh(body, auth=BEARER, adapter=adapter)
    assert adapter.extended_specs == []
    assert diff.rpc_origin_now_differs
    assert WarningCode.EXTENDED_CARD_SKIPPED_CROSS_ORIGIN in [
        w.code for w in result.warnings
    ]


async def test_refresh_same_origin_may_use_extended_card(resolver):
    adapter = FakeAdapter(extended=extended_body())
    body = card_json(capabilities={"extendedAgentCard": True}, skills=OLD_SKILLS)
    _, _, adapter = await refresh(body, auth=BEARER, adapter=adapter)
    assert len(adapter.extended_specs) == 1


# ------------------------------------------------- trust anchored to the entered URL


async def test_origin_difference_uses_entered_url_not_redirect_target(resolver):
    # Entered host differs from the redirect target; the RPC lives on the redirect target.
    fetch = FakeFetch(
        card_json(), final_url="https://agents.example/.well-known/agent-card.json"
    )
    svc, _, _ = service(fetch=fetch)
    result = await svc.discover("https://front.example", NONE)
    assert result.preview["rpc_origin_differs"] is True
    assert result.input_url == "https://front.example/.well-known/agent-card.json"
    assert WarningCode.CARD_REDIRECTED_CROSS_ORIGIN in [w.code for w in result.warnings]


async def test_same_origin_redirect_has_no_redirect_warning(resolver):
    fetch = FakeFetch(
        card_json(), final_url="https://agents.example/moved/agent-card.json"
    )
    svc, _, _ = service(fetch=fetch)
    result = await svc.discover("https://agents.example", NONE)
    assert WarningCode.CARD_REDIRECTED_CROSS_ORIGIN not in [
        w.code for w in result.warnings
    ]


async def test_cross_origin_rpc_skips_extended_card(resolver):
    adapter = FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    body = card_json(rpc=OTHER_RPC, capabilities={"extendedAgentCard": True})
    svc, _, _ = service(body, adapter=adapter)
    result = await svc.discover("https://agents.example", BEARER)
    assert adapter.extended_specs == []
    assert result.usable
    assert WarningCode.EXTENDED_CARD_SKIPPED_CROSS_ORIGIN in [
        w.code for w in result.warnings
    ]


async def test_confirmed_rpc_origin_allows_extended_card(resolver):
    adapter = FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    body = card_json(rpc=OTHER_RPC, capabilities={"extendedAgentCard": True})
    svc, _, _ = service(body, adapter=adapter)
    result = await svc.discover(
        "https://agents.example",
        BEARER,
        confirmed_rpc_origin="https://rpc.other-host.example:443",
    )
    assert len(adapter.extended_specs) == 1
    assert WarningCode.EXTENDED_CARD_SKIPPED_CROSS_ORIGIN not in [
        w.code for w in result.warnings
    ]


async def test_wrong_confirmed_origin_does_not_allow_extended_card(resolver):
    adapter = FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    body = card_json(rpc=OTHER_RPC, capabilities={"extendedAgentCard": True})
    svc, _, _ = service(body, adapter=adapter)
    await svc.discover(
        "https://agents.example",
        BEARER,
        confirmed_rpc_origin="https://elsewhere.example:443",
    )
    assert adapter.extended_specs == []


async def test_extended_card_cannot_move_rpc_to_another_origin(resolver):
    public = card_json(capabilities={"extendedAgentCard": True})
    svc, _, _ = service(
        public, adapter=FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    )
    result = await svc.discover("https://agents.example", BEARER)
    assert result.selected_interface.rpc_url == RPC
    assert WarningCode.EXTENDED_CARD_UNAVAILABLE in [w.code for w in result.warnings]


async def test_extended_card_same_origin_new_path_is_accepted(resolver):
    public = card_json(capabilities={"extendedAgentCard": True})
    svc, _, _ = service(
        public,
        adapter=FakeAdapter(extended=extended_body(rpc="https://agents.example/rpc2")),
    )
    result = await svc.discover("https://agents.example", BEARER)
    assert result.selected_interface.rpc_url == "https://agents.example/rpc2"


def test_probe_spec_uses_sentinel_ids():
    info, raw = parse_card(card_json())
    spec = A2AConnectionSpec.for_probe(
        name="n", card_info=info, raw_card=raw, rpc_url=RPC, rpc_binding="JSONRPC"
    )
    assert (spec.connection_id, spec.app_id) == (0, 0)


def test_adapter_exposes_parse_card():
    info, _ = A2ASdkAdapter.parse_card(card_json())
    assert info.name == "Remote"


async def test_fetch_timeout_message_has_no_query_string(monkeypatch):
    async def hang(*_args, **_kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(ssrf_guard, "_fetch_bytes_inner", hang)
    with pytest.raises(FetchTimeoutError) as caught:
        await ssrf_guard.fetch_bytes(
            "https://user:pw@agents.example/c.json?key=SECRETKEY",
            max_bytes=10,
            timeout_s=0.01,
        )
    assert "SECRETKEY" not in str(caught.value) and "pw" not in str(caught.value)
    assert "https://agents.example" in str(caught.value)


@pytest.mark.parametrize(
    "confirmed",
    [
        "https://RPC.Other-Host.example",
        "https://rpc.other-host.example",
        "https://rpc.other-host.example:443/",
        "HTTPS://rpc.other-host.example/x?y=1",
    ],
)
async def test_confirmed_rpc_origin_is_normalized(resolver, confirmed):
    adapter = FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    body = card_json(rpc=OTHER_RPC, capabilities={"extendedAgentCard": True})
    svc, _, _ = service(body, adapter=adapter)
    result = await svc.discover(
        "https://agents.example", BEARER, confirmed_rpc_origin=confirmed
    )
    assert len(adapter.extended_specs) == 1
    assert result.preview["rpc_origin"] == "https://rpc.other-host.example:443"


@pytest.mark.parametrize("confirmed", ["", "garbage", "not a url"])
async def test_unparseable_confirmed_origin_adds_no_trust(resolver, confirmed):
    adapter = FakeAdapter(extended=extended_body(rpc=OTHER_RPC))
    body = card_json(rpc=OTHER_RPC, capabilities={"extendedAgentCard": True})
    svc, _, _ = service(body, adapter=adapter)
    await svc.discover("https://agents.example", BEARER, confirmed_rpc_origin=confirmed)
    assert adapter.extended_specs == []


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pw@agents.example",
        "https://user@agents.example/c.json",
        "https://:pw@agents.example",
    ],
)
async def test_card_url_with_userinfo_is_invalid(resolver, url):
    fetch = FakeFetch(card_json())
    svc, _, _ = service(fetch=fetch)
    with pytest.raises(A2AClientAppError) as caught:
        await svc.discover(url, NONE)
    assert caught.value.code == A2AErrorCode.A2A_INVALID_URL
    assert fetch.calls == []
