"""Unit tests for ``connectors.core.jwks.AsyncJwksCache`` (mocked transport, injected clock)."""

import asyncio
import dataclasses
import gc
import json
import logging
import socket
import uuid
import weakref

import httpx
import jwt
import pytest
from connectors.core.jwks import AsyncJwksCache, JwksFetchError, KeysUnavailableError
from cryptography.hazmat.primitives.asymmetric import rsa
from utils.ssrf_guard import FetchUnresolvableError, SsrfBlockedError

_REAL_ASYNC_CLIENT = httpx.AsyncClient
META = "https://login.example.com/secret-meta-path/openid"
JWKS = "https://keys.example.com/secret-keys-path/jwks"
HOSTS = frozenset({"login.example.com", "keys.example.com"})


def _jwk(kid: str, **extra) -> dict:
    return {"kty": "RSA", "kid": kid, "n": "SECRETMODULUS", "e": "AQAB", **extra}


class Net:
    def __init__(self, monkeypatch, keys=None, jwks_uri=JWKS):
        self.seen: list[httpx.Request] = []
        self.keys = keys if keys is not None else [_jwk("a", endorsements=["msteams"])]
        self.jwks_uri = jwks_uri
        self.fail: Exception | bool = False
        self.status = 200
        self.jwks_status = 200
        self.raw: bytes | None = None
        self.headers: dict[str, str] = {}
        self.sleep = 0.01

        async def respond(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            await asyncio.sleep(self.sleep)
            if self.fail:
                raise self.fail if isinstance(self.fail, Exception) else httpx.ConnectError("boom")
            is_meta = request.url.path.endswith("/openid")
            status = self.status if is_meta else self.jwks_status
            if status != 200:
                return httpx.Response(status, headers={"location": "https://evil.example.net/x"})
            if self.raw is not None:
                return httpx.Response(200, content=self.raw, headers=self.headers)
            if is_meta:
                return httpx.Response(200, json={"jwks_uri": self.jwks_uri})
            return httpx.Response(200, json={"keys": self.keys}, headers=self.headers)

        def factory(*args, **kwargs):
            options = {k: v for k, v in kwargs.items() if k != "transport"}
            return _REAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(respond), **options)

        monkeypatch.setattr(httpx, "AsyncClient", factory)

    @property
    def keys_downloads(self) -> int:
        return sum(1 for r in self.seen if r.url.path.endswith("/jwks"))

    @property
    def meta_downloads(self) -> int:
        return sum(1 for r in self.seen if r.url.path.endswith("/openid"))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _cache(clock, **kw):
    params = {"metadata_url": META, "jwks_url": None, "allowed_hosts": HOSTS, "clock": clock, "rng": lambda: 0.0}
    params.update(kw)
    return AsyncJwksCache(**params)


@pytest.fixture
def clock():
    return Clock()


async def test_fetch_then_ttl_then_expiry(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    snap = await cache.snapshot_for("a")
    assert [r.url.path for r in net.seen] == ["/secret-meta-path/openid", "/secret-keys-path/jwks"]
    assert snap.fetched_at == clock.t
    clock.t += 43_000
    await cache.snapshot_for("a")
    assert len(net.seen) == 2
    clock.t += 1_000
    await cache.snapshot_for("a")
    assert len(net.seen) == 4


async def test_direct_jwks_url_skips_metadata(monkeypatch, clock):
    net = Net(monkeypatch)
    await _cache(clock, metadata_url=None, jwks_url=JWKS).snapshot_for(None)
    assert [r.url.path for r in net.seen] == ["/secret-keys-path/jwks"]


def test_constructor_validation(clock):
    with pytest.raises(ValueError):
        _cache(clock, jwks_url=JWKS)
    with pytest.raises(ValueError):
        _cache(clock, metadata_url=None, jwks_url=None)
    with pytest.raises(ValueError):
        _cache(clock, metadata_url="http://login.example.com/x")
    with pytest.raises(ValueError):
        _cache(clock, metadata_url="https://other.example.org/x")
    for cap in (0.0, -1.0):
        with pytest.raises(ValueError):
            _cache(clock, cold_backoff_cap_s=cap)


async def test_unknown_kid_one_refresh_then_throttled(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    await cache.snapshot_for("a")
    clock.t += 301
    await cache.snapshot_for("zzz")
    assert net.keys_downloads == 2
    for _ in range(100):
        snap = await cache.snapshot_for(uuid.uuid4().hex)
    assert net.keys_downloads == 2
    assert "a" in snap.keys
    clock.t += 301
    await cache.snapshot_for("another")
    assert net.keys_downloads == 3


async def test_cold_failure_uses_short_backoff_and_single_flight(monkeypatch, clock):
    net = Net(monkeypatch)
    net.fail = True
    cache = _cache(clock)
    results = await asyncio.gather(*(cache.snapshot_for("a") for _ in range(5)), return_exceptions=True)
    assert all(isinstance(r, KeysUnavailableError) for r in results)
    assert len(net.seen) == 1
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    assert len(net.seen) == 1
    clock.t += 3  # backoff is 1s * 2**1 = 2s, far below 300s
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    assert len(net.seen) == 2
    clock.t += 5  # backoff doubled to 4s
    net.fail = False
    assert "a" in (await cache.snapshot_for("a")).keys


async def test_warm_kid_miss_stays_throttled_at_min_interval(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    await cache.snapshot_for("a")
    net.fail = True
    clock.t += 301
    await cache.snapshot_for("zzz")  # failed refresh, stale keys served
    n = len(net.seen)
    clock.t += 10
    await cache.snapshot_for("yyy")
    assert len(net.seen) == n


async def test_ttl_expired_but_throttled_serves_cached_without_download(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock, ttl_s=100, min_refresh_interval_s=300, max_stale_s=1000)
    await cache.snapshot_for("a")
    net.fail = True
    clock.t += 350
    await cache.snapshot_for("a")  # expired: attempt (fails), stale keys served
    count = len(net.seen)
    clock.t += 50
    assert "a" in (await cache.snapshot_for("a")).keys
    assert len(net.seen) == count


async def test_single_flight_on_cold_start(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    results = await asyncio.gather(*(cache.snapshot_for("a") for _ in range(20)))
    assert net.keys_downloads == 1 and net.meta_downloads == 1
    assert all("a" in r.keys for r in results)


async def test_single_flight_unknown_kid_on_warm_cache(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    await cache.snapshot_for("a")
    clock.t += 301
    await asyncio.gather(*(cache.snapshot_for(f"k{i}") for i in range(20)))
    assert net.keys_downloads == 2 and net.meta_downloads == 2


async def test_stale_keys_used_within_max_stale_then_unavailable(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    await cache.snapshot_for("a")
    net.fail = True
    clock.t += 50_000
    assert "a" in (await cache.snapshot_for("a")).keys
    assert len(net.seen) == 3  # the refresh was attempted (metadata failed)
    clock.t += 400_000
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")


async def test_max_stale_exact_boundary(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock, ttl_s=100, max_stale_s=1000)
    await cache.snapshot_for("a")
    net.fail = True
    clock.t += 1000
    assert "a" in (await cache.snapshot_for("a")).keys
    clock.t += 0.001
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")


@pytest.mark.parametrize("exc", [
    FetchUnresolvableError("host secret.internal"), SsrfBlockedError("host secret.internal"),
    httpx.InvalidURL("secret.internal"), httpx.StreamError("secret.internal"), RecursionError("secret.internal"),
])
async def test_transport_errors_fall_back_to_stale_or_unavailable(monkeypatch, clock, exc):
    net = Net(monkeypatch)
    net.fail = exc
    with pytest.raises(KeysUnavailableError) as info:
        await _cache(clock).snapshot_for("a")
    assert "secret" not in str(info.value) and "example.com" not in str(info.value)
    net.fail = False
    warm = _cache(clock)
    await warm.snapshot_for("a")
    net.fail = exc
    clock.t += 50_000
    assert "a" in (await warm.snapshot_for("a")).keys


async def test_cancelled_fetch_restores_attempt_state(monkeypatch, clock):
    net = Net(monkeypatch)
    net.sleep = 5
    cache = _cache(clock)
    task = asyncio.create_task(cache.snapshot_for("a"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    net.sleep = 0
    assert "a" in (await cache.snapshot_for("a")).keys
    assert net.meta_downloads == 2


async def test_overall_deadline_is_a_normal_failure(monkeypatch, clock):
    net = Net(monkeypatch)
    net.sleep = 0.07  # each request is under fetch_timeout_s, only the total (0.1s) deadline fails it
    with pytest.raises(KeysUnavailableError):
        await _cache(clock, fetch_timeout_s=0.05).snapshot_for("a")
    assert net.meta_downloads == 1


async def test_cancelled_holder_with_queued_waiters_one_more_download(monkeypatch, clock):
    net = Net(monkeypatch)
    net.sleep = 0.2
    cache = _cache(clock)
    holder = asyncio.create_task(cache.snapshot_for("a"))
    await asyncio.sleep(0.02)
    waiters = [asyncio.create_task(cache.snapshot_for("a")) for _ in range(5)]
    await asyncio.sleep(0.02)
    holder.cancel()
    net.sleep = 0
    results = await asyncio.gather(*waiters)
    assert all("a" in r.keys for r in results)
    assert net.meta_downloads == 2 and net.keys_downloads == 1


async def test_backoff_first_delay_jitter_and_cap(monkeypatch, clock):
    net = Net(monkeypatch)
    net.fail = True
    cache = _cache(clock, rng=lambda: 1.0, backoff_base_s=2.0)
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    assert cache._next_backoff() == pytest.approx(2.0 * 1.25)  # first delay is base, plus jitter
    cache._failures = 1_000_000
    assert cache._next_backoff() == 60.0
    small = _cache(clock, min_refresh_interval_s=10)
    small._failures = 1_000_000
    assert small._next_backoff() == 10


async def test_long_outage_recovers_within_a_minute(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock, ttl_s=100, max_stale_s=1000)
    await cache.snapshot_for("a")
    net.fail = True
    for _ in range(50):  # saturate the failure counter while stale keys are still served
        clock.t += 301
        try:
            await cache.snapshot_for("a")
        except KeysUnavailableError:
            break
    clock.t += 5000
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    net.fail = False
    clock.t += 61
    assert "a" in (await cache.snapshot_for("a")).keys


async def test_cache_works_from_two_loops_in_two_threads_with_one_download(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)

    def in_new_loop(kid: str):
        async def run():
            snapshots = await asyncio.gather(*(cache.snapshot_for(kid) for _ in range(5)))  # single flight per loop
            return snapshots[0]

        return asyncio.run(run())

    first = await asyncio.to_thread(in_new_loop, "a")  # cold: this loop downloads (metadata + keys)
    downloads = len(net.seen)
    second = await asyncio.to_thread(in_new_loop, "a")  # another thread and loop: shared keys, nothing to download
    third = await cache.snapshot_for("a")  # and this loop too
    assert "a" in first.keys and second.keys == first.keys == third.keys
    assert len(net.seen) == downloads
    # An unknown kid from any loop is limited by the shared throttle: still no extra download.
    assert "a" in (await asyncio.to_thread(in_new_loop, "unknown")).keys
    assert "a" in (await cache.snapshot_for("unknown")).keys
    assert len(net.seen) == downloads


async def test_cold_cache_claimed_by_one_loop_is_not_downloaded_twice(monkeypatch, clock):
    net = Net(monkeypatch)
    cache = _cache(clock)
    cache._last_attempt = clock()  # another loop's refresh is in flight (claimed, nothing stored yet)
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    assert net.seen == []


@pytest.mark.parametrize("kwargs", [
    {"ttl_s": 0}, {"min_refresh_interval_s": -1}, {"max_stale_s": 10, "ttl_s": 20}, {"fetch_timeout_s": 0},
    {"max_response_bytes": 0}, {"max_keys": 0}, {"backoff_base_s": 0},
])
def test_constructor_rejects_bad_numbers(clock, kwargs):
    with pytest.raises(ValueError):
        _cache(clock, **kwargs)


async def test_identity_encoding_and_content_length_cap(monkeypatch, clock):
    net = Net(monkeypatch)
    await _cache(clock).snapshot_for("a")
    assert all(r.headers["accept-encoding"] == "identity" for r in net.seen)
    net2 = Net(monkeypatch)
    net2.headers = {"content-length": "999999"}
    net2.raw = b"{}"
    cache = _cache(clock, jwks_url=JWKS, metadata_url=None, max_response_bytes=1000)
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")


async def test_only_rsa_sig_public_scalar_keys_are_kept(monkeypatch, clock):
    keys = [
        _jwk("ok"), _jwk("ec", kty="EC"), _jwk("enc", use="enc"), _jwk("priv", d="x"), _jwk("nested", x={"a": 1}),
        _jwk("k" * 257), _jwk("listobj", x=[{"a": 1}]), _jwk("sig", use="sig"), _jwk("hs", alg="HS256"), _jwk("rs", alg="RS256"),
    ]
    Net(monkeypatch, keys=keys)
    snap = await _cache(clock).snapshot_for("ok")
    assert list(snap.keys) == ["ok", "sig", "rs"]


async def test_never_had_keys_is_unavailable(monkeypatch, clock):
    net = Net(monkeypatch)
    net.fail = True
    with pytest.raises(KeysUnavailableError):
        await _cache(clock).snapshot_for("a")


@pytest.mark.parametrize("uri", [
    "https://evil.example.net/jwks", "http://keys.example.com/jwks", "ftp://keys.example.com/x",
    "https://user:pw@keys.example.com/jwks", "https://keys.example.com:8443/jwks",
    "https://keys.example.com./jwks", "https://keys.exampl\u00e9.com/jwks", "https://evil.example.net\\@keys.example.com/jwks",
])
async def test_bad_jwks_uri_is_never_requested(monkeypatch, clock, uri):
    net = Net(monkeypatch, jwks_uri=uri)
    with pytest.raises(KeysUnavailableError):
        await _cache(clock).snapshot_for("a")
    assert [r.url.path for r in net.seen] == ["/secret-meta-path/openid"]


async def test_redirect_is_error_and_not_followed(monkeypatch, clock):
    net = Net(monkeypatch)
    net.status = 302
    with pytest.raises(KeysUnavailableError):
        await _cache(clock).snapshot_for("a")
    assert all(r.url.host != "evil.example.net" for r in net.seen)
    assert len(net.seen) == 1


async def test_jwks_redirect_after_good_metadata(monkeypatch, clock):
    net = Net(monkeypatch)
    net.jwks_status = 302
    with pytest.raises(KeysUnavailableError):
        await _cache(clock).snapshot_for("a")
    assert net.meta_downloads == 1 and net.keys_downloads == 1
    assert all(r.url.host != "evil.example.net" for r in net.seen)


async def test_response_over_cap_is_error(monkeypatch, clock):
    net = Net(monkeypatch)
    net.raw = b"x" * 2000
    with pytest.raises(KeysUnavailableError):
        await _cache(clock, max_response_bytes=1000).snapshot_for("a")


async def test_invalid_keys_discarded_and_max_keys_truncates(monkeypatch, clock):
    keys = [{"kty": "RSA"}, {"kid": "nokty"}, {"kid": 1, "kty": "RSA"}, "junk"] + [_jwk(f"k{i}") for i in range(10)]
    Net(monkeypatch, keys=keys)
    snap = await _cache(clock, max_keys=3).snapshot_for("k0")
    assert list(snap.keys) == ["k0", "k1", "k2"]


async def test_snapshot_is_immutable_and_jwk_usable_by_pyjwt(monkeypatch, clock):
    Net(monkeypatch)
    snap = await _cache(clock).snapshot_for("a")
    with pytest.raises(TypeError):
        snap.keys["x"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        snap.keys["a"]["kid"] = "b"  # type: ignore[index]
    with pytest.raises((AttributeError, TypeError)):
        snap.keys["a"]["endorsements"].append("x")  # type: ignore[attr-defined]
    assert snap.keys["a"]["endorsements"] == ("msteams",)
    copy = snap.jwk("a")
    copy["kid"] = "mutated"
    copy["endorsements"].append("x")
    assert snap.jwk("a")["kid"] == "a" and snap.keys["a"]["endorsements"] == ("msteams",)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.fetched_at = 0.0  # type: ignore[misc]
    public = rsa.generate_private_key(65537, 2048).public_key()
    real = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public))
    real.update(kid="r", endorsements=["msteams"])
    Net(monkeypatch, keys=[real])
    snap = await _cache(clock).snapshot_for("r")
    assert jwt.PyJWK(snap.jwk("r"), algorithm="RS256").key is not None


async def test_warm_cache_touches_no_sockets(monkeypatch, clock):
    Net(monkeypatch)
    cache = _cache(clock)
    await cache.snapshot_for("a")

    def forbidden(*a, **k):
        raise AssertionError("socket used")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    assert "a" in (await cache.snapshot_for("a")).keys


async def test_no_url_paths_or_key_material_in_logs_or_errors(monkeypatch, clock, caplog):
    net = Net(monkeypatch)
    caplog.set_level(logging.DEBUG)
    captured: list[str] = []

    class _Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(self.format(record))

    grab = _Grab()
    jwks_logger = logging.getLogger("connectors.core.jwks")
    jwks_logger.addHandler(grab)
    monkeypatch.setattr(jwks_logger, "handlers", [*jwks_logger.handlers])
    monkeypatch.setattr(jwks_logger, "disabled", False)
    cache = _cache(clock)
    await cache.snapshot_for("a")
    net.fail = True
    clock.t += 50_000
    await cache.snapshot_for("a")
    net.status = 302
    clock.t += 400_000
    with pytest.raises(KeysUnavailableError) as info:
        await cache.snapshot_for("a")
    jwks_logger.removeHandler(grab)
    text = caplog.text + "\n".join(captured) + str(info.value) + str(JwksFetchError())
    assert "jwks.refresh outcome=ok keys=1 host=keys.example.com" in text
    assert "outcome=stale keys=1 host=login.example.com" in text and "outcome=failed" in text
    for secret in ("secret-meta-path", "secret-keys-path", "SECRETMODULUS", "evil.example.net"):
        assert secret not in text


async def test_cold_download_in_flight_on_another_loop_is_not_repeated_after_the_backoff(monkeypatch, clock):
    net = Net(monkeypatch)
    net.sleep = 0.6  # the first download stays blocked on its own loop
    cache = _cache(clock)

    def first_loop():
        return asyncio.run(cache.snapshot_for("a"))

    worker = asyncio.create_task(asyncio.to_thread(first_loop))
    while not net.seen:
        await asyncio.sleep(0.01)
    clock.t += 2.0  # beyond the 1 s cold backoff, still inside the 2 * fetch_timeout_s deadline
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    assert len(net.seen) == 1
    assert "a" in (await worker).keys
    assert cache._inflight is None


async def test_budget_denial_is_a_deferral_not_a_failure(monkeypatch, clock):
    net = Net(monkeypatch)
    allowed = [True]
    cache = _cache(clock, download_allowed=lambda: allowed[0])
    await cache.snapshot_for("a")
    clock.t += 43_300  # expired: wants a refresh
    allowed[0] = False
    assert "a" in (await cache.snapshot_for("a")).keys  # stale keys still served
    assert cache._failures == 0 and len(net.seen) == 2
    await cache.snapshot_for("a")  # inside the deferral window: no new attempt
    clock.t += 2.1
    allowed[0] = True
    await cache.snapshot_for("a")
    assert len(net.seen) == 4 and cache._failures == 0


async def test_budget_denial_on_a_cold_cache_fails_closed_and_retries_soon(monkeypatch, clock):
    net = Net(monkeypatch)
    allowed = [False]
    cache = _cache(clock, download_allowed=lambda: allowed[0])
    with pytest.raises(KeysUnavailableError):
        await cache.snapshot_for("a")
    assert net.seen == [] and cache._failures == 0 and not cache.has_succeeded
    allowed[0] = True
    clock.t += 2.1
    assert "a" in (await cache.snapshot_for("a")).keys and cache.has_succeeded


async def test_cold_backoff_cap_is_configurable(monkeypatch, clock):
    net = Net(monkeypatch)
    net.fail = True
    cache = _cache(clock, cold_backoff_cap_s=900.0)
    for _ in range(14):
        clock.t += 1000
        with pytest.raises(KeysUnavailableError):
            await cache.snapshot_for("a")
    assert 800 < cache._next_backoff() <= 900
    assert _cache(clock)._cold_cap == 60.0


async def test_only_the_first_cancellation_restores_the_throttle(monkeypatch, clock):
    net = Net(monkeypatch)
    net.sleep = 5
    cache = _cache(clock)

    async def cancelled_attempt():
        task = asyncio.create_task(cache.snapshot_for("a"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    await cancelled_attempt()
    assert cache._failures == 0 and cache._last_attempt is None  # restored once
    await cancelled_attempt()  # the second one keeps the backoff
    assert cache._failures == 1 and cache._last_attempt is not None
    downloads = len(net.seen)
    with pytest.raises(KeysUnavailableError):  # throttled: no third download
        await cache.snapshot_for("a")
    assert len(net.seen) == downloads


def test_loop_slots_are_released_and_the_loop_can_be_collected(monkeypatch, clock):
    Net(monkeypatch)
    cache = _cache(clock)
    refs = []

    async def contend():
        refs.append(weakref.ref(asyncio.get_running_loop()))
        await asyncio.gather(*(cache.snapshot_for("a") for _ in range(4)))

    asyncio.run(contend())
    gc.collect()
    assert cache._slots == {} and refs[0]() is None
