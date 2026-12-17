"""HTTP layer of the A2A client: per-call pinned ``httpx`` clients with a response byte cap (AD-3, AD-4).

No a2a-sdk import. Every client is fresh, never reused, so credentials cannot leak between
connections or Apps (NFR-6). Tests inject ``transport_factory`` (e.g. ``httpx.MockTransport``);
production code reads no "test mode" flag.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from collections.abc import AsyncIterator, Callable
from typing import Protocol

import httpx
from services.a2a_client.types import A2AConnectionSpec, AuthScheme, ConnectionAuth
from utils.a2a_client_config import A2AClientConfig
from utils.log_redaction import install_httpx_url_redaction
from utils.ssrf_guard import is_forbidden_request_header, pinned_async_transport

install_httpx_url_redaction()

_WRITE_TIMEOUT_S = 30.0
_POOL_TIMEOUT_S = 5.0


_ERROR_BODY_MAX_BYTES = (
    64 * 1024
)  # error responses (status >= 400) carry no payload we use
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HEADER_UNSAFE = re.compile(r"[\r\n\x00]")


class ResponseTooLargeError(httpx.ReadError):
    """The response body exceeded ``A2A_CLIENT_MAX_RESPONSE_MB``. The message carries no URL."""


class UnsupportedContentEncodingError(httpx.DecodingError):
    """The remote compressed the body although ``identity`` was requested.

    Rejected outright: the byte cap counts wire bytes, so decoding could expand it without bound.
    """


# ----------------------------------------------------------------------- auth


def _header_safe(text: str) -> bool:
    """True when ``text`` can be sent in an HTTP header (latin-1, no CR/LF/NUL)."""
    if _HEADER_UNSAFE.search(text):
        return False
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def auth_config_is_invalid(auth: ConnectionAuth) -> bool:
    """True when the header credentials cannot be sent safely (the caller must fail closed).

    Covers a header API-key name that is not an HTTP token or is a forbidden request header, and
    any credential value containing CR/LF/NUL or non-latin-1 characters.
    """
    if auth.scheme == AuthScheme.BEARER:
        return not _header_safe(auth.token)
    if auth.scheme == AuthScheme.API_KEY and auth.api_key_location == "header":
        return (
            not _HEADER_NAME.fullmatch(auth.api_key_name)
            or is_forbidden_request_header(auth.api_key_name)
            or not _header_safe(auth.api_key_value)
        )
    return False


def auth_headers(auth: ConnectionAuth) -> dict[str, str]:
    """HTTP headers for the configured scheme (empty for none / a query API key).

    Assumes :func:`auth_config_is_invalid` is False; a forbidden API-key name yields no header.
    """
    scheme = auth.scheme
    if scheme == AuthScheme.BEARER:
        return {"Authorization": f"Bearer {auth.token}"}
    if scheme == AuthScheme.BASIC:
        raw = f"{auth.username}:{auth.password}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    if scheme == AuthScheme.API_KEY and auth.api_key_location == "header":
        if not auth.api_key_name or is_forbidden_request_header(auth.api_key_name):
            return {}
        return {auth.api_key_name: auth.api_key_value}
    return {}


def auth_query(auth: ConnectionAuth) -> dict[str, str]:
    """Query parameters for a query-string API key (empty otherwise)."""
    if (
        auth.scheme == AuthScheme.API_KEY
        and auth.api_key_location == "query"
        and auth.api_key_name
    ):
        return {auth.api_key_name: auth.api_key_value}
    return {}


def with_query(url: str, params: dict[str, str]) -> str:
    """``url`` with ``params`` set in its query string (an existing parameter of the same name is replaced)."""
    if not params:
        return url
    parts = urllib.parse.urlsplit(url)
    pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if k not in params
    ]
    pairs.extend(params.items())
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(pairs)))


# ---------------------------------------------------------------- byte cap


class _CountingStream(httpx.AsyncByteStream):
    """Counts body bytes; past ``max_bytes`` raises, or (``truncate``) silently ends the body."""

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        max_bytes: int,
        request: httpx.Request,
        *,
        truncate: bool = False,
    ):
        self._inner = inner
        self._max_bytes = max_bytes
        self._request = request
        self._truncate = truncate

    async def __aiter__(self) -> AsyncIterator[bytes]:
        total = 0
        async for chunk in self._inner:
            total += len(chunk)
            if total > self._max_bytes:
                if self._truncate:
                    yield chunk[: len(chunk) - (total - self._max_bytes)]
                    return
                raise ResponseTooLargeError(
                    "response body exceeds the size cap", request=self._request
                )
            yield chunk

    async def aclose(self) -> None:
        await self._inner.aclose()


class ByteCappedTransport(httpx.AsyncBaseTransport):
    """Wraps a transport and fails any response whose body exceeds ``max_bytes``.

    Error responses (status >= 400) are truncated to 64 KB instead of failing. The cap counts wire bytes, so a compressed
    response (``Content-Encoding`` other than identity) is refused instead of decoded.
    """

    def __init__(self, inner: httpx.AsyncBaseTransport, max_bytes: int):
        self._inner = inner
        self._max_bytes = max_bytes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        encodings = {
            t.strip().lower()
            for t in response.headers.get("content-encoding", "").split(",")
        }
        if encodings - {"", "identity"}:
            await response.aclose()
            raise UnsupportedContentEncodingError(
                "compressed response refused", request=request
            )
        # An error body is never used: keep at most 64 KB of it, so the status (401/403 vs other)
        # still decides the error code instead of the size.
        truncate = response.status_code >= 400
        limit = (
            min(self._max_bytes, _ERROR_BODY_MAX_BYTES) if truncate else self._max_bytes
        )
        declared = response.headers.get("content-length", "")
        if not truncate and declared.isdigit() and int(declared) > limit:
            await response.aclose()
            raise ResponseTooLargeError(
                "response body exceeds the size cap", request=request
            )
        response.stream = _CountingStream(
            response.stream, limit, request, truncate=truncate
        )  # type: ignore[arg-type]
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


# --------------------------------------------------------------------- factory


class HttpClientFactory(Protocol):
    def create(self, spec: A2AConnectionSpec, *, timeout_s: float) -> httpx.AsyncClient:
        """A fresh client for one operation; the caller closes it."""
        ...


class PinnedHttpClientFactory:
    """Builds per-call clients: pinned (SSRF-checked) transport + byte cap, no redirects, no env proxies."""

    def __init__(
        self,
        cfg: A2AClientConfig,
        *,
        transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    ):
        self._cfg = cfg
        self._transport_factory = transport_factory or self._pinned_transport

    def _pinned_transport(self) -> httpx.AsyncBaseTransport:
        return pinned_async_transport(
            connect_timeout_s=self._cfg.connect_timeout_s, policy=self._cfg.ssrf_policy
        )

    def create(self, spec: A2AConnectionSpec, *, timeout_s: float) -> httpx.AsyncClient:
        params = auth_query(spec.auth)
        return httpx.AsyncClient(
            transport=ByteCappedTransport(
                self._transport_factory(), self._cfg.max_response_bytes
            ),
            timeout=httpx.Timeout(
                connect=self._cfg.connect_timeout_s,
                read=timeout_s,
                write=_WRITE_TIMEOUT_S,
                pool=_POOL_TIMEOUT_S,
            ),
            follow_redirects=False,
            # An env proxy mount would bypass the pinned transport (and its SSRF checks).
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
            params=params or None,
        )
