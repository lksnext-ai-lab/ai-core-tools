"""Agent Card fetcher (plan.md AD-7): SSRF-guarded, size/time capped, JSON decode only.

Never logs or surfaces an exception text or a full URL: a query-string API key can ride in either.
Failures become :class:`A2AClientAppError` with a stable code; logs carry origin + path + class name.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Awaitable, Callable
from typing import Any

from services.a2a_client.card_policy import redact_url, validate_card_url
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode
from services.a2a_client.http import (
    auth_config_is_invalid,
    auth_headers,
    auth_query,
    with_query,
)
from services.a2a_client.types import ConnectionAuth
from utils.a2a_client_config import A2AClientConfig
from utils.logger import get_logger
from utils.ssrf_guard import (
    FetchedFile,
    FetchError,
    FetchStatusError,
    FetchTooLargeError,
    FetchUnresolvableError,
    SsrfBlockedError,
    SsrfPolicy,
    SsrfResult,
    fetch_bytes,
)

logger = get_logger(__name__)

# Fixed policy (AD-7), deliberately not configurable: every hop is SSRF re-validated and credentials are
# dropped after a cross-origin hop, so a larger budget buys nothing for legitimate card hosting.
_MAX_CARD_REDIRECTS = 3

FetchCallable = Callable[..., Awaitable[FetchedFile]]


def url_error_code(result: SsrfResult, url: str, policy: SsrfPolicy) -> A2AErrorCode:
    """Stable code for a failed :meth:`SsrfPolicy.check_url` / ``validate_url_async`` result.

    A bad scheme, host or port is ``A2A_INVALID_URL``. Plain ``http`` that the policy refuses (not
    allowlisted), a blocked address and a DNS failure map to ``A2A_BLOCKED_DESTINATION`` /
    ``A2A_UNREACHABLE`` respectively.
    """
    if result.reason == "blocked":
        return A2AErrorCode.A2A_BLOCKED_DESTINATION
    if result.reason == "unresolvable":
        return A2AErrorCode.A2A_UNREACHABLE
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except ValueError:
        scheme = ""
    if scheme == "http" and "http" in policy.allowed_schemes:
        return (
            A2AErrorCode.A2A_BLOCKED_DESTINATION
        )  # plain http to a non-allowlisted host
    return A2AErrorCode.A2A_INVALID_URL


class CardFetcher:
    """Fetches and JSON-decodes an Agent Card. ``fetch`` is injectable for tests."""

    def __init__(self, cfg: A2AClientConfig, fetch: FetchCallable = fetch_bytes):
        self._cfg = cfg
        self._fetch = fetch

    async def fetch(self, url: str, auth: ConnectionAuth) -> tuple[dict[str, Any], str]:
        """Fetch ``url`` and return ``(card_json, final_url)``.

        ``final_url`` is the URL after redirects with its query string, fragment and userinfo removed
        (a query API key must never be stored). Credentials are attached only when
        ``auth.apply_to_card_fetch`` is set, and only to the original origin (``fetch_bytes`` rule).

        Raises:
            A2AClientAppError: ``A2A_INVALID_URL``, ``A2A_BLOCKED_DESTINATION``, ``A2A_AUTH_FAILED``,
                ``A2A_CARD_TOO_LARGE``, ``A2A_UNREACHABLE`` or ``A2A_INVALID_CARD``.
        """
        policy = self._cfg.ssrf_policy
        # Credentials and query-string keys belong in the auth config, never in the stored URL.
        if isinstance(validate_card_url(url), A2AErrorCode):
            logger.warning(
                "a2a client card fetch rejected code=%s target=%s",
                A2AErrorCode.A2A_INVALID_URL,
                redact_url(url),
            )
            raise A2AClientAppError(A2AErrorCode.A2A_INVALID_URL)
        rejected = policy.check_url(url)
        if rejected is not None:
            code = url_error_code(rejected, url, policy)
            logger.warning(
                "a2a client card fetch rejected code=%s target=%s",
                code,
                redact_url(url),
            )
            raise A2AClientAppError(code)

        headers: dict[str, str] | None = None
        request_url = url
        if auth.apply_to_card_fetch:
            if auth_config_is_invalid(auth):
                logger.warning(
                    "a2a client card fetch: invalid auth config scheme=%s", auth.scheme
                )
                raise A2AClientAppError(A2AErrorCode.A2A_AUTH_FAILED)
            headers = auth_headers(auth) or None
            request_url = with_query(url, auth_query(auth))

        target = redact_url(url)
        try:
            fetched = await self._fetch(
                request_url,
                max_bytes=self._cfg.card_max_bytes,
                timeout_s=self._cfg.card_timeout_s,
                max_redirects=_MAX_CARD_REDIRECTS,
                policy=policy,
                headers=headers,
            )
        except FetchError as exc:
            code = self._code_for(exc)
            logger.warning(
                "a2a client card fetch failed code=%s exc=%s target=%s",
                code,
                type(exc).__name__,
                target,
            )
            raise A2AClientAppError(code) from None

        card = self._decode(fetched.content, target)
        return card, redact_url(fetched.final_url) or target

    @staticmethod
    def _code_for(exc: FetchError) -> A2AErrorCode:
        if isinstance(exc, FetchUnresolvableError):
            return A2AErrorCode.A2A_UNREACHABLE
        if isinstance(exc, SsrfBlockedError):
            return A2AErrorCode.A2A_BLOCKED_DESTINATION
        if isinstance(exc, FetchTooLargeError):
            return A2AErrorCode.A2A_CARD_TOO_LARGE
        if isinstance(exc, FetchStatusError) and exc.status in (401, 403):
            return A2AErrorCode.A2A_AUTH_FAILED
        return A2AErrorCode.A2A_UNREACHABLE

    @staticmethod
    def _decode(content: bytes, target: str) -> dict[str, Any]:
        try:
            data = json.loads(content)
        except (
            ValueError,
            RecursionError,
        ) as exc:  # UnicodeDecodeError is a ValueError
            logger.warning(
                "a2a client card is not JSON exc=%s target=%s",
                type(exc).__name__,
                target,
            )
            raise A2AClientAppError(A2AErrorCode.A2A_INVALID_CARD) from None
        if not isinstance(data, dict):
            logger.warning("a2a client card is not a JSON object target=%s", target)
            raise A2AClientAppError(A2AErrorCode.A2A_INVALID_CARD)
        return data
