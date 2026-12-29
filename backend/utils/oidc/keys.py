"""Discovery document and signing keys of one IdP (FR-5, FR-7, NFR-2)."""

import asyncio
import json
import ssl
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx2
from joserfc.jwk import ECKey, RSAKey

from utils.log_redaction import install_httpx_url_redaction
from utils.log_safety import sanitize_for_log
from utils.logger import get_logger
from utils.oidc.errors import (
    OIDCConfigurationError,
    ProviderUnavailableError,
    RejectionReason,
    TokenRejectedError,
)
from utils.oidc.settings import OIDCSettings, require_secure_url

logger = get_logger(__name__)
# httpx2 logs each URL with its query, which may hold a secret.
install_httpx_url_redaction()

HTTP_TIMEOUT_SECONDS = 5.0
MIN_REFRESH_INTERVAL_SECONDS = 60
REFRESH_INTERVAL_SECONDS = 3600
RETRY_INTERVAL_SECONDS = 30
MAX_KEY_AGE_SECONDS = 86400
MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_KEYS = 100
MIN_RSA_KEY_BITS = 2048  # RFC 7518, section 3.3

SigningKey = RSAKey | ECKey
_KEY_TYPES: dict[str, type[RSAKey] | type[ECKey]] = {"RSA": RSAKey, "EC": ECKey}


class _LoadError(Exception):
    """A document cannot be used. The message is safe to log."""


class _WrongDiscoveryError(_LoadError):
    """The discovery document is readable but must not be trusted."""


class SigningKeyStore:
    """Fetches and caches the signing keys. Concurrent callers share one refresh."""

    def __init__(
        self,
        settings: OIDCSettings,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        http_timeout_seconds: float = HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._http_timeout = http_timeout_seconds
        # No compression: a small compressed body could expand past the size limit.
        self._client = httpx2.AsyncClient(
            transport=transport,
            timeout=http_timeout_seconds,
            follow_redirects=False,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        )
        self._keys: tuple[SigningKey, ...] = ()
        self._loaded_at = 0.0
        self._load_failed = asyncio.Event()
        self._last_request_refresh: float | None = None
        self._refresh_task: asyncio.Task[bool] | None = None
        self._periodic_task: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> None:
        """Start loading the keys and keep them fresh in the background.

        Does not wait for the IdP, so a slow one does not delay startup. Early requests join the first load.
        """
        if self._closed or self._periodic_task:
            return
        if self._running_refresh() is None:
            self._start_refresh()
        self._periodic_task = asyncio.create_task(self._refresh_periodically())

    async def get_key(self, key_id: str | None, issued_at: float | None = None) -> SigningKey:
        """Return the key, refreshing at most once per minute if it is unknown.

        Args:
            key_id: ``kid`` of the token header. ``None`` works only if there is exactly one key.
            issued_at: ``iat`` of the token, still unverified. It only decides between the two errors.

        Raises:
            TokenRejectedError: The key does not exist.
            ProviderUnavailableError: The keys cannot be obtained, or the token is newer than the loaded
                keys and no refresh is allowed yet, so its key may be a new one.
        """
        if self._usable():
            key = self._find(key_id)
            if key is not None:
                return key
            if key_id is None:
                raise TokenRejectedError(RejectionReason.UNKNOWN_KEY)

        up_to_date = await self._refresh_for_request()

        if self._usable():
            key = self._find(key_id)
            if key is not None:
                return key
            known = up_to_date or not self._newer_than_keys(issued_at)
            if known and not self._load_failed.is_set() and not self._closed:
                raise TokenRejectedError(RejectionReason.UNKNOWN_KEY)
        raise ProviderUnavailableError()

    async def get_replacement(self, key_id: str | None, refused: SigningKey) -> SigningKey | None:
        """Look for a new key published under the same ID, after ``refused`` could not verify a token.

        Shares the once per minute limit of ``get_key``. If that limit or an outage prevents the refresh, the
        token is refused: a 503 for every wrong signature would hide real refusals.

        Returns:
            The new key, or None if there is none.
        """
        if self._find(key_id) is refused:
            await self._refresh_for_request()
        key = self._find(key_id) if self._usable() else None
        return key if key is not None and key.thumbprint() != refused.thumbprint() else None

    async def refresh(self) -> bool:
        """Load the discovery document, check its ``issuer`` and download the keys.

        Joins the refresh in progress, if there is one. It does not count for the once per minute limit.

        Returns:
            True if the keys were replaced. Failures are logged, not raised.
        """
        task = self._running_refresh()
        if task is None:
            if self._closed:
                return False
            task = self._start_refresh()
        await asyncio.wait({task})
        return not task.cancelled() and task.result()

    async def aclose(self) -> None:
        """Cancel the background work and close the HTTP client. Safe to call more than once."""
        self._closed = True
        tasks = [task for task in (self._periodic_task, self._refresh_task) if task is not None]
        for task in tasks:
            task.cancel()
        try:
            if tasks:
                await asyncio.wait(tasks)
        finally:
            await self._client.aclose()

    def _usable(self) -> bool:
        return bool(self._keys) and self._clock() - self._loaded_at < MAX_KEY_AGE_SECONDS

    def _find(self, key_id: str | None) -> SigningKey | None:
        if key_id is None:
            return self._keys[0] if len(self._keys) == 1 else None
        return next((key for key in self._keys if key.kid == key_id), None)

    def _newer_than_keys(self, issued_at: float | None) -> bool:
        """Whether a token was issued after the last successful load began, within the clock tolerance."""
        if issued_at is None:
            return False
        loaded_at = time.time() - (self._clock() - self._loaded_at)
        return issued_at > loaded_at - self._settings.leeway_seconds

    async def _refresh_for_request(self) -> bool:
        """Join the refresh in progress, or start one if the limit allows it.

        Returns:
            True if a whole refresh ran for this request. One that it joined may have read the keys earlier.
        """
        task = self._running_refresh()
        started = task is None and self._request_refresh_allowed()
        if started:
            self._last_request_refresh = self._clock()
            task = self._start_refresh()
        if task is not None:
            # wait() never cancels the shared task, even if this caller is cancelled.
            await asyncio.wait({task})
        return started

    def _request_refresh_allowed(self) -> bool:
        if self._closed:
            return False
        last = self._last_request_refresh
        return last is None or self._clock() - last >= MIN_REFRESH_INTERVAL_SECONDS

    def _running_refresh(self) -> asyncio.Task[bool] | None:
        task = self._refresh_task
        return task if task is not None and not task.done() else None

    def _start_refresh(self) -> asyncio.Task[bool]:
        self._refresh_task = asyncio.create_task(self._load())
        return self._refresh_task

    async def _refresh_periodically(self) -> None:
        while True:
            try:
                async with asyncio.timeout(REFRESH_INTERVAL_SECONDS):
                    # Set by any failed refresh, also one that a request started.
                    await self._load_failed.wait()
            except TimeoutError:
                pass
            else:
                await asyncio.sleep(RETRY_INTERVAL_SECONDS)
            await self.refresh()

    async def _load(self) -> bool:
        """Body of the shared task. Returns success and only raises if it is cancelled."""
        url = self._settings.discovery_url
        started_at = self._clock()
        try:
            jwks_uri = self._check_discovery(await self._get_json(url))
            url = jwks_uri
            # Not in a thread: a full thread pool would block every refresh. MAX_KEYS keeps it short.
            keys = _import_keys(await self._get_json(url))
        except _WrongDiscoveryError as error:
            logger.error("OIDC discovery document at %s is refused: %s", safe_url(url), error)
        except Exception as error:  # any failure keeps the previous keys
            # Only our own messages are logged: library messages may repeat the URL or the content.
            reason = str(error) if isinstance(error, _LoadError) else _describe(error)
            logger.warning("Could not load %s: %s", safe_url(url), reason)
        else:
            if not self._keys or self._load_failed.is_set():
                logger.info("Loaded %d OIDC signing keys", len(keys))
            self._keys, self._loaded_at = keys, started_at
            self._load_failed.clear()
            return True
        self._load_failed.set()
        return False

    def _check_discovery(self, document: dict[str, Any]) -> str:
        """Check the issuer and return ``jwks_uri``."""
        expected = self._settings.issuer
        issuer = document.get("issuer")
        if issuer != expected:
            message = f"its issuer is '{safe_url(issuer)}', expected '{safe_url(expected)}'"
            if isinstance(issuer, str) and issuer.rstrip("/") == expected.rstrip("/"):
                message += ". They differ only in the trailing slash"
            raise _WrongDiscoveryError(message)
        jwks_uri = document.get("jwks_uri")
        if not isinstance(jwks_uri, str):
            raise _WrongDiscoveryError("it has no jwks_uri")
        try:
            require_secure_url(jwks_uri, "jwks_uri", allow_insecure_http=self._settings.allow_insecure_http)
        except OIDCConfigurationError as error:
            raise _WrongDiscoveryError(str(error)) from None
        return jwks_uri

    async def _get_json(self, url: str) -> dict[str, Any]:
        """GET a JSON object, limited in total time and in size."""
        target = httpx2.URL(url)
        auth = None
        if target.userinfo:
            # Sent apart from the URL, so that httpx2's own request log does not show them.
            auth = (target.username, target.password)
            target = target.copy_with(userinfo=b"")
        body = bytearray()
        # The httpx2 timeouts are per phase. This one limits the whole request.
        async with asyncio.timeout(self._http_timeout):
            async with self._client.stream("GET", target, auth=auth) as response:
                if response.status_code != 200:
                    raise _LoadError(f"HTTP status {response.status_code}")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise _LoadError("the response is compressed")
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_DOCUMENT_BYTES:
                        raise _LoadError(f"the response is larger than {MAX_DOCUMENT_BYTES} bytes")
        document = json.loads(body)
        if not isinstance(document, dict):
            raise _LoadError("the response is not a JSON object")
        return document


def _import_keys(document: dict[str, Any]) -> tuple[SigningKey, ...]:
    """Import the RSA and EC signing keys one by one, so that one bad key does not discard the others."""
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise _LoadError("the key document has no 'keys' list")
    if len(entries) > MAX_KEYS:
        raise _LoadError(f"the key document has more than {MAX_KEYS} keys")
    keys: list[SigningKey] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("use") == "enc":
            continue
        try:
            key = _KEY_TYPES[entry["kty"]].import_key(entry)
        except Exception:  # other key type, or a key that joserfc refuses
            continue
        if isinstance(key, RSAKey) and key.public_key.key_size < MIN_RSA_KEY_BITS:
            logger.warning("Ignored an OIDC signing key: RSA with fewer than %d bits", MIN_RSA_KEY_BITS)
            continue
        keys.append(key)
    if not keys:
        raise _LoadError("the key document has no usable signing key")
    return tuple(keys)


def _describe(error: Exception) -> str:
    """Class name of an error, and whether an untrusted certificate caused it."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return f"{type(error).__name__}, the server certificate is not trusted"
        cause = cause.__cause__ or cause.__context__
    return type(error).__name__


def safe_url(value: Any) -> str:
    """A URL for a log line: without credentials, query or fragment."""
    if not isinstance(value, str):
        return "<not a string>"
    try:
        parts = urlsplit(value)
    except ValueError:
        return "<invalid URL>"
    host = parts.netloc.rpartition("@")[2]
    return sanitize_for_log(urlunsplit((parts.scheme, host, parts.path, "", "")))
