"""Teams bot connection test (token probe): outcomes and no echo of secrets."""

import logging

import httpx
import pytest
from connectors.core.inbound_types import ConnectionTestStatus as S
from connectors.providers.teams_bot.token_client import TokenClient

from .test_teams_bot_reply import SECRET, Net, make_settings

DESC = "AADSTS7000215: Invalid client secret provided: SUPER-LEAK-DESCRIPTION"


@pytest.fixture
def net(monkeypatch):
    return Net(monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(200, json={"access_token": "t", "expires_in": 3600}), S.OK),
        (
            httpx.Response(
                401, json={"error": "invalid_client", "error_description": DESC}
            ),
            S.INVALID_CREDENTIALS,
        ),
        (
            httpx.Response(
                400, json={"error": "unauthorized_client", "error_description": DESC}
            ),
            S.INVALID_CREDENTIALS,
        ),
        (
            httpx.Response(
                400,
                json={
                    "error": "invalid_request",
                    "error_codes": [7000215],
                    "error_description": DESC,
                },
            ),
            S.INVALID_CREDENTIALS,
        ),
        (
            httpx.Response(
                400,
                json={
                    "error": "invalid_request",
                    "error_codes": [90002],
                    "error_description": DESC,
                },
            ),
            S.ACCOUNT_NOT_FOUND,
        ),
        (httpx.Response(503, text="down"), S.NETWORK_ERROR),
        (httpx.Response(200, text="not json"), S.NETWORK_ERROR),
    ],
)
async def test_probe_outcomes(net, caplog, response, expected):
    caplog.set_level(logging.DEBUG)
    net.entra = lambda req: response
    result = await TokenClient().probe(make_settings())
    assert result.status is expected
    assert "SUPER-LEAK" not in repr(result) + caplog.text
    assert SECRET not in repr(result) + caplog.text


@pytest.mark.asyncio
async def test_probe_connect_error(net, caplog):
    def boom(req):
        raise httpx.ConnectError(f"cannot reach {SECRET}")

    net.entra = boom
    caplog.set_level(logging.DEBUG)
    result = await TokenClient().probe(make_settings())
    assert result.status is S.NETWORK_ERROR
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_probe_does_not_populate_cache(net):
    tc = TokenClient()
    await tc.probe(make_settings())
    await tc.probe(make_settings())
    assert len(net.entra_requests()) == 2
