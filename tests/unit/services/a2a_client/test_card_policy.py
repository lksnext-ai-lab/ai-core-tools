"""Pure card policy: interface selection, origin, security warnings, input modes, diff, usability, preview."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from services.a2a_client import card_policy as cp
from services.a2a_client.card_policy import (
    SelectedInterface,
    UsabilityError,
    WarningCode,
)
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.types import (
    AgentCardInfo,
    AuthScheme,
    CardInterface,
    CardSecurityScheme,
    CardSkill,
    ConnectionAuth,
)


def iface(url, version="", binding="JSONRPC", tenant=""):
    return CardInterface(
        url=url, protocol_binding=binding, protocol_version=version, tenant=tenant
    )


def card(*interfaces, **kw):
    return AgentCardInfo(name="remote", interfaces=tuple(interfaces), **kw)


# ------------------------------------------------------------- urls


def test_resolve_card_url():
    well_known = "https://a.example/.well-known/agent-card.json"
    assert cp.resolve_card_url("https://a.example") == well_known
    assert cp.resolve_card_url("https://a.example/") == well_known
    assert (
        cp.resolve_card_url("https://a.example/base/")
        == "https://a.example/base/.well-known/agent-card.json"
    )
    assert cp.resolve_card_url(well_known) == well_known
    assert (
        cp.resolve_card_url("https://a.example/x/card.json")
        == "https://a.example/x/card.json"
    )
    assert (
        cp.resolve_card_url("https://a.example/.well-known/agent.json")
        == "https://a.example/.well-known/agent.json"
    )


def test_redact_url_drops_query_userinfo_fragment():
    assert (
        cp.redact_url("https://u:p@Host.example:8443/a/b?key=SECRET#f")
        == "https://host.example:8443/a/b"
    )
    assert cp.redact_url("not a url") == ""


def test_origin_normalizes_default_ports_and_case():
    assert cp.origin("https://A.example/x") == cp.origin("https://a.example:443/y?q=1")
    assert cp.origin("http://a.example") == "http://a.example:80"
    assert cp.origin("https://a.example") != cp.origin("https://b.example")
    assert cp.origin("https://a.example") != cp.origin("http://a.example")
    assert cp.origin("https://a.example:8443") != cp.origin("https://a.example")
    assert cp.origin("garbage") == ""


# ------------------------------------------------------ interface selection


def test_prefers_1_0_over_everything_regardless_of_order():
    info = card(
        iface("https://legacy", "0.3.0"),
        iface("https://new", "1.1"),
        iface("https://v1", "1.0"),
        iface("https://nov"),
    )
    sel = cp.select_interface(info)
    assert isinstance(sel, SelectedInterface)
    assert sel.rpc_url == "https://v1"
    assert not sel.legacy


def test_lowest_newer_version_then_highest_legacy_then_unversioned():
    newer = card(
        iface("https://b", "1.2"),
        iface("https://a", "1.1"),
        iface("https://old", "0.3"),
    )
    assert cp.select_interface(newer).rpc_url == "https://a"
    legacy = card(
        iface("https://a", "0.3.0"), iface("https://b", "0.3.5"), iface("https://nov")
    )
    sel = cp.select_interface(legacy)
    assert sel.rpc_url == "https://b" and sel.legacy
    assert (
        cp.select_interface(
            card(iface("https://nov"), iface("https://x", "0.2"))
        ).rpc_url
        == "https://nov"
    )


def test_ties_keep_card_order():
    info = card(iface("https://first", "1.0"), iface("https://second", "1.0.0"))
    assert cp.select_interface(info).rpc_url == "https://first"


def test_v03_only_is_selectable_as_legacy():
    sel = cp.select_interface(card(iface("https://a", "0.3.0")))
    assert isinstance(sel, SelectedInterface) and sel.legacy


def test_v02_only_is_unsupported_version():
    result = cp.select_interface(card(iface("https://a", "0.2.0")))
    assert result == UsabilityError(A2AErrorCode.A2A_UNSUPPORTED_PROTOCOL_VERSION)
    assert cp.select_interface(card(iface("https://a", "banana"))) == UsabilityError(
        A2AErrorCode.A2A_UNSUPPORTED_PROTOCOL_VERSION
    )


def test_grpc_only_and_empty_are_no_compatible_binding():
    expected = UsabilityError(A2AErrorCode.A2A_NO_COMPATIBLE_BINDING)
    assert (
        cp.select_interface(card(iface("https://a", "1.0", binding="GRPC"))) == expected
    )
    assert (
        cp.select_interface(card(iface("https://a", "1.0", binding="HTTP+JSON")))
        == expected
    )
    assert cp.select_interface(card()) == expected


def test_selection_carries_tenant_and_normalizes_binding():
    sel = cp.select_interface(
        card(iface("https://a", "1.0", binding="jsonrpc", tenant="t1"))
    )
    assert (sel.binding, sel.tenant, sel.protocol_version) == ("JSONRPC", "t1", "1.0")


# ------------------------------------------------------ security warnings


def schemes(*s):
    return {
        "security_schemes": tuple(s),
        "security_requirements": tuple((x.name,) for x in s),
    }


API_HEADER = CardSecurityScheme(
    name="k", kind="api_key", location="header", param_name="X-Key"
)
API_QUERY = CardSecurityScheme(
    name="q", kind="api_key", location="query", param_name="key"
)
BEARER = CardSecurityScheme(name="b", kind="http", http_scheme="bearer")
BASIC = CardSecurityScheme(name="ba", kind="http", http_scheme="basic")
OAUTH = CardSecurityScheme(name="o", kind="oauth2")
MTLS = CardSecurityScheme(name="m", kind="mtls")
OIDC = CardSecurityScheme(name="i", kind="openid_connect")

NONE = ConnectionAuth()
BEARER_AUTH = ConnectionAuth(scheme=AuthScheme.BEARER, token="t")
BASIC_AUTH = ConnectionAuth(scheme=AuthScheme.BASIC, username="u", password="p")
HEADER_KEY = ConnectionAuth(
    scheme=AuthScheme.API_KEY,
    api_key_location="header",
    api_key_name="X-Key",
    api_key_value="v",
)
QUERY_KEY = ConnectionAuth(
    scheme=AuthScheme.API_KEY,
    api_key_location="query",
    api_key_name="key",
    api_key_value="v",
)


def codes(info, auth):
    return [w.code for w in cp.evaluate_security(info, auth)]


def test_no_requirements_no_warning():
    assert codes(card(), NONE) == []


@pytest.mark.parametrize(
    ("scheme", "auth"),
    [
        (API_HEADER, HEADER_KEY),
        (API_QUERY, QUERY_KEY),
        (BEARER, BEARER_AUTH),
        (BASIC, BASIC_AUTH),
    ],
)
def test_matching_auth_no_warning(scheme, auth):
    assert codes(card(**schemes(scheme)), auth) == []


@pytest.mark.parametrize(
    ("scheme", "auth"),
    [
        (API_HEADER, NONE),
        (API_HEADER, QUERY_KEY),
        (API_QUERY, HEADER_KEY),
        (BEARER, BASIC_AUTH),
        (BASIC, BEARER_AUTH),
        (BEARER, NONE),
    ],
)
def test_mismatching_auth_warns(scheme, auth):
    assert codes(card(**schemes(scheme)), auth) == [WarningCode.AUTH_MISMATCH]


@pytest.mark.parametrize("scheme", [OAUTH, OIDC, MTLS])
def test_unsupported_only_schemes(scheme):
    assert codes(card(**schemes(scheme)), BEARER_AUTH) == [
        WarningCode.AUTH_UNSUPPORTED_SCHEME
    ]


def test_or_of_ands_one_satisfiable_alternative_is_enough():
    info = card(
        security_schemes=(OAUTH, BEARER), security_requirements=(("o",), ("b",))
    )
    assert codes(info, BEARER_AUTH) == []
    assert codes(info, NONE) == [
        WarningCode.AUTH_MISMATCH
    ]  # one alternative is supported: plain mismatch


def test_and_requirement_needs_all_schemes():
    info = card(security_schemes=(BEARER, OAUTH), security_requirements=(("b", "o"),))
    assert codes(info, BEARER_AUTH) == [WarningCode.AUTH_UNSUPPORTED_SCHEME]


# --------------------------------------------------------------- input modes


def skill(i, modes=()):
    return CardSkill(id=i, input_modes=tuple(modes))


def test_modes_default_when_no_skill_selected():
    info = card(
        default_input_modes=("text/plain", "Image/PNG; q=1"),
        skills=(skill("a", ["application/pdf"]),),
    )
    assert cp.accepted_input_modes(info) == frozenset({"text/plain", "image/png"})


def test_modes_narrow_to_union_of_selected_skills():
    info = card(
        default_input_modes=("text/plain",),
        skills=(skill("a", ["application/pdf"]), skill("b", ["image/png"]), skill("c")),
    )
    assert cp.accepted_input_modes(info, ["a", "b"]) == frozenset(
        {"application/pdf", "image/png"}
    )
    assert cp.accepted_input_modes(info, ["a", "c"]) == frozenset(
        {"text/plain"}
    )  # c declares nothing
    assert cp.accepted_input_modes(info, ["ghost"]) == frozenset({"text/plain"})


def test_no_declared_modes_mean_any():
    assert cp.accepted_input_modes(card()) is None
    assert cp.mime_accepted("application/zip", None)


def test_invalid_only_modes_fail_closed():
    info = card(default_input_modes=("jpeg", "evil.com/x"))
    assert cp.accepted_input_modes(info) == frozenset()
    assert not cp.mime_accepted("image/jpeg", frozenset())
    assert cp.build_preview(info, "https://a.example", cp.UsabilityError(
        A2AErrorCode.A2A_NO_COMPATIBLE_BINDING))["accepted_input_modes"] == []
    assert [w.code for w in cp.evaluate_input_modes(info)] == [cp.WarningCode.INVALID_INPUT_MODES]
    assert cp.evaluate_input_modes(card(default_input_modes=("text/plain",))) == []


def test_preview_modes_null_when_any():
    out = cp.build_preview(card(), "https://a.example", cp.UsabilityError(
        A2AErrorCode.A2A_NO_COMPATIBLE_BINDING))
    assert out["accepted_input_modes"] is None


@pytest.mark.parametrize(
    ("mime", "modes", "expected"),
    [
        ("image/png", {"image/png"}, True),
        ("IMAGE/PNG; charset=x", {"image/png"}, True),
        ("image/jpeg", {"image/*"}, True),
        ("text/plain", {"image/*"}, False),
        ("anything/else", {"*/*"}, True),
        ("application/pdf", {"text/plain"}, False),
        ("", {"text/plain"}, False),
        ("", set(), False),
        ("", None, True),
        ("image/png", set(), False),
        ("image/png", ["IMAGE/*; q=0.5"], True),
        ("image", {"image/*"}, False),
    ],
)
def test_mime_accepted(mime, modes, expected):
    assert cp.mime_accepted(mime, modes) is expected


# ------------------------------------------------------------------- diff


def test_diff_detects_all_changes_and_keeps_removed_selected_skills():
    old = card(
        default_input_modes=("text/plain",),
        skills=(skill("a"), skill("b")),
        **schemes(BEARER),
    )
    new = card(
        default_input_modes=("image/png",), skills=(skill("a"),), **schemes(API_HEADER)
    )
    diff = cp.diff_snapshots(
        old,
        new,
        "https://x.example/rpc",
        "https://evil.example/rpc",
        ["a", "b"],
        cp.origin("https://x.example"),
    )
    assert diff.rpc_url_changed
    assert diff.rpc_origin_now_differs
    assert diff.removed_selected_skills == ("b",)
    assert diff.security_changed
    assert diff.input_modes_changed
    assert diff.has_changes


def test_diff_unusable_new_card_has_no_false_origin_flag():
    info = card()
    diff = cp.diff_snapshots(
        info, info, "https://x.example/rpc", "", [], cp.origin("https://x.example")
    )
    assert diff.rpc_url_changed and not diff.rpc_origin_now_differs


def test_diff_no_change():
    info = card(skills=(skill("a"),), **schemes(BEARER))
    diff = cp.diff_snapshots(
        info,
        info,
        "https://x.example/rpc",
        "https://x.example/rpc",
        ["a"],
        cp.origin("https://x.example"),
    )
    assert not diff.has_changes


def test_origin_difference_is_reported_only_on_transition():
    info = card()
    already = cp.diff_snapshots(
        info,
        info,
        "https://other.example/a",
        "https://other.example/b",
        [],
        cp.origin("https://x.example"),
    )
    assert already.rpc_url_changed and not already.rpc_origin_now_differs


# ------------------------------------------------------------- usability


def spec_like(**kw):
    base = {
        "card_info": card(),
        "rpc_url": "https://a.example/rpc",
        "rpc_binding": "JSONRPC",
        "auth": NONE,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_usability_reasons():
    assert cp.usability(spec_like(), verified=True) == (True, None)
    assert cp.usability(spec_like(), verified=False) == (False, "NOT_VERIFIED")
    assert cp.usability(spec_like(card_info=None), verified=True) == (False, "NO_SNAPSHOT")
    assert cp.usability(spec_like(rpc_url=""), verified=True) == (False, "NO_SNAPSHOT")
    assert cp.usability(spec_like(rpc_binding="GRPC"), verified=True) == (
        False,
        "NO_COMPATIBLE_BINDING",
    )
    assert cp.usability(spec_like(auth=ConnectionAuth(scheme=AuthScheme.BEARER)), verified=True) == (
        False,
        "MISSING_CREDENTIALS",
    )
    assert cp.usability(
        spec_like(auth=ConnectionAuth(scheme=AuthScheme.API_KEY, api_key_name="k")),
        verified=True,
    ) == (
        False,
        "MISSING_CREDENTIALS",
    )
    assert cp.usability(spec_like(auth=BASIC_AUTH), verified=True) == (True, None)


# ---------------------------------------------------------------- preview


def test_preview_usable_flags_origin_difference_and_strips_query():
    info = card(
        iface("https://rpc.other.example/a", "1.0"),
        skills=(skill("a", ["text/plain"]),),
    )
    sel = cp.select_interface(info)
    preview = cp.build_preview(
        info, "https://card.example/.well-known/agent-card.json?key=SECRET", sel
    )
    assert preview["usable"] is True
    assert preview["rpc_origin_differs"] is True
    assert preview["card_url"] == "https://card.example/.well-known/agent-card.json"
    assert "SECRET" not in repr(preview)
    assert preview["skills"][0]["id"] == "a"


def test_preview_unusable_carries_reason():
    info = card(iface("https://a", "1.0", binding="GRPC"))
    preview = cp.build_preview(
        info, "https://card.example/c.json", cp.select_interface(info)
    )
    assert preview["usable"] is False
    assert preview["unusable_reason"] == "A2A_NO_COMPATIBLE_BINDING"
    assert preview["rpc_url"] is None
