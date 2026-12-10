"""Teams bot outbound: transient token failures, cross-loop cache, 401 retry, cooldown, hygiene."""

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from connectors.core.inbound_types import InboundErrorCode as Code
from connectors.core.inbound_types import ReplyStatus as Status
from connectors.providers.teams_bot import token_client as tcm
from connectors.providers.teams_bot.activity import validate_reply_data
from connectors.providers.teams_bot.connector_client import classify_status
from connectors.providers.teams_bot.reply import send_teams_reply, send_teams_typing
from connectors.providers.teams_bot.token_client import TokenClient, TokenError

from .test_teams_bot_reply import SECRET, Net, data, make_settings, reply


@pytest.fixture
def net(monkeypatch):
    return Net(monkeypatch)


# --- HIGH-1: transient token failures are retryable -------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "code", "retry_after"),
    [
        (httpx.Response(503), Code.PROVIDER_UNAVAILABLE, None),
        (
            httpx.Response(503, headers={"Retry-After": "9"}),
            Code.PROVIDER_UNAVAILABLE,
            9.0,
        ),
        (
            httpx.Response(429, headers={"Retry-After": "4"}),
            Code.PROVIDER_THROTTLED,
            4.0,
        ),
        (httpx.Response(408), Code.PROVIDER_THROTTLED, None),
        (
            httpx.Response(400, json={"error": "temporarily_unavailable"}),
            Code.PROVIDER_UNAVAILABLE,
            None,
        ),
    ],
)
async def test_transient_entra_failures_are_retryable(net, response, code, retry_after):
    net.entra = lambda req: response
    result = await reply(net)
    assert (result.status, result.error_code, result.retry_after) == (
        Status.RETRYABLE,
        code,
        retry_after,
    )
    assert net.connector_requests() == []


@pytest.mark.asyncio
async def test_entra_connect_error_retryable_and_invalid_client_failed(net):
    def boom(req):
        raise httpx.ConnectError("x")

    net.entra = boom
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.RETRYABLE, Code.NETWORK_ERROR)
    net.entra = lambda req: httpx.Response(401, json={"error": "invalid_client"})
    result = await reply(net, settings=make_settings(secret="other"))
    assert (result.status, result.error_code) == (
        Status.FAILED,
        Code.CREDENTIALS_REJECTED,
    )
    assert net.connector_requests() == []


@pytest.mark.asyncio
async def test_entra_overall_deadline_is_retryable(net, monkeypatch):
    monkeypatch.setattr(tcm, "TOKEN_REQUEST_TIMEOUT_S", 0.02)

    async def hang(url, form):
        await asyncio.sleep(1)

    monkeypatch.setattr(tcm, "_fetch", hang)
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.RETRYABLE, Code.NETWORK_ERROR)


@pytest.mark.asyncio
async def test_single_tenant_without_tenant_fails(net):
    settings = make_settings()
    object.__setattr__(settings.public_config, "bot_tenant_id", None)
    with pytest.raises(TokenError) as info:
        tcm.token_url(settings)
    assert not info.value.retryable


# --- HIGH-2: several event loops ---------------------------------------------------


def test_token_cache_shared_by_two_loops_in_threads(net):
    tc = TokenClient()
    settings = make_settings()
    errors: list[BaseException] = []
    tokens: list[str] = []

    async def worker():
        return await asyncio.gather(*(tc.get_token(settings, 1) for _ in range(10)))

    def run():
        try:
            tokens.extend(asyncio.run(worker()))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(tokens) == 20
    # Cold key: at most one fetch per loop (usually one in total, the other loop reads the cache).
    assert 1 <= len(net.entra_requests()) <= 2


# --- M-401 -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_401_then_200_retries_once_with_new_token(net):
    answers = iter([401, 200])
    net.connector = lambda req: httpx.Response(next(answers))
    result = await reply(net)
    assert result.status is Status.ACCEPTED
    assert len(net.entra_requests()) == 2
    sent = [r.headers["authorization"] for r in net.connector_requests()]
    assert sent == ["Bearer tok-1", "Bearer tok-2"]


@pytest.mark.asyncio
async def test_401_then_401_fails_and_next_send_gets_new_token(net):
    tc = TokenClient()
    net.connector = lambda req: httpx.Response(401)
    result = await reply(net, tc)
    assert (result.status, result.error_code) == (
        Status.FAILED,
        Code.CREDENTIALS_REJECTED,
    )
    assert len(net.connector_requests()) == 2
    net.connector = lambda req: httpx.Response(200)
    assert (await reply(net, tc)).status is Status.ACCEPTED
    assert len(net.entra_requests()) == 3


@pytest.mark.asyncio
async def test_403_is_not_retried(net):
    tc = TokenClient()
    net.connector = lambda req: httpx.Response(403)
    result = await reply(net, tc)
    assert (result.status, result.error_code) == (
        Status.FAILED,
        Code.CREDENTIALS_REJECTED,
    )
    assert len(net.connector_requests()) == 1
    assert len(net.entra_requests()) == 1
    assert len(tc._tokens) == 1  # not invalidated
    net.connector = lambda req: httpx.Response(200)
    await reply(net, tc)
    assert len(net.entra_requests()) == 1


@pytest.mark.asyncio
async def test_typing_401_invalidates_and_retries(net):
    answers = iter([401, 200])
    net.connector = lambda req: httpx.Response(next(answers))
    result = await send_teams_typing(TokenClient(), make_settings(), 1, data())
    assert result.status is Status.ACCEPTED
    assert len(net.entra_requests()) == 2


@pytest.mark.asyncio
async def test_invalidate_with_old_token_keeps_newer(net):
    tc = TokenClient()
    settings = make_settings()
    old = await tc.get_token(settings, 1)
    tc.invalidate(settings, 1, old)
    new = await tc.get_token(settings, 1)
    tc.invalidate(settings, 1, old)  # stale invalidation
    assert await tc.get_token(settings, 1) == new
    assert len(net.entra_requests()) == 2


# --- M-storm -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failure_cooldown_single_request_then_expires(net):
    now = [100.0]
    tc = TokenClient(clock=lambda: now[0])
    settings = make_settings()
    net.entra = lambda req: httpx.Response(503)
    results = await asyncio.gather(
        *(tc.get_token(settings, 1) for _ in range(5)), return_exceptions=True
    )
    assert all(isinstance(r, TokenError) and r.retryable for r in results)
    assert len(net.entra_requests()) == 1
    now[0] += 6.0
    with pytest.raises(TokenError):
        await tc.get_token(settings, 1)
    assert len(net.entra_requests()) == 2


# --- token validation --------------------------------------------------------------


@pytest.mark.asyncio
async def test_expires_in_is_clamped(net):
    now = [0.0]
    tc = TokenClient(clock=lambda: now[0])
    net.entra = lambda req: httpx.Response(
        200, json={"access_token": "t", "expires_in": 10**9}
    )
    settings = make_settings()
    await tc.get_token(settings, 1)
    assert tc._tokens[(1, settings.fingerprint())][1] <= tcm.TOKEN_MAX_LIFETIME_S


@pytest.mark.asyncio
async def test_token_length_enforced(net):
    net.entra = lambda req: httpx.Response(
        200, json={"access_token": "a" * (tcm.TOKEN_MAX_LENGTH + 1), "expires_in": 3600}
    )
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.FAILED, Code.TOKEN_UNAVAILABLE)
    net.entra = lambda req: httpx.Response(
        200, json={"access_token": "a" * tcm.TOKEN_MAX_LENGTH, "expires_in": 3600}
    )
    assert (
        await reply(net, settings=make_settings(secret="other"))
    ).status is Status.ACCEPTED


# --- connector client --------------------------------------------------------------


def test_retry_after_http_date_and_missing_header():
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
    assert 0 < classify_status(429, when).retry_after <= 60
    assert classify_status(503, when).retry_after > 0
    assert classify_status(429, None).retry_after is None
    assert classify_status(503, None).retry_after is None


@pytest.mark.asyncio
async def test_connector_body_is_never_read(net):
    class Boom(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("response body was read")
            yield b""

    net.connector = lambda req: httpx.Response(200, stream=Boom())
    assert (await reply(net)).status is Status.ACCEPTED


@pytest.mark.asyncio
async def test_lone_surrogate_is_sent_as_replacement_char(net, caplog):
    caplog.set_level(logging.DEBUG)
    result = await reply(net, text="a\ud800b SECRET-TEXT")
    assert result.status is Status.ACCEPTED
    assert "a�b SECRET-TEXT" in net.connector_requests()[0].content.decode()
    assert "SECRET-TEXT" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "outcome", "code"),
    [
        (httpx.PoolTimeout("x"), Status.RETRYABLE, Code.NETWORK_ERROR),
        (httpx.UnsupportedProtocol("x"), Status.FAILED, Code.PROVIDER_REJECTED),
        (httpx.LocalProtocolError("x"), Status.FAILED, Code.PROVIDER_REJECTED),
        (httpx.WriteError("x"), Status.UNKNOWN, Code.TIMEOUT_AFTER_SEND),
        (RuntimeError("leak SECRET-TEXT"), Status.UNKNOWN, Code.TIMEOUT_AFTER_SEND),
    ],
)
async def test_other_transport_errors(net, caplog, exc, outcome, code):
    def boom(req):
        raise exc

    net.connector = boom
    caplog.set_level(logging.DEBUG)
    result = await reply(net, text="SECRET-TEXT")
    assert (result.status, result.error_code) == (outcome, code)
    assert "SECRET-TEXT" not in caplog.text


@pytest.mark.asyncio
async def test_connector_overall_deadline_is_unknown(net, monkeypatch):
    import connectors.providers.teams_bot.connector_client as cc

    monkeypatch.setattr(cc, "CONNECTOR_TIMEOUT_S", -4.95)  # overall deadline = 0.05 s

    async def slow(client, request):
        await request.extensions["trace"]("http11.send_request_headers.started", {})
        await asyncio.sleep(1)

    monkeypatch.setattr(cc, "_send", slow)
    result = await reply(net)
    assert (result.status, result.error_code) == (
        Status.UNKNOWN,
        Code.TIMEOUT_AFTER_SEND,
    )


# --- reply data --------------------------------------------------------------------


@pytest.mark.parametrize("field", ["conversation_id", "activity_id"])
@pytest.mark.parametrize("value", [".", "..", "..."])
def test_dot_only_ids_are_invalid(field, value):
    with pytest.raises(ValueError, match="Invalid reply data value"):
        validate_reply_data(data(**{field: value}))


@pytest.mark.asyncio
async def test_dot_only_id_makes_no_request(net):
    result = await send_teams_reply(
        TokenClient(), make_settings(), 1, data(activity_id=".."), "x"
    )
    assert result.error_code is Code.REPLY_ENDPOINT_REJECTED
    assert net.seen == []


# --- hygiene -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_entra_error_body_never_leaks(net, caplog):
    caplog.set_level(logging.DEBUG)
    body = {
        "error": "invalid_request",
        "error_description": f"AADSTS900 LEAK-MARKER {SECRET}",
        "error_codes": [900],
    }
    net.entra = lambda req: httpx.Response(400, json=body)
    result = await reply(net)
    text = repr(result) + caplog.text
    assert "LEAK-MARKER" not in text
    assert SECRET not in text
    assert result.status is Status.FAILED


# --- round 2 -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hang_before_sending_is_retryable(net):
    net.trace_on = False  # the trace never announces a send
    net.connector = lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("x"))
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.RETRYABLE, Code.NETWORK_ERROR)


@pytest.mark.asyncio
async def test_timeout_after_trace_is_unknown(net):
    def boom(req):
        raise httpx.ReadTimeout("x")

    net.connector = boom  # the trace fired first
    result = await reply(net)
    assert (result.status, result.error_code) == (
        Status.UNKNOWN,
        Code.TIMEOUT_AFTER_SEND,
    )


@pytest.mark.asyncio
async def test_failure_cooldown_honours_retry_after(net):
    now = [0.0]
    tc = TokenClient(clock=lambda: now[0])
    settings = make_settings()
    net.entra = lambda req: httpx.Response(429, headers={"Retry-After": "60"})
    with pytest.raises(TokenError) as first:
        await tc.get_token(settings, 1)
    assert first.value.retry_after == 60.0
    now[0] = 20.0
    with pytest.raises(TokenError) as cached:
        await tc.get_token(settings, 1)
    assert cached.value.retry_after == pytest.approx(40.0)
    assert len(net.entra_requests()) == 1
    now[0] = 61.0
    with pytest.raises(TokenError):
        await tc.get_token(settings, 1)
    assert len(net.entra_requests()) == 2


@pytest.mark.asyncio
async def test_unexpected_exception_in_token_request_leaks_nothing(
    net, monkeypatch, caplog
):
    async def crash(url, form):
        raise RuntimeError(f"LEAK-MARKER {SECRET}")

    monkeypatch.setattr(tcm, "_fetch", crash)
    caplog.set_level(logging.DEBUG)
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.FAILED, Code.TOKEN_UNAVAILABLE)
    probe = await TokenClient().probe(make_settings())
    text = repr(result) + repr(probe) + caplog.text
    assert "LEAK-MARKER" not in text
    assert SECRET not in text


def test_secret_must_be_printable_ascii():
    from connectors.providers.teams_bot.config import parse_teams_bot_settings

    cfg = {
        "app_type": "multi_tenant",
        "bot_app_id": "11111111-2222-3333-4444-555555555555",
        "allowed_tenant_ids": ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"],
    }
    for bad in ("ab\ud800cd", "caf\u00e9", "tab\there", "nl\n"):
        with pytest.raises(ValueError, match="Invalid Teams bot credentials") as info:
            parse_teams_bot_settings(cfg, {"client_secret": bad})
        assert "ud800" not in str(info.value)
    assert parse_teams_bot_settings(cfg, {"client_secret": "ok secret~!"})
