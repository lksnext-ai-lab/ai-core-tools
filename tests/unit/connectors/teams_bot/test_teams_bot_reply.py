"""Teams bot outbound flow: serviceUrl guard, token cache, reply/typing, classification (AC-24, AC-25, AC-26)."""

import asyncio
import json
import logging

import httpx
import pytest
from connectors.core.inbound_types import InboundErrorCode as Code
from connectors.core.inbound_types import ReplyStatus as Status
from connectors.providers.teams_bot.config import parse_teams_bot_settings
from connectors.providers.teams_bot.reply import send_teams_reply, send_teams_typing
from connectors.providers.teams_bot.token_client import TokenClient
from utils import ssrf_guard

APP = "11111111-2222-3333-4444-555555555555"
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SECRET = "s3cr3t-value-XYZ"
SVC = "https://smba.trafficmanager.net/emea/"
_REAL = httpx.AsyncClient


def make_settings(app_type="single_tenant", secret=SECRET):
    cfg = {"app_type": app_type, "bot_app_id": APP}
    if app_type == "single_tenant":
        cfg["bot_tenant_id"] = TENANT
    else:
        cfg["allowed_tenant_ids"] = [TENANT]
    return parse_teams_bot_settings(cfg, {"client_secret": secret})


def data(**over):
    base = {
        "service_url": SVC,
        "conversation_id": "19:abc@thread.v2;messageid=1",
        "activity_id": "1:a/b",
    }
    return {**base, **over}


class Net:
    """Records every request; entra/connector handlers are replaceable per test."""

    def __init__(self, monkeypatch):
        self.seen: list[httpx.Request] = []
        self.entra = lambda req: httpx.Response(
            200, json={"access_token": f"tok-{self.counter}", "expires_in": 3600}
        )
        self.connector = lambda req: httpx.Response(200, json={"id": "x"})
        self.counter = 0
        self.trace_on = (
            True  # simulate httpcore announcing that the request started going out
        )

        async def respond(request):
            self.seen.append(request)
            if request.url.host == "login.microsoftonline.com":
                self.counter += 1
                await asyncio.sleep(0.01)
                return self.entra(request)
            if self.trace_on:
                await request.extensions["trace"](
                    "http11.send_request_headers.started", {}
                )
            return self.connector(request)

        def factory(*args, **kwargs):
            options = {k: v for k, v in kwargs.items() if k != "transport"}
            return _REAL(*args, transport=httpx.MockTransport(respond), **options)

        monkeypatch.setattr(httpx, "AsyncClient", factory)

        async def public(host):
            return ["52.1.2.3"]

        # service_url imported the name directly
        import connectors.providers.teams_bot.service_url as su

        monkeypatch.setattr(su, "resolve_host_async", public)

    def entra_requests(self):
        return [r for r in self.seen if r.url.host == "login.microsoftonline.com"]

    def connector_requests(self):
        return [r for r in self.seen if r.url.host != "login.microsoftonline.com"]


@pytest.fixture
def net(monkeypatch):
    return Net(monkeypatch)


async def reply(net, tc=None, settings=None, d=None, text="hola"):
    return await send_teams_reply(
        tc or TokenClient(), settings or make_settings(), 1, d or data(), text
    )


# --- AC-24 -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/emea/",
        "http://smba.trafficmanager.net/emea/",
        "https://smba.trafficmanager.net:8443/emea/",
        "https://user:pw@smba.trafficmanager.net/emea/",
        "https://smba.trafficmanager.net/emea/?x=1",
        "https://smba.trafficmanager.net/emea/#frag",
        "https://smba.trafficmanager.net/emea/%2e%2e/",
        "https://smba.trafficmanager.net/../x/",
        "https://smba.trafficmanager.net.evil.com/emea/",
        "https://smba.trafficmanager.net\\@evil.com/",
        "https://smba.trafficmanager.net/emea/ ",
    ],
)
async def test_rejected_service_urls_make_no_request(net, url):
    result = await reply(net, d=data(service_url=url))
    assert (result.status, result.error_code) == (
        Status.FAILED,
        Code.REPLY_ENDPOINT_REJECTED,
    )
    assert net.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["10.0.0.1", "127.0.0.1", "169.254.169.254"])
async def test_host_resolving_to_private_address_is_rejected(net, monkeypatch, ip):
    import connectors.providers.teams_bot.service_url as su

    async def private(host):
        return ["52.1.2.3", ip]

    monkeypatch.setattr(su, "resolve_host_async", private)
    result = await reply(net)
    assert result.error_code is Code.REPLY_ENDPOINT_REJECTED
    assert net.seen == []


@pytest.mark.asyncio
async def test_dns_error_is_retryable_without_requests(net, monkeypatch):
    import socket

    import connectors.providers.teams_bot.service_url as su

    async def boom(host):
        raise socket.gaierror

    monkeypatch.setattr(su, "resolve_host_async", boom)
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.RETRYABLE, Code.NETWORK_ERROR)
    assert net.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["empty", "timeout"])
async def test_dns_empty_or_slow_is_retryable_without_requests(
    net, monkeypatch, answer
):
    import connectors.providers.teams_bot.service_url as su

    async def resolver(host):
        if answer == "timeout":
            await asyncio.sleep(10)
        return []

    monkeypatch.setattr(su, "resolve_host_async", resolver)
    monkeypatch.setattr(su, "SERVICE_URL_DNS_TIMEOUT_S", 0.05)
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.RETRYABLE, Code.NETWORK_ERROR)
    assert net.seen == []


@pytest.mark.asyncio
async def test_port_443_is_accepted_and_normalized(net):
    result = await reply(
        net, d=data(service_url="https://smba.trafficmanager.net:443/emea")
    )
    assert result.status is Status.ACCEPTED
    assert str(net.connector_requests()[0].url).startswith(
        "https://smba.trafficmanager.net/emea/v3/"
    )


# --- AC-25 -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_reply_request_shape(net):
    result = await reply(net, text="**hi**")
    assert (result.status, result.http_status) == (Status.ACCEPTED, 200)
    req = net.connector_requests()[0]
    assert req.method == "POST"
    assert str(req.url) == (
        "https://smba.trafficmanager.net/emea/v3/conversations/19%3Aabc%40thread.v2%3Bmessageid%3D1/activities/1%3Aa%2Fb"
    )
    assert req.headers["authorization"] == "Bearer tok-1"
    assert json.loads(req.content) == {
        "type": "message",
        "text": "**hi**",
        "textFormat": "markdown",
        "replyToId": "1:a/b",
    }


@pytest.mark.asyncio
async def test_typing_request_shape(net):
    result = await send_teams_typing(TokenClient(), make_settings(), 1, data())
    assert result.status is Status.ACCEPTED
    req = net.connector_requests()[0]
    assert (
        str(req.url)
        == "https://smba.trafficmanager.net/emea/v3/conversations/19%3Aabc%40thread.v2%3Bmessageid%3D1/activities"
    )
    assert json.loads(req.content) == {"type": "typing"}
    assert req.headers["authorization"] == "Bearer tok-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("app_type", "authority"),
    [("single_tenant", TENANT), ("multi_tenant", "botframework.com")],
)
async def test_token_authority(net, app_type, authority):
    await reply(net, settings=make_settings(app_type))
    req = net.entra_requests()[0]
    assert req.url.path == f"/{authority}/oauth2/v2.0/token"
    form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] == "https%3A%2F%2Fapi.botframework.com%2F.default"
    assert form["client_id"] == APP


@pytest.mark.asyncio
async def test_two_replies_share_one_token(net):
    tc = TokenClient()
    await reply(net, tc)
    await reply(net, tc)
    assert len(net.entra_requests()) == 1
    assert len(net.connector_requests()) == 2


@pytest.mark.asyncio
async def test_secret_change_fetches_new_token(net):
    tc = TokenClient()
    await reply(net, tc)
    await reply(net, tc, settings=make_settings(secret="another-secret"))
    assert len(net.entra_requests()) == 2


@pytest.mark.asyncio
async def test_token_expiry_refreshes(net):
    now = [0.0]
    tc = TokenClient(clock=lambda: now[0])
    await reply(net, tc)
    now[0] = 3400.0  # past lifetime minus the 300 s margin
    await reply(net, tc)
    assert len(net.entra_requests()) == 2


@pytest.mark.asyncio
async def test_concurrent_get_token_single_flight(net):
    tc = TokenClient()
    settings = make_settings()
    tokens = await asyncio.gather(*(tc.get_token(settings, 1) for _ in range(20)))
    assert set(tokens) == {"tok-1"}
    assert len(net.entra_requests()) == 1


@pytest.mark.asyncio
async def test_cache_is_bounded(net, monkeypatch):
    import connectors.providers.teams_bot.token_client as tcm

    monkeypatch.setattr(tcm, "TOKEN_CACHE_MAX_ENTRIES", 3)
    tc = TokenClient()
    settings = make_settings()
    for channel in range(6):
        await tc.get_token(settings, channel)
    assert len(tc._tokens) == 3
    assert all(len(slots) <= 3 for slots in tc._slots.values())


# --- AC-26: classification ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "outcome", "code"),
    [
        (200, Status.ACCEPTED, None),
        (201, Status.ACCEPTED, None),
        (429, Status.RETRYABLE, Code.PROVIDER_THROTTLED),
        (500, Status.RETRYABLE, Code.PROVIDER_UNAVAILABLE),
        (503, Status.RETRYABLE, Code.PROVIDER_UNAVAILABLE),
        (401, Status.FAILED, Code.CREDENTIALS_REJECTED),
        (403, Status.FAILED, Code.CREDENTIALS_REJECTED),
        (404, Status.FAILED, Code.CONVERSATION_NOT_FOUND),
        (400, Status.FAILED, Code.PROVIDER_REJECTED),
        (413, Status.FAILED, Code.PROVIDER_REJECTED),
        (302, Status.FAILED, Code.PROVIDER_REJECTED),
    ],
)
async def test_status_classification(net, status, outcome, code):
    net.connector = lambda req: httpx.Response(
        status, headers={"location": "https://evil.example/x"}
    )
    result = await reply(net)
    assert (result.status, result.error_code, result.http_status) == (
        outcome,
        code,
        status,
    )
    # redirects are not followed; a 401 is retried once with a fresh token
    assert len(net.connector_requests()) == (2 if status == 401 else 1)


@pytest.mark.asyncio
async def test_retry_after_honoured(net):
    net.connector = lambda req: httpx.Response(429, headers={"Retry-After": "7"})
    assert (await reply(net)).retry_after == 7.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "outcome", "code"),
    [
        (httpx.ConnectError("x"), Status.RETRYABLE, Code.NETWORK_ERROR),
        (httpx.ConnectTimeout("x"), Status.RETRYABLE, Code.NETWORK_ERROR),
        (httpx.ReadTimeout("x"), Status.UNKNOWN, Code.TIMEOUT_AFTER_SEND),
        (httpx.RemoteProtocolError("x"), Status.UNKNOWN, Code.TIMEOUT_AFTER_SEND),
        (ssrf_guard.SsrfBlockedError("x"), Status.FAILED, Code.REPLY_ENDPOINT_REJECTED),
        (ssrf_guard.FetchUnresolvableError("x"), Status.RETRYABLE, Code.NETWORK_ERROR),
    ],
)
async def test_transport_errors(net, exc, outcome, code):
    def boom(req):
        raise exc

    net.connector = boom
    result = await reply(net)
    assert (result.status, result.error_code) == (outcome, code)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (
            400,
            {"error": "invalid_client", "error_codes": [7000215]},
            Code.CREDENTIALS_REJECTED,
        ),
        (400, {"error": "unauthorized_client"}, Code.CREDENTIALS_REJECTED),
        (
            400,
            {"error": "invalid_request", "error_codes": [90002]},
            Code.TOKEN_UNAVAILABLE,
        ),
        (200, {"access_token": 5, "expires_in": 3600}, Code.TOKEN_UNAVAILABLE),
        (200, {"access_token": "t", "expires_in": "3600"}, Code.TOKEN_UNAVAILABLE),
        (200, {"expires_in": 3600}, Code.TOKEN_UNAVAILABLE),
    ],
)
async def test_token_failures_make_no_connector_request(net, status, body, code):
    net.entra = lambda req: httpx.Response(status, json=body)
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.FAILED, code)
    assert net.connector_requests() == []


@pytest.mark.asyncio
async def test_token_network_failure(net):
    def boom(req):
        raise httpx.ConnectError("x")

    net.entra = boom
    result = await reply(net)
    assert (result.status, result.error_code) == (Status.RETRYABLE, Code.NETWORK_ERROR)
    assert net.connector_requests() == []


@pytest.mark.asyncio
async def test_oversized_token_response_rejected(net):
    net.entra = lambda req: httpx.Response(200, content=b"x" * 70_000)
    assert (await reply(net)).error_code is Code.TOKEN_UNAVAILABLE


@pytest.mark.asyncio
async def test_bearer_never_in_logs_or_result(net, caplog):
    caplog.set_level(logging.DEBUG)
    net.connector = lambda req: httpx.Response(500)
    result = await reply(net)
    assert "tok-1" not in repr(result)
    assert "tok-1" not in caplog.text
    assert SECRET not in caplog.text
