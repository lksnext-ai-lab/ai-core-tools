"""Async, single-flight JWKS cache for inbound request verification (no sync I/O on the event loop).

Keys come from an OpenID metadata document or a direct JWKS URL, both pinned to an https host allowlist.
Downloads use the SSRF-pinned ``httpx.AsyncClient`` (no redirects, no env proxies) with a streamed byte cap.
Nothing here logs or raises URLs, paths or key material; log lines only carry the host.
"""

import asyncio
import json
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlsplit

from utils.logger import get_logger

from connectors.core.http import pinned_client
from connectors.core.messages import JsonValue

logger = get_logger(__name__)


class KeysUnavailableError(Exception):
    """No valid signing keys are available (never fetched, or stale beyond ``max_stale_s``)."""

    def __init__(self) -> None:
        super().__init__("Signing keys are unavailable")


class JwksFetchError(Exception):
    """A metadata/JWKS download or validation failed (fixed message, no URL or content)."""

    def __init__(self) -> None:
        super().__init__("Signing key download failed")


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    return value


@dataclass(frozen=True)
class KeySnapshot:
    """Immutable view of the cached JWKs (``kid`` -> raw JWK).

    ``fetched_at`` is expressed in the cache clock (monotonic by default, not wall time) and marks the
    moment the download that produced these keys started.
    """

    keys: Mapping[str, Mapping[str, JsonValue]]
    fetched_at: float

    def jwk(self, kid: str) -> dict[str, JsonValue] | None:
        """Return a fresh mutable copy of the JWK for ``kid`` (e.g. for ``jwt.PyJWK``), or None."""
        found = self.keys.get(kid)
        return None if found is None else _thaw(found)  # type: ignore[return-value]


_ALGS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"})
_COLD_BACKOFF_CAP_S = 60.0
_PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth"})
_MAX_KID_LEN = 256
_SCALARS = (str, int, float, bool, type(None))


def _validated_host(url: str, allowed_hosts: frozenset[str]) -> str:
    """Return the lowercased host if ``url`` is an https URL on an allowed host, else raise ValueError."""
    if not url.isascii() or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("URL is not valid")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL is not valid") from exc
    if parts.scheme != "https" or not host or parts.username is not None or parts.password is not None:
        raise ValueError("URL must be https without credentials")
    if port not in (None, 443):
        raise ValueError("URL port is not allowed")
    if host not in allowed_hosts:
        raise ValueError("URL host is not allowed")
    return host


def _is_acceptable_jwk(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    kid = item.get("kid")
    if not isinstance(kid, str) or not kid or len(kid) > _MAX_KID_LEN:
        return False
    if item.get("alg", "RS256") not in _ALGS:
        return False
    if item.get("kty") != "RSA" or item.get("use", "sig") != "sig" or _PRIVATE_MEMBERS & item.keys():
        return False
    return all(
        isinstance(v, _SCALARS) or (isinstance(v, list) and all(isinstance(x, _SCALARS) for x in v))
        for v in item.values()
    )


class AsyncJwksCache:
    """TTL cache of remote signing keys with single-flight refresh and bounded stale fallback.

    Use one instance per event loop: it is bound to the first running loop and raises ``RuntimeError`` if
    used from another one.
    """

    def __init__(
        self,
        *,
        metadata_url: str | None,
        jwks_url: str | None,
        allowed_hosts: frozenset[str],
        ttl_s: float = 43_200,
        min_refresh_interval_s: float = 300,
        max_stale_s: float = 432_000,
        fetch_timeout_s: float = 5.0,
        max_response_bytes: int = 524_288,
        max_keys: int = 100,
        clock: Callable[[], float] = time.monotonic,
        backoff_base_s: float = 1.0,
        rng: Callable[[], float] = random.random,
    ) -> None:
        if (metadata_url is None) == (jwks_url is None):
            raise ValueError("Exactly one of metadata_url or jwks_url is required")
        if ttl_s <= 0 or min_refresh_interval_s < 0 or max_stale_s < ttl_s or fetch_timeout_s <= 0:
            raise ValueError("Invalid cache timing parameters")
        if max_response_bytes <= 0 or max_keys < 1 or backoff_base_s <= 0:
            raise ValueError("Invalid cache size parameters")
        self._allowed = frozenset(h.lower() for h in allowed_hosts)
        _validated_host(metadata_url or jwks_url or "", self._allowed)
        self._metadata_url = metadata_url
        self._jwks_url = jwks_url
        self._ttl = ttl_s
        self._min_interval = min_refresh_interval_s
        self._max_stale = max_stale_s
        self._timeout = fetch_timeout_s
        self._max_bytes = max_response_bytes
        self._max_keys = max_keys
        self._clock = clock
        self._backoff_base = backoff_base_s
        self._rng = rng
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._keys: Mapping[str, Mapping[str, JsonValue]] = MappingProxyType({})
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self._failures = 0
        self._jitter = 0.0

    # ---- public ---------------------------------------------------------------------------------
    async def snapshot_for(self, kid: str | None) -> KeySnapshot:
        """Return the current keys, refreshing when expired or when ``kid`` is unknown (rate limited).

        Callers' request deadlines should exceed ``2 * fetch_timeout_s`` (the refresh deadline). If the caller
        holding the refresh is cancelled, the throttle state is restored so the next waiter retries.

        Raises:
            KeysUnavailableError: no valid keys could be obtained and none are usable from cache.
            RuntimeError: the cache is used from a different event loop than the first one.
        """
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("AsyncJwksCache used from a different event loop")
        now = self._clock()
        if not self._needs_refresh(kid, now) and self._usable(now):
            return self._snapshot()
        async with self._lock:
            now = self._clock()
            if self._needs_refresh(kid, now):
                previous = (self._last_attempt, self._failures, self._jitter)
                try:
                    await self._refresh(now)
                except asyncio.CancelledError:
                    self._last_attempt, self._failures, self._jitter = previous
                    raise
            if not self._usable(now):
                raise KeysUnavailableError()
            return self._snapshot()

    # ---- state ----------------------------------------------------------------------------------
    def _usable(self, now: float) -> bool:
        return self._fetched_at is not None and now - self._fetched_at <= self._max_stale

    def _snapshot(self) -> KeySnapshot:
        if self._fetched_at is None:
            raise KeysUnavailableError()
        return KeySnapshot(keys=self._keys, fetched_at=self._fetched_at)

    def _throttled(self, now: float) -> bool:
        """Throttle by the long interval while keys are usable, by short capped backoff otherwise."""
        if self._last_attempt is None:
            return False
        wait = self._min_interval if self._usable(now) else self._next_backoff()
        return now - self._last_attempt < wait

    def _next_backoff(self) -> float:
        """Delay before retrying when no usable keys exist.

        The first delay equals ``backoff_base_s``; it doubles per consecutive failure, jitter (up to +25%) is
        applied, then the result is capped at ``min(min_refresh_interval_s, 60 s)`` so recovery after a long
        outage takes about a minute at most.
        """
        exponent = max(self._failures - 1, 0)
        delay = self._backoff_base * (2 ** min(exponent, 30)) * (1 + 0.25 * self._jitter)
        return min(delay, self._min_interval, _COLD_BACKOFF_CAP_S)

    def _needs_refresh(self, kid: str | None, now: float) -> bool:
        """True when a download should be attempted now (expired or unknown kid, outside the throttle)."""
        if self._throttled(now):
            return False
        if self._fetched_at is None or now - self._fetched_at > self._ttl:
            return True
        return kid is not None and kid not in self._keys

    async def _refresh(self, now: float) -> None:
        self._last_attempt = now
        host = urlsplit(self._metadata_url or self._jwks_url or "").hostname or "unknown"
        try:
            async with asyncio.timeout(self._timeout * 2):
                jwks_url = self._jwks_url
                if jwks_url is None:
                    metadata = await self._download_json(self._metadata_url or "")
                    jwks_uri = metadata.get("jwks_uri") if isinstance(metadata, dict) else None
                    if not isinstance(jwks_uri, str):
                        raise JwksFetchError()
                    try:
                        _validated_host(jwks_uri, self._allowed)
                    except ValueError:
                        raise JwksFetchError() from None
                    jwks_url = jwks_uri
                host = urlsplit(jwks_url).hostname or "unknown"
                keys = self._parse_keys(await self._download_json(jwks_url))
        except Exception as exc:  # noqa: BLE001 - any failure falls back to stale keys; CancelledError propagates
            self._failures += 1
            self._jitter = self._rng()
            usable = self._usable(now)
            logger.warning(
                "jwks.refresh outcome=%s keys=%d host=%s error=%s",
                "stale" if usable else "failed", len(self._keys) if usable else 0, host, type(exc).__name__,
            )
            return
        self._keys = keys
        self._fetched_at = now
        self._failures = 0
        self._jitter = 0.0
        logger.info("jwks.refresh outcome=ok keys=%d host=%s", len(keys), host)

    def _parse_keys(self, document: object) -> Mapping[str, Mapping[str, JsonValue]]:
        raw = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(raw, list):
            raise JwksFetchError()
        parsed: dict[str, Mapping[str, JsonValue]] = {}
        for item in raw:
            if len(parsed) >= self._max_keys:
                break
            if _is_acceptable_jwk(item) and item["kid"] not in parsed:
                parsed[item["kid"]] = _freeze(item)  # type: ignore[assignment]
        if not parsed:
            raise JwksFetchError()
        return MappingProxyType(parsed)

    async def _download_json(self, url: str) -> object:
        _validated_host(url, self._allowed)
        body = bytearray()
        headers = {"Accept-Encoding": "identity"}
        client_cm = pinned_client(timeout=self._timeout)
        async with client_cm as client, client.stream("GET", url, headers=headers) as response:
            if response.status_code != 200:  # redirects (3xx) are errors, never followed
                raise JwksFetchError()
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > self._max_bytes:
                raise JwksFetchError()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > self._max_bytes:
                    raise JwksFetchError()
        try:
            return json.loads(bytes(body))
        except ValueError:
            raise JwksFetchError() from None
