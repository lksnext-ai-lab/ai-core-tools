"""Client-credentials token for the Bot Connector, cached per (channel, credentials).

Only ``access_token``, ``expires_in``, ``error`` and the AADSTS number of ``error_codes`` are read from the Entra
response; nothing from it (nor the secret) is ever logged or echoed.

The cache is shared by every event loop of the process (FastAPI's and DBOS's): shared state is guarded by a
``threading.Lock`` that is never held across an ``await``, and the single-flight ``asyncio.Lock`` objects are
kept per running loop.
"""

import asyncio
import json
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

import httpx
from utils.logger import get_logger
from utils.ssrf_guard import FetchError, FetchUnresolvableError, SsrfBlockedError

from connectors.core.http import parse_retry_after, pinned_client
from connectors.core.inbound_types import (
    ConnectionTestResult,
    ConnectionTestStatus,
    InboundErrorCode,
)
from connectors.providers.teams_bot.config import TeamsBotChannelSettings
from connectors.providers.teams_bot.constants import (
    TOKEN_AUTHORITY_TEMPLATE,
    TOKEN_CACHE_MAX_ENTRIES,
    TOKEN_FAILURE_COOLDOWN_S,
    TOKEN_MAX_LENGTH,
    TOKEN_MAX_LIFETIME_S,
    TOKEN_MAX_RESPONSE_BYTES,
    TOKEN_REFRESH_MARGIN_S,
    TOKEN_REQUEST_TIMEOUT_S,
    TOKEN_SCOPE,
)

logger = get_logger(__name__)

_CacheKey = tuple[int, str]
_INVALID_CLIENT_ERRORS: Final = frozenset({"invalid_client", "unauthorized_client"})
_INVALID_CLIENT_AADSTS: Final = frozenset({7000215, 7000222, 700016})
_ACCOUNT_NOT_FOUND_AADSTS: Final = frozenset({90002})


class TokenError(Exception):
    """The token could not be obtained. The message is fixed; ``code`` says why (``probe_status`` for the test).

    ``retryable`` marks transient failures (Entra unavailable or throttling, network): nothing was sent to the
    connector, so retrying is safe. ``retry_after`` is the server's hint in seconds, when it gave one.
    """

    def __init__(
        self,
        code: InboundErrorCode,
        probe_status: ConnectionTestStatus = ConnectionTestStatus.NETWORK_ERROR,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__("Teams bot token unavailable")
        self.code = code
        self.probe_status = probe_status
        self.retryable = retryable
        self.retry_after = retry_after


def _network_error() -> TokenError:
    return TokenError(InboundErrorCode.NETWORK_ERROR, retryable=True)


def token_url(settings: TeamsBotChannelSettings) -> str:
    """Token endpoint: the bot's tenant when single tenant, ``botframework.com`` when multi tenant.

    Raises:
        TokenError: (not retryable) for a single-tenant setting without a tenant.
    """
    config = settings.public_config
    if config.app_type == "single_tenant":
        if not config.bot_tenant_id:
            raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE)
        tenant = config.bot_tenant_id
    else:
        tenant = "botframework.com"
    return f"{TOKEN_AUTHORITY_TEMPLATE.format(tenant=tenant)}/oauth2/v2.0/token"


def _aadsts(body: dict[str, object]) -> set[int]:
    codes = body.get("error_codes")
    if not isinstance(codes, list):
        return set()
    return {
        code
        for code in codes[:20]
        if isinstance(code, int) and not isinstance(code, bool)
    }


def _error_from_body(body: dict[str, object]) -> TokenError:
    error = body.get("error")
    error = error if isinstance(error, str) else ""
    codes = _aadsts(body)
    if error in _INVALID_CLIENT_ERRORS or codes & _INVALID_CLIENT_AADSTS:
        return TokenError(
            InboundErrorCode.CREDENTIALS_REJECTED,
            ConnectionTestStatus.INVALID_CREDENTIALS,
        )
    if error == "temporarily_unavailable":
        return TokenError(InboundErrorCode.PROVIDER_UNAVAILABLE, retryable=True)
    if codes & _ACCOUNT_NOT_FOUND_AADSTS:
        return TokenError(
            InboundErrorCode.TOKEN_UNAVAILABLE, ConnectionTestStatus.ACCOUNT_NOT_FOUND
        )
    return TokenError(
        InboundErrorCode.TOKEN_UNAVAILABLE, ConnectionTestStatus.NETWORK_ERROR
    )


def _parse_json_object(raw: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _status_error(status: int, retry_after: str | None) -> TokenError | None:
    """Errors decided by the status alone (the body is not read); ``None`` for 200 and for 400/401."""
    if status >= 500:
        return TokenError(
            InboundErrorCode.PROVIDER_UNAVAILABLE,
            retryable=True,
            retry_after=parse_retry_after(retry_after),
        )
    if status in {408, 429}:
        return TokenError(
            InboundErrorCode.PROVIDER_THROTTLED,
            retryable=True,
            retry_after=parse_retry_after(retry_after),
        )
    if status not in {200, 400, 401}:
        return TokenError(InboundErrorCode.TOKEN_UNAVAILABLE)
    return None


async def _fetch(url: str, form: dict[str, str]) -> tuple[int, bytes]:
    """POST the token request; return ``(status, body)`` (body only read for 200/400/401, size-capped)."""
    body = bytearray()
    async with (
        pinned_client(TOKEN_REQUEST_TIMEOUT_S) as client,
        client.stream(
            "POST", url, data=form, headers={"Accept-Encoding": "identity"}
        ) as response,
    ):
        status = response.status_code
        failure = _status_error(status, response.headers.get("Retry-After"))
        if failure is not None:
            raise failure
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > TOKEN_MAX_RESPONSE_BYTES:
                raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE)
    return status, bytes(body)


async def _request_token_inner(
    settings: TeamsBotChannelSettings,
) -> tuple[str, float]:
    """Ask Entra for a token; return ``(token, lifetime_seconds)``.

    Raises:
        TokenError: with a fixed message, whatever the failure.
    """
    url = token_url(settings)
    form = {
        "grant_type": "client_credentials",
        "client_id": settings.public_config.bot_app_id,
        "client_secret": settings.credentials.client_secret.get_secret_value(),
        "scope": TOKEN_SCOPE,
    }
    try:
        async with asyncio.timeout(TOKEN_REQUEST_TIMEOUT_S * 2):
            status, raw = await _fetch(url, form)
    except TokenError:
        raise
    except SsrfBlockedError as exc:
        if isinstance(exc, FetchUnresolvableError):
            raise _network_error() from None
        raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE) from None
    except (httpx.RequestError, FetchError, TimeoutError):
        raise _network_error() from None
    parsed = _parse_json_object(raw)
    if status == 200:
        return _success(parsed)
    if parsed is not None:
        raise _error_from_body(parsed)
    raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE)


def _success(parsed: dict[str, object] | None) -> tuple[str, float]:
    token = parsed.get("access_token") if parsed else None
    lifetime = parsed.get("expires_in") if parsed else None
    if not (
        isinstance(token, str)
        and 0 < len(token) <= TOKEN_MAX_LENGTH
        and token.isascii()
        and token.isprintable()
    ):
        raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE)
    if not isinstance(lifetime, int) or isinstance(lifetime, bool) or lifetime <= 0:
        raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE)
    return token, float(min(lifetime, TOKEN_MAX_LIFETIME_S))


async def _request_token(settings: TeamsBotChannelSettings) -> tuple[str, float]:
    """``_request_token_inner`` where nothing but a ``TokenError`` can escape (also on the probe path).

    Raises:
        TokenError: with a fixed message, whatever the failure.
    """
    try:
        return await _request_token_inner(settings)
    except TokenError:
        raise
    except Exception as exc:  # noqa: BLE001 - deliberate last resort, nothing may leak
        logger.error("Teams bot token request crashed: %s", type(exc).__name__)
        raise TokenError(InboundErrorCode.TOKEN_UNAVAILABLE) from None


@dataclass
class _Slot:
    """A single-flight lock plus the number of callers using it (a used slot is never evicted).

    The slot is removed as soon as the last user leaves: a lock that saw contention references its loop, so keeping
    it would keep a finished loop alive.
    """

    lock: asyncio.Lock
    users: int = 0
    key: object = None
    loop: asyncio.AbstractEventLoop | None = None


@dataclass(frozen=True)
class _Failure:
    error: tuple[InboundErrorCode, ConnectionTestStatus, bool, float | None]
    until: float

    def to_error(self, now: float) -> TokenError:
        """The cached error; a retryable one advertises the time left of the cooldown as ``retry_after``."""
        code, probe_status, retryable, _ = self.error
        remaining = max(0.0, self.until - now) if retryable else None
        return TokenError(
            code, probe_status, retryable=retryable, retry_after=remaining
        )


class TokenClient:
    """Token cache shared by every event loop of the process (one instance per provider)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._mutex = (
            threading.Lock()
        )  # guards everything below; never held across an await
        self._tokens: OrderedDict[_CacheKey, tuple[str, float]] = OrderedDict()
        self._failures: OrderedDict[_CacheKey, _Failure] = OrderedDict()
        self._slots: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, OrderedDict[_CacheKey, _Slot]
        ] = weakref.WeakKeyDictionary()

    @staticmethod
    def _key(settings: TeamsBotChannelSettings, channel_id: int) -> _CacheKey:
        return channel_id, settings.fingerprint()

    def _lookup(self, key: _CacheKey) -> str | None:
        """Cached token, or ``None``; raises the cached failure while its cooldown lasts."""
        now = self._clock()
        with self._mutex:
            entry = self._tokens.get(key)
            if entry is not None:
                if entry[1] > now:
                    return entry[0]
                del self._tokens[key]
            failure = self._failures.get(key)
            if failure is not None:
                if failure.until > now:
                    raise failure.to_error(now)
                del self._failures[key]
        return None

    def _acquire_slot(self, key: _CacheKey) -> _Slot:
        loop = asyncio.get_running_loop()
        with self._mutex:
            slots = self._slots.setdefault(loop, OrderedDict())
            slot = slots.get(key)
            if slot is None:
                slot = slots[key] = _Slot(asyncio.Lock(), key=key, loop=loop)
            else:
                slots.move_to_end(key)
            slot.users += 1
            # Defensive: slots are dropped as soon as they are unused, so this bound is normally never reached.
            if len(slots) > TOKEN_CACHE_MAX_ENTRIES:
                for old_key, old in list(slots.items()):
                    if len(slots) <= TOKEN_CACHE_MAX_ENTRIES:
                        break
                    if old.users == 0:
                        del slots[old_key]
        return slot

    def _release_slot(self, slot: _Slot) -> None:
        with self._mutex:
            slot.users -= 1
            if slot.users > 0 or slot.loop is None:
                return
            slots = self._slots.get(slot.loop)
            if slots is not None and slots.get(slot.key) is slot:  # type: ignore[call-overload]
                del slots[slot.key]  # type: ignore[arg-type]
                if not slots:
                    del self._slots[slot.loop]

    def _store(self, key: _CacheKey, token: str, lifetime: float) -> None:
        margin = min(TOKEN_REFRESH_MARGIN_S, lifetime / 2)
        with self._mutex:
            self._failures.pop(key, None)
            self._tokens.pop(key, None)
            self._tokens[key] = (token, self._clock() + lifetime - margin)
            while len(self._tokens) > TOKEN_CACHE_MAX_ENTRIES:
                self._tokens.popitem(last=False)

    def _store_failure(self, key: _CacheKey, exc: TokenError) -> None:
        failure = _Failure(
            (exc.code, exc.probe_status, exc.retryable, exc.retry_after),
            self._clock()
            + max(TOKEN_FAILURE_COOLDOWN_S, min(exc.retry_after or 0.0, 300.0)),
        )
        with self._mutex:
            self._failures.pop(key, None)
            self._failures[key] = failure
            while len(self._failures) > TOKEN_CACHE_MAX_ENTRIES:
                self._failures.popitem(last=False)

    async def get_token(
        self, settings: TeamsBotChannelSettings, channel_id: int
    ) -> str:
        """Return a valid token, requesting one (single flight per key and loop) when none is cached.

        A failed request is remembered for ``TOKEN_FAILURE_COOLDOWN_S`` so that waiters and callers in that
        window fail fast with the same error instead of repeating the call.

        Raises:
            TokenError: when Entra does not provide a token.
        """
        key = self._key(settings, channel_id)
        token = self._lookup(key)
        if token is not None:
            return token
        slot = self._acquire_slot(key)
        try:
            async with slot.lock:
                token = self._lookup(key)
                if token is not None:
                    return token
                try:
                    token, lifetime = await _request_token(settings)
                except TokenError as exc:
                    logger.warning("Teams bot token request failed: %s", exc.code.value)
                    self._store_failure(key, exc)
                    raise
                self._store(key, token, lifetime)
                return token
        finally:
            self._release_slot(slot)

    def invalidate(
        self,
        settings: TeamsBotChannelSettings,
        channel_id: int,
        token: str | None = None,
    ) -> None:
        """Drop the cached token; with ``token``, only if it is still that one (a newer token is kept)."""
        key = self._key(settings, channel_id)
        with self._mutex:
            entry = self._tokens.get(key)
            if entry is not None and (token is None or entry[0] == token):
                del self._tokens[key]

    async def probe(self, settings: TeamsBotChannelSettings) -> ConnectionTestResult:
        """Connection test: request a token (never cached) and classify the outcome."""
        try:
            await _request_token(settings)
        except TokenError as exc:
            return ConnectionTestResult(exc.probe_status)
        return ConnectionTestResult(ConnectionTestStatus.OK)
