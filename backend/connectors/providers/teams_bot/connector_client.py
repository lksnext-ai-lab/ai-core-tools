"""Bot Connector REST calls (reply and typing) with the AD-5 outcome classification.

The ``Authorization`` header is built here and nowhere else; responses are never read (only status and
``Retry-After``), and nothing about the request is logged (only exception class names).
"""

import asyncio
import re
from typing import Any
from urllib.parse import quote

import httpx
from utils.logger import get_logger
from utils.ssrf_guard import FetchError, FetchUnresolvableError, SsrfBlockedError

from connectors.core.http import parse_retry_after, pinned_client
from connectors.core.inbound_types import InboundErrorCode, ReplyResult, ReplyStatus
from connectors.providers.teams_bot.constants import CONNECTOR_TIMEOUT_S

logger = get_logger(__name__)

_SURROGATES = re.compile("[\ud800-\udfff]")
_NETWORK = ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
_UNKNOWN = ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
_NOT_SENT = ReplyResult(ReplyStatus.FAILED, InboundErrorCode.PROVIDER_REJECTED)


def classify_status(status: int, retry_after_header: str | None) -> ReplyResult:
    """Map the connector's HTTP status to a reply outcome."""
    if 200 <= status < 300:
        return ReplyResult(ReplyStatus.ACCEPTED, http_status=status)
    if status == 429:
        return ReplyResult(
            ReplyStatus.RETRYABLE,
            InboundErrorCode.PROVIDER_THROTTLED,
            retry_after=parse_retry_after(retry_after_header),
            http_status=status,
        )
    if status >= 500:
        return ReplyResult(
            ReplyStatus.RETRYABLE,
            InboundErrorCode.PROVIDER_UNAVAILABLE,
            retry_after=parse_retry_after(retry_after_header),
            http_status=status,
        )
    if status in {401, 403}:
        return ReplyResult(
            ReplyStatus.FAILED,
            InboundErrorCode.CREDENTIALS_REJECTED,
            http_status=status,
        )
    if status == 404:
        return ReplyResult(
            ReplyStatus.FAILED,
            InboundErrorCode.CONVERSATION_NOT_FOUND,
            http_status=status,
        )
    return ReplyResult(
        ReplyStatus.FAILED, InboundErrorCode.PROVIDER_REJECTED, http_status=status
    )


async def _send(client: httpx.AsyncClient, request: httpx.Request) -> ReplyResult:
    response = await client.send(request, stream=True)
    try:
        return classify_status(
            response.status_code, response.headers.get("Retry-After")
        )
    finally:
        await response.aclose()


_SENT_EVENTS = frozenset(
    {"http11.send_request_headers.started", "http2.send_request_headers.started"}
)


async def _post(url: str, token: str, body: dict[str, Any]) -> ReplyResult:
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    built = False
    sent = False  # True once httpcore starts writing the request: from then on the outcome may be "unknown"

    async def trace(event: str, info: dict[str, Any]) -> None:
        nonlocal sent
        if event in _SENT_EVENTS:
            sent = True

    try:
        async with (
            asyncio.timeout(CONNECTOR_TIMEOUT_S + 5),
            pinned_client(CONNECTOR_TIMEOUT_S) as client,
        ):
            request = client.build_request(
                "POST", url, json=body, headers=headers, extensions={"trace": trace}
            )
            built = True
            return await _send(client, request)
    except FetchUnresolvableError:
        return _NETWORK
    except SsrfBlockedError:
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_ENDPOINT_REJECTED)
    except FetchError:
        return _NETWORK
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return _NETWORK
    except (httpx.LocalProtocolError, httpx.UnsupportedProtocol):
        return _NOT_SENT  # rejected locally, never sent
    except (httpx.RequestError, TimeoutError):
        # Read/write error or timeout: unknown only if the request had started going out.
        return _UNKNOWN if sent else _NETWORK
    except Exception as exc:  # noqa: BLE001 - deliberate last resort
        # Never let an exception escape (its message could carry the reply text); log the class only.
        logger.error("Teams bot connector call failed: %s", type(exc).__name__)
        if not built:
            return _NOT_SENT
        return _UNKNOWN if sent else _NETWORK


async def post_reply(
    base: str, conversation_id: str, activity_id: str, token: str, text: str
) -> ReplyResult:
    """Reply to an activity: ``POST {base}v3/conversations/{conversation}/activities/{activity}``."""
    url = f"{base}v3/conversations/{quote(conversation_id, safe='')}/activities/{quote(activity_id, safe='')}"
    body = {
        "type": "message",
        "text": _SURROGATES.sub(
            "�", text
        ),  # lone surrogates cannot be encoded as UTF-8 JSON
        "textFormat": "markdown",
        "replyToId": activity_id,
    }
    return await _post(url, token, body)


async def post_typing(base: str, conversation_id: str, token: str) -> ReplyResult:
    """Send the typing indicator: ``POST {base}v3/conversations/{conversation}/activities``."""
    url = f"{base}v3/conversations/{quote(conversation_id, safe='')}/activities"
    return await _post(url, token, {"type": "typing"})
