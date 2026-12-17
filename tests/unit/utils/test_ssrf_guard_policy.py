"""Unit tests for ``SsrfPolicy`` and the policy-aware paths of ``utils.ssrf_guard``."""

import asyncio
import ipaddress
from unittest.mock import AsyncMock

import pytest

from utils import ssrf_guard
from utils.ssrf_guard import DEFAULT_POLICY, SsrfPolicy

_SAMPLES = [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "::ffff:127.0.0.1", "0.0.0.0",
    "224.0.0.1", "64:ff9b::808:808", "64:ff9b:1::1", "2001::1", "fec0::1", "::0.1.2.3", "192.168.1.1",
    "172.16.0.1", "240.0.0.1", "93.184.216.34", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8",
    "2002:7f00:1::1", "fd00:ec2::254", "100.100.100.200", "not-an-ip",
]


@pytest.mark.parametrize("ip", _SAMPLES)
def test_default_policy_matches_is_blocked_ip(ip):
    assert DEFAULT_POLICY.permits_ip(ip, "example.com") is (not ssrf_guard.is_blocked_ip(ip))


@pytest.mark.parametrize("ip", ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"])
def test_default_policy_permits_public(ip):
    assert DEFAULT_POLICY.permits_ip(ip, "example.com") is True


@pytest.mark.parametrize(
    "ip",
    ["10.0.0.1", "192.168.1.1", "127.0.0.1", "169.254.169.254", "100.64.0.1", "::1", "fec0::1", "2001::1", "::ffff:8.8.8.8", "not-an-ip"],
)
def test_default_policy_blocks_private(ip):
    assert DEFAULT_POLICY.permits_ip(ip, "example.com") is False


def test_host_entry_permits_only_listed_hostname():
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"Agents.Internal"}))
    assert policy.permits_ip("10.1.2.3", "agents.internal")
    assert policy.permits_ip("10.1.2.3", "AGENTS.internal.")
    assert not policy.permits_ip("10.1.2.3", "other.internal")
    assert not policy.permits_ip("10.1.2.3", "sub.agents.internal")  # no wildcards
    assert not policy.permits_ip("10.1.2.3", None)


def test_cidr_entry():
    policy = SsrfPolicy(allowed_private_networks=(ipaddress.ip_network("10.0.0.0/8"),))
    assert policy.permits_ip("10.20.0.5", "x")
    assert not policy.permits_ip("192.168.1.10", "x")


_HARD = [
    "127.0.0.1", "::1", "0.0.0.0", "169.254.169.254", "224.0.0.1", "fd00:ec2::254", "fd00:ec2::1",
    "100.100.100.200", "0.1.2.3", "192.0.0.8",
]


@pytest.mark.parametrize("ip", _HARD)
def test_hard_blocked_stay_blocked_even_if_listed(ip):
    policy = SsrfPolicy(
        allowed_private_hosts=frozenset({ip, "evil.internal"}),
        allowed_private_networks=tuple(
            ipaddress.ip_network(n)
            for n in ("127.0.0.0/8", "169.254.0.0/16", "fd00::/8", "100.64.0.0/10", "0.0.0.0/8", "192.0.0.0/24", ip + ("/128" if ":" in ip else "/32"))
        ),
    )
    assert not policy.permits_ip(ip, "evil.internal")
    assert not policy.permits_ip(ip, ip)


@pytest.mark.parametrize("ip", ["64:ff9b::a00:1", "2001::1", "2002:a00:1::1", "::ffff:10.0.0.1", "::10.0.0.1", "fec0::1"])
def test_ipv6_transition_forms_hard_blocked(ip):
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"h"}), allowed_private_networks=(ipaddress.ip_network("::/0"),))
    assert not policy.permits_ip(ip, "h")


def test_plain_http_only_for_allowlisted():
    policy = SsrfPolicy(
        allowed_private_hosts=frozenset({"agents.internal"}),
        allowed_private_networks=(ipaddress.ip_network("10.0.0.0/8"),),
        allowed_schemes=("https", "http"),
        plain_http_only_for_allowlisted=True,
    )
    assert policy.check_url("http://public.example/x").reason == "scheme"
    assert policy.check_url("http://agents.internal/x") is None
    assert policy.check_url("http://AGENTS.internal./x") is None
    assert policy.check_url("http://10.1.1.1/x") is None
    assert policy.check_url("http://192.168.1.1/x").reason == "scheme"
    assert policy.check_url("https://public.example/x") is None
    assert DEFAULT_POLICY.check_url("ftp://a/b").reason == "scheme"


async def test_validate_url_async(monkeypatch):
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"agents.internal"}))

    async def _resolve(host):
        return ["10.1.2.3"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _resolve)
    assert await ssrf_guard.validate_url_async("https://agents.internal/", policy=policy) is None
    assert (await ssrf_guard.validate_url_async("https://other.internal/", policy=policy)).reason == "blocked"
    assert (await ssrf_guard.validate_url_async("https://agents.internal/")).reason == "blocked"

    async def _fail(host):
        raise ssrf_guard.socket.gaierror("nope")

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _fail)
    assert (await ssrf_guard.validate_url_async("https://x.example/")).reason == "unresolvable"


async def test_rebinding_to_unlisted_ip_blocked_without_connect(monkeypatch):
    policy = SsrfPolicy(allowed_private_networks=(ipaddress.ip_network("10.1.0.0/16"),))
    backend = ssrf_guard._PinnedBackend(policy=policy)

    async def _resolve(host):
        return ["10.1.2.3", "10.9.9.9"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _resolve)
    fake_connect = AsyncMock(return_value="stream")
    monkeypatch.setattr(backend._inner, "connect_tcp", fake_connect)
    with pytest.raises(ssrf_guard.SsrfBlockedError):
        await backend.connect_tcp("agents.internal", 443)
    fake_connect.assert_not_called()

    async def _resolve_ok(host):
        return ["10.1.2.3"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _resolve_ok)
    assert await backend.connect_tcp("agents.internal", 443) == "stream"


async def test_rebinding_to_metadata_blocked_even_for_listed_host(monkeypatch):
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"agents.internal"}))
    backend = ssrf_guard._PinnedBackend(policy=policy)

    async def _resolve(host):
        return ["10.1.2.3", "169.254.169.254"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _resolve)
    fake_connect = AsyncMock()
    monkeypatch.setattr(backend._inner, "connect_tcp", fake_connect)
    with pytest.raises(ssrf_guard.SsrfBlockedError):
        await backend.connect_tcp("agents.internal", 443)
    fake_connect.assert_not_called()


def test_pinned_async_transport_accepts_policy():
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"agents.internal"}))
    transport = ssrf_guard.pinned_async_transport(policy=policy)
    assert transport._pool._network_backend._policy is policy


def test_is_hard_blocked_ip_public_and_forbidden_header_helpers():
    assert ssrf_guard.is_hard_blocked_ip("169.254.169.254")
    assert not ssrf_guard.is_hard_blocked_ip("10.0.0.1")
    assert not ssrf_guard.is_hard_blocked_ip("8.8.8.8")
    for name in ("Host", "content-length", "Transfer-Encoding", "Connection", "TE", "Upgrade", "Trailer",
                 "Proxy-Authorization", "proxy-x", "Accept-Encoding"):
        assert ssrf_guard.is_forbidden_request_header(name), name
    for name in ("Authorization", "X-Api-Key", "Accept"):
        assert not ssrf_guard.is_forbidden_request_header(name), name


def test_policy_normalization_and_type_errors():
    policy = SsrfPolicy(allowed_private_networks=("10.0.0.0/8", ipaddress.ip_network("fd12::/16")))
    assert all(isinstance(n, (ipaddress.IPv4Network, ipaddress.IPv6Network)) for n in policy.allowed_private_networks)
    assert policy.permits_ip("10.2.3.4", "x") and policy.permits_ip("fd12::1", "x")
    with pytest.raises(TypeError):
        SsrfPolicy(allowed_private_hosts="agents.internal")
    with pytest.raises(TypeError):
        SsrfPolicy(allowed_schemes="https")
    with pytest.raises(TypeError):
        SsrfPolicy(allowed_private_networks="10.0.0.0/8")
    with pytest.raises(ValueError):
        SsrfPolicy(allowed_private_networks=("not-a-network",))


def test_http_ip_literal_hard_blocked_listed_host_rejected_early():
    policy = SsrfPolicy(
        allowed_private_hosts=frozenset({"169.254.169.254", "10.1.1.1"}),
        allowed_schemes=("https", "http"),
        plain_http_only_for_allowlisted=True,
    )
    assert policy.check_url("http://169.254.169.254/").reason == "scheme"
    assert policy.check_url("http://10.1.1.1/") is None
    assert policy.check_url("http://8.8.8.8/").reason == "scheme"


async def test_validate_url_async_hard_blocked_for_allowlisted_host(monkeypatch):
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"agents.internal"}))

    async def _resolve(host):
        return ["169.254.169.254"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _resolve)
    assert (await ssrf_guard.validate_url_async("https://agents.internal/", policy=policy)).reason == "blocked"


async def test_validate_url_async_multi_ip_one_not_permitted(monkeypatch):
    policy = SsrfPolicy(allowed_private_networks=(ipaddress.ip_network("10.1.0.0/16"),))

    async def _resolve(host):
        return ["10.1.0.1", "10.2.0.1"]

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _resolve)
    assert (await ssrf_guard.validate_url_async("https://agents.internal/", policy=policy)).reason == "blocked"


async def test_validate_url_async_dns_timeout(monkeypatch):
    async def _never(host):
        await asyncio.Event().wait()

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _never)
    result = await ssrf_guard.validate_url_async("https://x.example/", timeout_s=0.05)
    assert result.reason == "unresolvable"
    assert "timed out" in result.message


def test_validate_url_sync_accepts_policy(monkeypatch):
    policy = SsrfPolicy(allowed_private_hosts=frozenset({"agents.internal"}))
    monkeypatch.setattr(ssrf_guard, "resolve_host", lambda host: ["10.1.2.3"])
    assert ssrf_guard.validate_url("https://agents.internal/", policy=policy) is None
    assert ssrf_guard.validate_url("https://agents.internal/").reason == "blocked"


async def test_pinned_backend_dns_timeout_maps_to_connect_timeout(monkeypatch):
    backend = ssrf_guard._PinnedBackend(connect_timeout_s=5.0)

    async def _never(host):
        await asyncio.Event().wait()

    monkeypatch.setattr(ssrf_guard, "resolve_host_async", _never)
    fake_connect = AsyncMock()
    monkeypatch.setattr(backend._inner, "connect_tcp", fake_connect)
    with pytest.raises(ssrf_guard.httpcore.ConnectTimeout):
        await backend.connect_tcp("slow.example", 443, timeout=0.05)
    fake_connect.assert_not_called()


class _Resp:
    def __init__(self, status, headers=None, chunks=()):
        self.status, self.headers, self._chunks = status, headers or [], chunks

    async def aiter_stream(self):
        for c in self._chunks:
            yield c


class _CM:
    def __init__(self, r):
        self.r = r

    async def __aenter__(self):
        return self.r

    async def __aexit__(self, *a):
        return False


def _patch_pool(monkeypatch, responses):
    seen = []

    class _Pool:
        def __init__(self, **kwargs):
            self._responses = list(responses)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, headers=None):
            seen.append((url, dict(headers or [])))
            return _CM(self._responses.pop(0))

    monkeypatch.setattr(ssrf_guard.httpcore, "AsyncConnectionPool", _Pool)
    return seen


async def test_fetch_bytes_strips_headers_on_cross_origin_redirect(monkeypatch):
    seen = _patch_pool(
        monkeypatch,
        [
            _Resp(302, [(b"location", b"/same")]),
            _Resp(302, [(b"location", b"https://other.example/x")]),
            _Resp(200, chunks=[b"ok"]),
        ],
    )
    result = await ssrf_guard.fetch_bytes(
        "https://a.example/start", max_bytes=100, headers={"Authorization": "Bearer t"}
    )
    assert result.content == b"ok"
    assert seen[0][1][b"authorization"] == b"Bearer t"
    assert seen[1][1][b"authorization"] == b"Bearer t"  # same origin
    assert b"authorization" not in seen[2][1]
    assert seen[2][1][b"accept-encoding"] == b"identity"


async def test_fetch_bytes_no_headers_by_default(monkeypatch):
    seen = _patch_pool(monkeypatch, [_Resp(200, chunks=[b"ok"])])
    await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100)
    assert seen[0][1] == {b"accept-encoding": b"identity"}


async def test_fetch_bytes_headers_not_resent_on_a_b_a_redirect(monkeypatch):
    seen = _patch_pool(
        monkeypatch,
        [
            _Resp(302, [(b"location", b"https://b.example/x")]),
            _Resp(302, [(b"location", b"https://a.example/back")]),
            _Resp(200, chunks=[b"ok"]),
        ],
    )
    await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100, headers={"Authorization": "t"})
    assert b"authorization" in seen[0][1]
    assert b"authorization" not in seen[1][1]
    assert b"authorization" not in seen[2][1]


async def test_fetch_bytes_same_host_https_to_http_drops_headers(monkeypatch):
    seen = _patch_pool(
        monkeypatch,
        [_Resp(302, [(b"location", b"http://a.example/x")]), _Resp(200, chunks=[b"ok"])],
    )
    await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100, headers={"Authorization": "t"})
    assert b"authorization" not in seen[1][1]


async def test_fetch_bytes_drops_forbidden_headers_and_ignores_accept_encoding(monkeypatch):
    seen = _patch_pool(monkeypatch, [_Resp(200, chunks=[b"ok"])])
    await ssrf_guard.fetch_bytes(
        "https://a.example/",
        max_bytes=100,
        headers={"Host": "evil", "Content-Length": "1", "Proxy-Foo": "x", "Accept-Encoding": "gzip", "X-Key": "k"},
    )
    assert seen[0][1] == {b"accept-encoding": b"identity", b"x-key": b"k"}


@pytest.mark.parametrize("value", ["a\r\nHost: evil", "a\nb", "a\x00b", "caf\u20ac"])
async def test_fetch_bytes_invalid_header_value_rejected_without_leaking(monkeypatch, value):
    _patch_pool(monkeypatch, [_Resp(200, chunks=[b"ok"])])
    with pytest.raises(ssrf_guard.FetchInvalidHeaderError) as info:
        await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100, headers={"X-Key": value})
    assert value not in str(info.value)
    assert isinstance(info.value, ssrf_guard.FetchError)


async def test_fetch_bytes_bad_url_same_error_with_or_without_headers(monkeypatch):
    _patch_pool(monkeypatch, [])
    for headers in (None, {"Authorization": "t"}):
        with pytest.raises(ssrf_guard.SsrfBlockedError):
            await ssrf_guard.fetch_bytes("ftp://a.example/", max_bytes=100, headers=headers)


async def test_fetch_bytes_custom_policy_reaches_backend_and_checks_each_hop(monkeypatch):
    policy = SsrfPolicy(
        allowed_private_hosts=frozenset({"agents.internal"}),
        allowed_schemes=("https", "http"),
        plain_http_only_for_allowlisted=True,
    )
    captured = {}

    class _Pool:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, headers=None):
            return _CM(_Resp(302, [(b"location", b"http://public.example/x")]))

    monkeypatch.setattr(ssrf_guard.httpcore, "AsyncConnectionPool", _Pool)
    with pytest.raises(ssrf_guard.SsrfBlockedError):
        await ssrf_guard.fetch_bytes("https://agents.internal/", max_bytes=100, policy=policy)
    assert captured["network_backend"]._policy is policy


@pytest.mark.parametrize("value", [" SECRET", "SECRET ", "SE\x0bCRET", "SE\x0cCRET", "SE\x7fCRET", "\tSECRET"])
async def test_fetch_bytes_h11_invalid_values_rejected_up_front(monkeypatch, value):
    _patch_pool(monkeypatch, [])
    with pytest.raises(ssrf_guard.FetchInvalidHeaderError) as info:
        await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100, headers={"X-Key": value})
    assert "SECRET" not in str(info.value) and "SE" not in str(info.value)


async def test_fetch_bytes_internal_tab_allowed(monkeypatch):
    seen = _patch_pool(monkeypatch, [_Resp(200, chunks=[b"ok"])])
    await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100, headers={"X-Key": "a\tb"})
    assert seen[0][1][b"x-key"] == b"a\tb"


async def test_local_protocol_error_message_not_forwarded(monkeypatch):
    class _Pool:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, headers=None):
            raise ssrf_guard.httpcore.LocalProtocolError("Illegal header value b'SECRET '")

    monkeypatch.setattr(ssrf_guard.httpcore, "AsyncConnectionPool", _Pool)
    with pytest.raises(ssrf_guard.FetchTransportError) as info:
        await ssrf_guard.fetch_bytes("https://a.example/", max_bytes=100)
    assert "SECRET" not in str(info.value)
