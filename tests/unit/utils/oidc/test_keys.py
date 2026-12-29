"""Tests for utils.oidc.keys (spec: generic-oidc-login)."""

import asyncio
import logging
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
from joserfc.jwk import RSAKey

from tests.oidc_fake_idp import FakeIdP
from utils.oidc import keys as keys_module
from utils.oidc.errors import ProviderUnavailableError, RejectionReason, TokenRejectedError
from utils.oidc.keys import SigningKeyStore
from utils.oidc.settings import entra_settings, generic_settings

HOUR = 3600
TENANT = "00000000-0000-0000-0000-000000000002"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def idp():
    return FakeIdP()


@pytest.fixture
async def make_store(clock):
    """Build stores and check at the end that none of them leaves a task behind."""
    stores = []

    def make(idp, *, settings=None, transport=None, **kwargs):
        settings = settings or generic_settings({"OIDC_ISSUER": idp.issuer, "OIDC_CLIENT_ID": "mattin-web"})
        store = SigningKeyStore(settings, transport=transport or idp.transport, clock=clock, **kwargs)
        stores.append(store)
        return store

    yield make
    for store in stores:
        await store.aclose()
    assert _other_tasks() == []


@pytest.fixture
def logs(caplog, monkeypatch):
    # The project loggers do not propagate, so caplog would not see them.
    monkeypatch.setattr(keys_module.logger, "propagate", True)
    caplog.set_level(logging.DEBUG)
    return caplog


def _other_tasks():
    return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]


async def _until(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.001)


async def _rejected(store, key_id):
    with pytest.raises(TokenRejectedError) as error:
        await store.get_key(key_id)
    assert error.value.reason is RejectionReason.UNKNOWN_KEY


async def _unavailable(store, key_id="rsa-1"):
    with pytest.raises(ProviderUnavailableError):
        await store.get_key(key_id)


def _serving(body, *, headers=None, status=200):
    return httpx2.MockTransport(lambda request: httpx2.Response(status, content=body, headers=headers))


async def test_discovery_with_other_issuer_is_refused(idp, make_store, logs):
    store = make_store(idp)
    idp.discovery = {"issuer": "https://evil.test/realms/mattin"}

    assert await store.refresh() is False
    await _unavailable(store)

    assert idp.jwks_requests == 0
    errors = [record.getMessage() for record in logs.records if record.levelno == logging.ERROR]
    assert "https://evil.test/realms/mattin" in errors[0]
    assert idp.issuer in errors[0]
    assert "trailing slash" not in errors[0]

    logs.clear()
    idp.discovery = {"issuer": idp.issuer + "/"}
    assert await store.refresh() is False
    assert "trailing slash" in logs.text


async def test_rotated_key_is_accepted_without_restart(idp, make_store):
    store = make_store(idp)
    await store.start()
    assert (await store.get_key("rsa-1")).kid == "rsa-1"
    assert (await store.get_key("ec-1")).kid == "ec-1"
    assert (idp.discovery_requests, idp.jwks_requests) == (1, 1)

    idp.rotate("rsa-2")

    # The load at startup does not use up the allowance of the requests (AD-4).
    assert (await store.get_key("rsa-2")).kid == "rsa-2"
    await _rejected(store, "rsa-1")
    assert idp.jwks_requests == 2


async def test_unknown_key_ids_refresh_once_per_minute(idp, make_store, clock):
    store = make_store(idp)
    await store.refresh()

    for number in range(100):
        await _rejected(store, f"unknown-{number}")
    assert (idp.discovery_requests, idp.jwks_requests) == (2, 2)

    clock.now += 59.9
    await _rejected(store, "unknown")
    assert idp.jwks_requests == 2

    clock.now += 0.1
    for number in range(100):
        await _rejected(store, f"unknown-{number}")
    assert idp.jwks_requests == 3


async def test_concurrent_requests_share_one_refresh(idp, make_store):
    store = make_store(idp)
    idp.gate = asyncio.Event()
    callers = [asyncio.create_task(store.get_key("rsa-1")) for _ in range(100)]
    callers += [asyncio.create_task(store.get_key(f"unknown-{number}")) for number in range(100)]
    await _until(lambda: idp.discovery_requests)

    idp.gate.set()
    results = await asyncio.gather(*callers, return_exceptions=True)

    assert [result.kid for result in results[:100]] == ["rsa-1"] * 100
    assert all(isinstance(result, TokenRejectedError) for result in results[100:])
    assert (idp.discovery_requests, idp.jwks_requests) == (1, 1)


async def test_entra_discovery_must_report_v2_issuer(make_store):
    settings = entra_settings({"ENTRA_TENANT_ID": TENANT, "ENTRA_CLIENT_ID": "client-id"})
    idp = FakeIdP(settings.issuer)
    store = make_store(idp, settings=settings)

    # Accepted in tokens, but not in the discovery document.
    idp.discovery = {"issuer": f"https://sts.windows.net/{TENANT}/"}
    assert await store.refresh() is False
    await _unavailable(store)

    idp.discovery = {}
    assert await store.refresh() is True
    assert (await store.get_key("rsa-1")).kid == "rsa-1"


async def test_token_without_key_id_needs_exactly_one_key(idp, make_store):
    store = make_store(idp)
    await store.refresh()

    await _rejected(store, None)
    assert idp.jwks_requests == 1

    idp.rotate("rsa-2")
    await store.refresh()
    assert (await store.get_key(None)).kid == "rsa-2"


async def test_cancelled_caller_does_not_cancel_the_refresh(idp, make_store):
    store = make_store(idp)
    idp.gate = asyncio.Event()
    first = asyncio.create_task(store.get_key("rsa-1"))
    second = asyncio.create_task(store.get_key("rsa-1"))
    await _until(lambda: idp.discovery_requests)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    idp.gate.set()

    assert (await second).kid == "rsa-1"
    assert idp.jwks_requests == 1


async def test_keys_survive_an_outage_for_24_hours(idp, make_store, clock):
    store = make_store(idp)
    await store.refresh()
    idp.unreachable = True

    clock.now += 23 * HOUR
    assert await store.refresh() is False
    assert (await store.get_key("rsa-1")).kid == "rsa-1"
    # Unknown ID and the IdP cannot be asked: not the token's fault.
    await _unavailable(store, "unknown")

    clock.now += HOUR
    await _unavailable(store)

    idp.unreachable = False
    clock.now += 60
    assert (await store.get_key("rsa-1")).kid == "rsa-1"


async def test_without_keys_and_allowance_answers_without_network(idp, make_store, clock):
    store = make_store(idp)
    idp.unreachable = True

    for _ in range(100):
        await _unavailable(store)
    assert idp.discovery_requests == 1

    idp.unreachable = False
    await _unavailable(store)
    assert idp.discovery_requests == 1

    clock.now += 60
    assert (await store.get_key("rsa-1")).kid == "rsa-1"


async def test_background_task_retries_after_a_failure_and_stops(idp, make_store, monkeypatch):
    monkeypatch.setattr(keys_module, "RETRY_INTERVAL_SECONDS", 0.002)
    store = make_store(idp)
    idp.unreachable = True

    await store.start()  # does not raise
    await store.start()
    await _until(lambda: idp.discovery_requests >= 3)
    assert len(_other_tasks()) <= 2  # one periodic task and at most one refresh

    idp.unreachable = False
    await _until(lambda: idp.jwks_requests)
    assert (await store.get_key("rsa-1")).kid == "rsa-1"

    # After a success the next refresh is one hour away.
    requests = idp.discovery_requests
    await asyncio.sleep(0.02)
    assert idp.discovery_requests == requests

    await store.aclose()
    await store.aclose()
    assert _other_tasks() == []


async def test_background_task_picks_up_new_keys(idp, make_store, monkeypatch):
    monkeypatch.setattr(keys_module, "REFRESH_INTERVAL_SECONDS", 0.002)
    store = make_store(idp)
    await store.start()

    idp.rotate("rsa-2")
    requests = idp.jwks_requests
    await _until(lambda: idp.jwks_requests > requests + 1)

    await _rejected(store, "rsa-1")


@pytest.mark.parametrize("started", [False, True])
async def test_aclose_during_a_refresh_leaves_no_task(idp, make_store, started):
    store = make_store(idp)
    idp.never_answers = True
    caller = asyncio.create_task(store.start() if started else store.get_key("rsa-1"))
    await _until(lambda: idp.discovery_requests)

    await asyncio.wait_for(store.aclose(), 1)

    if started:
        await caller
    else:
        with pytest.raises(ProviderUnavailableError):
            await caller
    assert _other_tasks() == []
    assert await store.refresh() is False
    await store.start()
    await _unavailable(store)
    assert _other_tasks() == []


async def test_cancelling_aclose_propagates(idp, make_store):
    store = make_store(idp)
    idp.never_answers = True
    caller = asyncio.create_task(store.get_key("rsa-1"))
    await _until(lambda: idp.discovery_requests)

    closing = asyncio.create_task(store.aclose())
    await asyncio.sleep(0)
    closing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await closing
    with pytest.raises(ProviderUnavailableError):
        await caller


async def test_unresponsive_idp_is_cut_off_and_does_not_block(idp, make_store):
    store = make_store(idp, http_timeout_seconds=0.05)
    idp.never_answers = True
    caller = asyncio.create_task(store.get_key("rsa-1"))
    await _until(lambda: idp.discovery_requests)

    assert not caller.done()  # this coroutine runs while the other one waits
    async with asyncio.timeout(1):
        with pytest.raises(ProviderUnavailableError):
            await caller


async def test_slow_server_is_cut_off_by_the_total_limit(idp, make_store):
    """A real socket: each byte arrives well within the per-phase timeout of httpx2."""
    sent = []
    writers = []

    async def drip(reader, writer):
        writers.append(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
            while len(sent) < 1000:
                writer.write(b" ")
                await writer.drain()
                sent.append(1)
                await asyncio.sleep(0.02)
        except (ConnectionError, asyncio.CancelledError):
            pass

    server = await asyncio.start_server(drip, "127.0.0.1", 0)
    issuer = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    settings = generic_settings({"OIDC_ISSUER": issuer, "OIDC_CLIENT_ID": "mattin-web"})
    # An explicit transport ignores proxy variables of the developer's machine.
    store = make_store(idp, settings=settings, transport=httpx2.AsyncHTTPTransport(), http_timeout_seconds=0.2)
    try:
        async with asyncio.timeout(2):
            assert await store.refresh() is False
        assert 0 < len(sent) < 1000
    finally:
        for writer in writers:
            writer.close()
        server.close()
        await server.wait_closed()
        await _until(lambda: not _other_tasks())


async def test_bad_keys_do_not_discard_the_others(idp, make_store):
    encryption = {**idp.keys["rsa-1"].as_dict(private=False), "kid": "enc-1", "use": "enc"}
    idp.extra_jwks = [
        {"kty": "RSA", "kid": "broken", "n": "!!", "e": "AQAB"},
        {"kty": "EC", "kid": "no-coordinates", "crv": "P-256"},
        {"kty": "oct", "kid": "secret", "k": "c2VjcmV0LXNlY3JldC1zZWNyZXQ"},
        {"kty": ["RSA"], "kid": "wrong-type"},
        "not an object",
        encryption,
    ]
    store = make_store(idp)

    assert await store.refresh() is True
    assert (await store.get_key("rsa-1")).kid == "rsa-1"
    assert (await store.get_key("ec-1")).kid == "ec-1"
    for key_id in ("broken", "no-coordinates", "secret", "wrong-type", "enc-1"):
        await _rejected(store, key_id)


@pytest.mark.parametrize(
    ("discovery", "reason"),
    [
        ({"jwks_uri": None}, "it has no jwks_uri"),
        ({"jwks_uri": "https://[broken"}, "jwks_uri must be an absolute https URL"),
        ({"jwks_uri": "https://idp.test/missing"}, "HTTP status 404"),
    ],
)
async def test_failed_load_keeps_the_previous_keys(idp, make_store, logs, discovery, reason):
    store = make_store(idp)
    await store.refresh()
    idp.rotate("rsa-2")
    idp.discovery = discovery

    assert await store.refresh() is False
    assert reason in logs.text
    assert (await store.get_key("rsa-1")).kid == "rsa-1"


async def test_keys_over_plain_http_need_the_setting(idp, make_store, logs):
    idp.jwks_uri = "http://idp.test/keys"  # the fake serves the keys there
    store = make_store(idp)

    assert await store.refresh() is False
    assert idp.jwks_requests == 0
    assert "jwks_uri must be an absolute https URL" in logs.text

    env = {"OIDC_ISSUER": idp.issuer, "OIDC_CLIENT_ID": "mattin-web", "OIDC_ALLOW_INSECURE_HTTP": "true"}
    assert await make_store(idp, settings=generic_settings(env)).refresh() is True


async def test_key_document_without_usable_keys_keeps_the_previous_keys(idp, make_store):
    store = make_store(idp)
    await store.refresh()
    idp.keys.clear()

    assert await store.refresh() is False
    assert (await store.get_key("rsa-1")).kid == "rsa-1"


@pytest.mark.parametrize(
    ("body", "headers", "status", "reason"),
    [
        (b" " * (1024 * 1024 + 1), None, 200, "larger than"),
        (b"{}", {"content-encoding": "br"}, 200, "compressed"),
        (b"", {"location": "https://other.test/"}, 302, "HTTP status 302"),
        (b"[]", None, 200, "not a JSON object"),
        (b"<html>", None, 200, "JSONDecodeError"),
        (b"[" * 100_000, None, 200, "RecursionError"),
    ],
)
async def test_unacceptable_responses_are_refused(idp, make_store, logs, body, headers, status, reason):
    store = make_store(idp, transport=_serving(body, headers=headers, status=status))

    assert await store.refresh() is False
    assert reason in logs.text


async def test_oversized_document_is_not_read_to_the_end(idp, make_store):
    chunks = []

    async def endless():
        while True:
            chunks.append(1)
            yield b" " * 65536

    store = make_store(idp, transport=httpx2.MockTransport(lambda request: httpx2.Response(200, content=endless())))

    assert await store.refresh() is False
    assert len(chunks) == 17


async def test_credentials_in_urls_are_sent_but_not_logged(idp, make_store, logs):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx2.Response(500)

    settings = generic_settings({
        "OIDC_ISSUER": idp.issuer,
        "OIDC_CLIENT_ID": "mattin-web",
        "OIDC_DISCOVERY_URL": "https://user:s3cret@idp.test/discovery?token=s3cret",
    })
    store = make_store(idp, settings=settings, transport=httpx2.MockTransport(handle))

    assert await store.refresh() is False
    assert requests[0].headers["authorization"].startswith("Basic ")
    assert "https://idp.test/discovery" in logs.text
    assert "user:" not in logs.text
    assert any(record.name == "httpx2" for record in logs.records)  # its request log is on, and redacted
    assert "s3cret" not in logs.text


async def test_key_ids_are_never_logged(idp, make_store, logs):
    store = make_store(idp)
    await _rejected(store, "marker-key-id")
    idp.unreachable = True
    await store.refresh()
    await _unavailable(store, "marker-key-id")

    assert "marker-key-id" not in logs.text


async def test_stores_share_nothing(idp, make_store):
    other_idp = FakeIdP("https://other.test")
    other_idp.rotate("other-1")
    store, other = make_store(idp), make_store(other_idp)

    await _rejected(store, "other-1")
    # The limit of the first store does not count for the second one.
    assert (await other.get_key("other-1")).kid == "other-1"
    await _rejected(other, "rsa-1")


def test_limits_have_the_agreed_values():
    assert keys_module.HTTP_TIMEOUT_SECONDS == 5
    assert keys_module.MIN_REFRESH_INTERVAL_SECONDS == 60
    assert keys_module.REFRESH_INTERVAL_SECONDS == HOUR
    assert keys_module.RETRY_INTERVAL_SECONDS == 30
    assert keys_module.MAX_KEY_AGE_SECONDS == 24 * HOUR


async def test_start_does_not_wait_for_the_idp(idp, make_store):
    store = make_store(idp)
    idp.gate = asyncio.Event()

    await asyncio.wait_for(store.start(), 0.5)
    early = asyncio.create_task(store.get_key("rsa-1"))
    await _until(lambda: idp.discovery_requests)
    idp.gate.set()

    assert (await early).kid == "rsa-1"
    assert idp.discovery_requests == 1


async def test_new_token_with_unknown_key_is_told_to_retry_while_no_refresh_is_allowed(idp, make_store, clock):
    """Somebody else used up the refresh of this minute, and then the IdP rotated its key."""
    store = make_store(idp)
    await store.refresh()
    await _rejected(store, "junk")
    idp.rotate("rsa-2")
    clock.now += 30

    # 30 s of the injected clock ago is 30 s before now: issued after the last load.
    with pytest.raises(ProviderUnavailableError):
        await store.get_key("rsa-2", time.time())
    # Issued long before the keys were loaded: its key was withdrawn, and a retry would not help.
    with pytest.raises(TokenRejectedError):
        await store.get_key("rsa-0", time.time() - HOUR)

    clock.now += 30
    assert (await store.get_key("rsa-2", time.time())).kid == "rsa-2"
    clock.now += 60
    # After its own refresh the answer is final, however new the token is.
    with pytest.raises(TokenRejectedError):
        await store.get_key("junk", time.time())


async def test_replacement_shares_the_refresh_limit(idp, make_store, clock):
    store = make_store(idp)
    await store.refresh()
    old = await store.get_key("rsa-1")

    assert await store.get_replacement("rsa-1", old) is None  # refreshed, and it is the same key
    idp.keys["rsa-1"] = RSAKey.generate_key(2048, {"kid": "rsa-1", "use": "sig"})
    old = await store.get_key("rsa-1")
    assert await store.get_replacement("rsa-1", old) is None
    assert idp.jwks_requests == 2

    clock.now += 60
    new = await store.get_replacement("rsa-1", old)
    assert new is not None and new.thumbprint() == idp.keys["rsa-1"].thumbprint()


async def test_failure_of_a_request_refresh_wakes_the_background_task(idp, make_store, monkeypatch):
    monkeypatch.setattr(keys_module, "RETRY_INTERVAL_SECONDS", 0.002)
    store = make_store(idp)
    await store.start()
    await store.get_key("rsa-1")

    idp.rotate("rsa-2")
    idp.unreachable = True
    await _unavailable(store, "rsa-2")
    idp.unreachable = False

    # Within the same minute, so only the background task can load it.
    await _until(lambda: idp.jwks_requests == 2)
    assert (await store.get_key("rsa-2")).kid == "rsa-2"


async def test_busy_thread_pool_does_not_stop_a_refresh(idp, make_store):
    release = threading.Event()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    busy = loop.run_in_executor(None, release.wait)
    try:
        assert await asyncio.wait_for(make_store(idp).refresh(), 1) is True
    finally:
        release.set()
        await busy


async def test_too_many_keys_are_refused(idp, make_store, logs):
    idp.extra_jwks = [{}] * 98
    assert await make_store(idp).refresh() is True

    idp.extra_jwks.append({})
    assert await make_store(idp).refresh() is False
    assert "more than 100 keys" in logs.text


async def test_short_rsa_keys_are_ignored(idp, make_store, logs):
    idp.extra_jwks = [RSAKey.generate_key(1024, {"kid": "short"}).as_dict(private=False)]
    store = make_store(idp)

    await _rejected(store, "short")
    assert "RSA with fewer than 2048 bits" in logs.text
    assert (await store.get_key("rsa-1")).kid == "rsa-1"


async def test_first_load_and_recovery_are_logged(idp, make_store, logs):
    store = make_store(idp)
    await store.refresh()
    await store.refresh()
    assert logs.text.count("Loaded 2 OIDC signing keys") == 1

    idp.unreachable = True
    await store.refresh()
    idp.unreachable = False
    await store.refresh()
    assert logs.text.count("Loaded 2 OIDC signing keys") == 2


async def test_joined_refresh_does_not_prove_that_a_new_key_is_unknown(idp, make_store):
    store = make_store(idp)
    await store.refresh()
    idp.gate = asyncio.Event()
    background = asyncio.create_task(store.refresh())
    await _until(lambda: idp.discovery_requests == 2)

    # The refresh may have read the keys before the IdP published this one.
    joined = asyncio.create_task(store.get_key("rsa-2", time.time()))
    await asyncio.sleep(0)
    idp.gate.set()

    with pytest.raises(ProviderUnavailableError):
        await joined
    await background


async def test_closing_does_not_blame_the_token(idp, make_store):
    store = make_store(idp)
    await store.refresh()
    idp.never_answers = True
    waiting = asyncio.create_task(store.get_key("rsa-2"))
    await _until(lambda: idp.discovery_requests == 2)

    await store.aclose()

    with pytest.raises(ProviderUnavailableError):
        await waiting


async def test_untrusted_certificate_is_told_apart_from_a_network_failure(idp, make_store, logs):
    def handle(request):
        raise httpx2.ConnectError("marker-text", request=request) from ssl.SSLCertVerificationError("marker-text")

    assert await make_store(idp, transport=httpx2.MockTransport(handle)).refresh() is False
    assert "certificate is not trusted" in logs.text

    logs.clear()
    idp.unreachable = True
    assert await make_store(idp).refresh() is False
    assert "ConnectError" in logs.text
    assert "certificate" not in logs.text and "marker-text" not in logs.text
