"""Outbound flow of the Teams bot: validate ``serviceUrl`` -> get token -> call the Bot Connector.

Worst-case time of one send (for sizing delivery budgets): DNS 5 s + token 20 s + POST 25 s = 50 s, doubled when a
401 triggers the single retry with a fresh token: about 95 s (the retry skips DNS).
"""

from collections.abc import Awaitable, Callable, Mapping

from connectors.core.inbound_types import InboundErrorCode, ReplyResult, ReplyStatus
from connectors.providers.teams_bot.activity import validate_reply_data
from connectors.providers.teams_bot.config import TeamsBotChannelSettings
from connectors.providers.teams_bot.connector_client import post_reply, post_typing
from connectors.providers.teams_bot.service_url import (
    ServiceUrlFault,
    check_service_url,
)
from connectors.providers.teams_bot.token_client import TokenClient, TokenError

_REJECTED = ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_ENDPOINT_REJECTED)
_UNRESOLVED = ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)


def _token_failure(exc: TokenError) -> ReplyResult:
    if exc.retryable:
        return ReplyResult(ReplyStatus.RETRYABLE, exc.code, retry_after=exc.retry_after)
    return ReplyResult(ReplyStatus.FAILED, exc.code)


async def _send(
    token_client: TokenClient,
    settings: TeamsBotChannelSettings,
    channel_id: int,
    data: Mapping[str, str],
    call: Callable[[str, str], Awaitable[ReplyResult]],
) -> ReplyResult:
    try:
        validate_reply_data(data)
    except ValueError:
        return _REJECTED
    base = await check_service_url(data["service_url"])
    if base is ServiceUrlFault.REJECTED:
        return _REJECTED  # nothing was requested: neither Entra nor the connector
    if isinstance(base, ServiceUrlFault):
        return _UNRESOLVED
    try:
        token = await token_client.get_token(settings, channel_id)
    except TokenError as exc:
        return _token_failure(exc)
    result = await call(base, token)
    if result.error_code is not InboundErrorCode.CREDENTIALS_REJECTED:
        return result
    if result.http_status != 401:
        return result  # 403: the credentials are refused, a fresh token would not help
    token_client.invalidate(settings, channel_id, token)
    # A 401 may only mean the cached token was revoked: retry once with a fresh one (never on 403).
    try:
        fresh = await token_client.get_token(settings, channel_id)
    except TokenError as exc:
        return _token_failure(exc)
    if fresh == token:
        return result
    second = await call(base, fresh)
    if second.error_code is InboundErrorCode.CREDENTIALS_REJECTED:
        token_client.invalidate(settings, channel_id, fresh)
    return second


async def send_teams_reply(
    token_client: TokenClient,
    settings: TeamsBotChannelSettings,
    channel_id: int,
    data: Mapping[str, str],
    text: str,
) -> ReplyResult:
    """Reply (markdown) to the activity described by ``data`` (``service_url``, ``conversation_id``, ``activity_id``)."""
    return await _send(
        token_client,
        settings,
        channel_id,
        data,
        lambda base, token: post_reply(
            base, data["conversation_id"], data["activity_id"], token, text
        ),
    )


async def send_teams_typing(
    token_client: TokenClient,
    settings: TeamsBotChannelSettings,
    channel_id: int,
    data: Mapping[str, str],
) -> ReplyResult:
    """Send the typing indicator to the conversation described by ``data``."""
    return await _send(
        token_client,
        settings,
        channel_id,
        data,
        lambda base, token: post_typing(base, data["conversation_id"], token),
    )
