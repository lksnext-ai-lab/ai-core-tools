"""Materialize the files a remote A2A agent returned into the turn's workspace ``output/`` folder.

Plan.md AD-12 / FR-19. Everything that comes from the remote is untrusted: URLs are fetched only through
``ssrf_guard`` (every hop re-validated), ``data:`` URLs are size-capped before decoding, credentials are sent
only to the connection's own origin, and file names never reach the logs.

Filesystem requirement: files are written with ``utils.workspace_files.write_new_file``, which needs a
filesystem that supports hard links (``os.link``) for atomic, never-overwrite delivery. Where hard links are
unsupported a fallback creates the file with ``O_EXCL|O_NOFOLLOW`` (still no overwrite). The errno *name*
(never a file name) is logged once per turn for the link fallback and once per turn for a write error.
"""

from __future__ import annotations

import asyncio
import binascii
import contextlib
import errno
import itertools
import mimetypes
import os
import threading
import time
import unicodedata
import urllib.parse
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from services.a2a_client import untrusted_text
from services.a2a_client.card_policy import origin
from services.a2a_client.codes import SkipReason
from services.a2a_client.file_type_policy import (
    ext_for_mime,
    is_dangerous,
    normalize_mime,
)
from services.a2a_client.http import (
    auth_config_is_invalid,
    auth_headers,
    auth_query,
    with_query,
)
from services.a2a_client.types import A2AConnectionSpec, RemoteFilePart
from utils import ssrf_guard
from utils.a2a_client_config import A2AClientConfig
from utils.logger import get_logger
from utils.workspace_files import safe_local_name, write_new_file

logger = get_logger(__name__)

_DISPLAY_NAME_MAX = 100
_FALLBACK_MIME = "application/octet-stream"
_WHITESPACE = b" \t\r\n"

Downloader = Callable[..., Awaitable[Any]]
Writer = Callable[..., str]


class TurnReceiveBudget:
    """File count and byte caps shared by one whole turn (root and sub-agents, parallel calls).

    Counter changes are synchronous (atomic on the event loop, so cleanup can never be cancelled midway).
    ``receive_max_files == 0`` means unlimited; the byte cap is always >= 1.

    Use one budget per event loop (``asyncio.Event`` binds to the loop). A URL download waits until a full
    per-file reservation is free, which effectively serialises downloads once the total cap is the limit;
    this is accepted and bounded by the call deadline.
    """

    def __init__(self, cfg: A2AClientConfig):
        self._max_files = cfg.receive_max_files
        self._max_total = cfg.receive_max_total_bytes
        self._files = 0
        self._bytes = 0
        self._pending = (
            0  # bytes held by reservations whose download has not settled yet
        )
        self._changed = asyncio.Event()
        self._log_lock = threading.Lock()
        self._logged: set[str] = set()

    @property
    def files_in_use(self) -> int:
        return self._files

    @property
    def bytes_in_use(self) -> int:
        return self._bytes

    def reserve_slot(self) -> bool:
        """Claim one file slot; False when the count cap is reached."""
        if self._max_files and self._files >= self._max_files:
            return False
        self._files += 1
        return True

    def release_slot(self) -> None:
        self._files = max(0, self._files - 1)
        self._changed.set()

    def reserve_bytes(self, n: int) -> bool:
        """Claim exactly ``n`` bytes of the total cap, or nothing."""
        if self._bytes + n > self._max_total:
            return False
        self._bytes += n
        return True

    def release_bytes(self, n: int) -> None:
        self._bytes = max(0, self._bytes - n)
        self._changed.set()

    async def reserve_exact(self, n: int, deadline: float) -> bool | None:
        """Claim exactly ``n`` bytes (already-known size), waiting while pending downloads may free space.

        Returns True when claimed (give back with :meth:`release_bytes`), False when it cannot fit and
        nothing is in flight (``total_limit``), or None when the monotonic ``deadline`` passed while waiting.
        """
        while True:
            if self._bytes + n <= self._max_total:
                self._bytes += n
                return True
            if self._pending == 0:
                return False
            if not await self._wait_changed(deadline):
                return None

    async def _wait_changed(self, deadline: float) -> bool:
        """Wait for a release/settle; False when the deadline has passed."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        self._changed.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), remaining)
        return True

    async def reserve_up_to(self, n: int, deadline: float) -> int | None:
        """Claim ``n`` bytes for a download of unknown size, to be settled with :meth:`settle` or :meth:`abort`.

        When less than ``n`` is free but other downloads hold reservations, waits (until the monotonic
        ``deadline``) for them to settle instead of failing, then retries. Returns the bytes granted (0 only
        when nothing is free and nothing is in flight), or None when the deadline passed while waiting.
        """
        while True:
            free = self._max_total - self._bytes
            if free >= n or self._pending == 0:
                granted = max(0, min(n, free))
                self._bytes += granted
                self._pending += granted
                return granted
            if not await self._wait_changed(deadline):
                return None

    def settle(self, granted: int, actual: int) -> None:
        """A reservation from :meth:`reserve_up_to` ended in ``actual`` bytes: return the difference."""
        self._pending = max(0, self._pending - granted)
        self._bytes = max(0, self._bytes - (granted - actual))
        self._changed.set()

    def abort(self, granted: int) -> None:
        """A reservation from :meth:`reserve_up_to` failed: return all of it."""
        self.settle(granted, 0)

    def claim_log(self, kind: str) -> bool:
        """True exactly once per turn and ``kind``: the caller may log one such event (thread-safe)."""
        with self._log_lock:
            if kind in self._logged:
                return False
            self._logged.add(kind)
            return True


@dataclass
class MaterializeReport:
    """``saved``: (local name, mime, size). ``skipped``: (sanitized display name, reason)."""

    saved: list[tuple[str, str, int]] = field(default_factory=list)
    skipped: list[tuple[str, SkipReason]] = field(default_factory=list)


class _Skip(Exception):
    def __init__(self, reason: SkipReason):
        self.reason = reason


@dataclass
class _Acquired:
    data: bytes
    # (mime, filename) pairs describing the file (declared, data: URL header, response); each is type-checked.
    pairs: list[tuple[str | None, str | None]]
    media: str | None
    name: str | None


@dataclass
class _Held:
    """What a part holds in the budget; ``kept`` once the file is on disk (nothing is given back then)."""

    bytes: int = 0
    kept: bool = False


def _credentials_allowed(url: str, spec: A2AConnectionSpec) -> bool:
    """Credentials go only to the connection's own origin, and to the user-entered card origin when the
    connection sends them on card fetches. Anything ambiguous to parse fails closed."""
    if "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return False
    try:
        if "@" in urllib.parse.urlsplit(url).netloc:
            return False
    except ValueError:
        return False
    target = origin(url)
    if not target:
        return False
    trusted = {origin(spec.rpc_url)}
    if spec.auth.apply_to_card_fetch and spec.card_url:
        trusted.add(origin(spec.card_url))
    trusted.discard("")
    return target in trusted


def _decode_data_url(url: str, max_decoded: int) -> tuple[bytes, str | None]:
    """Decode a base64 ``data:`` URL, refusing before decoding when it could exceed ``max_decoded`` bytes."""
    header, sep, payload = url[5:].partition(",")
    if not sep:
        raise _Skip(SkipReason.DOWNLOAD_FAILED)
    params = [p.strip() for p in header.split(";")]
    if "base64" not in (p.lower() for p in params[1:]):
        raise _Skip(SkipReason.UNSUPPORTED_SCHEME)
    limit = (max_decoded + 2) // 3 * 4 + 4
    if (
        len(payload) > limit * 1.05 + 4
    ):  # loose: the strict check follows the whitespace strip
        raise _Skip(SkipReason.TOO_LARGE)
    try:
        raw = payload.encode("ascii").translate(None, _WHITESPACE)
        if len(raw) > limit:
            raise _Skip(SkipReason.TOO_LARGE)
        if b"%" in raw:
            raise ValueError
        data = binascii.a2b_base64(raw + b"=" * (-len(raw) % 4), strict_mode=True)
    except (binascii.Error, ValueError):
        raise _Skip(SkipReason.DOWNLOAD_FAILED) from None
    return data, params[0].lower() or None


def _local_name(name: str | None) -> str | None:
    """Safe base name from a remote file name, or None (control/format/private characters are never kept)."""
    text = unicodedata.normalize("NFC", name or "")
    if untrusted_text.has_unsafe_name_chars(text):
        return None
    return safe_local_name(text)


class IncomingFileMaterializer:
    """Saves remote file parts into ``<working_dir>/output`` and reports what was saved or skipped.

    ``downloader`` (default ``ssrf_guard.fetch_bytes``) and ``writer`` (default ``write_new_file``) are
    injectable so tests need no network or special filesystem.
    """

    def __init__(
        self,
        cfg: A2AClientConfig,
        downloader: Downloader | None = None,
        writer: Writer | None = None,
    ):
        self._cfg = cfg
        self._download = downloader or ssrf_guard.fetch_bytes
        self._write = writer or write_new_file

    async def materialize(
        self,
        parts: list[RemoteFilePart] | tuple[RemoteFilePart, ...],
        *,
        working_dir: str | None,
        spec: A2AConnectionSpec,
        tool_name: str,
        budget: TurnReceiveBudget,
        deadline: float,
    ) -> MaterializeReport:
        """Process ``parts`` in order; each is independent.

        Args:
            working_dir: Turn workspace; None skips every file as ``no_workspace``.
            deadline: Absolute ``time.monotonic()`` instant for the whole call; later parts become ``time_budget``.
        """
        report = MaterializeReport()
        counter = itertools.count(1)
        for part in parts:
            display = untrusted_text.sanitize_name(
                part.name or "file", _DISPLAY_NAME_MAX
            )
            try:
                report.saved.append(
                    await self._one(
                        part, working_dir, spec, tool_name, budget, deadline, counter
                    )
                )
            except _Skip as skip:
                report.skipped.append((display, skip.reason))
            except Exception as exc:  # noqa: BLE001  never fail the call; the class name is the whole log payload
                logger.warning("A2A incoming file failed: %s", type(exc).__name__)
                report.skipped.append((display, SkipReason.DOWNLOAD_FAILED))
        return report

    async def _one(
        self,
        part: RemoteFilePart,
        working_dir: str | None,
        spec: A2AConnectionSpec,
        tool_name: str,
        budget: TurnReceiveBudget,
        deadline: float,
        counter: Iterator[int],
    ) -> tuple[str, str, int]:
        if not working_dir:
            raise _Skip(SkipReason.NO_WORKSPACE)
        if deadline - time.monotonic() <= 0:
            raise _Skip(SkipReason.TIME_BUDGET)
        if is_dangerous(part.media_type, part.name):
            raise _Skip(SkipReason.UNSUPPORTED_TYPE)
        url = part.url
        is_data = bool(url) and url.lower().startswith("data:")
        if part.raw is None:
            if not url:
                raise _Skip(SkipReason.DOWNLOAD_FAILED)
            if not is_data:
                res = self._cfg.ssrf_policy.check_url(url)
                if res is not None:
                    raise _Skip(
                        SkipReason.UNSUPPORTED_SCHEME
                        if res.reason == "scheme"
                        else SkipReason.BLOCKED_DESTINATION
                    )
        if not budget.reserve_slot():
            raise _Skip(SkipReason.TOO_MANY)
        held = _Held()
        try:
            if part.raw is not None or is_data:
                acq = await self._acquire_inline(part, budget, deadline, held)
            else:
                acq = await self._acquire_remote(part, spec, budget, deadline, held)
            if any(is_dangerous(m, n) for m, n in acq.pairs):
                raise _Skip(SkipReason.UNSUPPORTED_TYPE)
            local = _local_name(acq.name)
            mime = (
                normalize_mime(acq.media)
                or (mimetypes.guess_type(local)[0] if local else None)
                or _FALLBACK_MIME
            )
            if local is None:
                local = f"a2a_{tool_name}_{next(counter)}{ext_for_mime(mime)}"
            if is_dangerous(mime, local):
                raise _Skip(SkipReason.UNSUPPORTED_TYPE)
            if deadline - time.monotonic() <= 0:
                raise _Skip(SkipReason.TIME_BUDGET)
            final = await self._save(working_dir, local, acq.data, budget, held)
            return final, mime, len(acq.data)
        except BaseException:
            if not held.kept:
                budget.release_slot()
                budget.release_bytes(held.bytes)
            raise

    async def _acquire_inline(
        self,
        part: RemoteFilePart,
        budget: TurnReceiveBudget,
        deadline: float,
        held: _Held,
    ) -> _Acquired:
        cap = self._cfg.receive_max_file_bytes
        pairs: list[tuple[str | None, str | None]] = [(part.media_type, part.name)]
        media = part.media_type
        if part.raw is not None:
            data = part.raw
            if len(data) > cap:
                raise _Skip(SkipReason.TOO_LARGE)
        else:
            data, data_mime = await asyncio.to_thread(
                _decode_data_url, part.url or "", cap
            )
            pairs.append((data_mime, None))
            media = media or data_mime
        if len(data) > cap:
            raise _Skip(SkipReason.TOO_LARGE)
        reserved = await budget.reserve_exact(len(data), deadline)
        if reserved is None:
            raise _Skip(SkipReason.TIME_BUDGET)
        if not reserved:
            raise _Skip(SkipReason.TOTAL_LIMIT)
        held.bytes = len(data)
        return _Acquired(data, pairs, media, part.name)

    async def _acquire_remote(
        self,
        part: RemoteFilePart,
        spec: A2AConnectionSpec,
        budget: TurnReceiveBudget,
        deadline: float,
        held: _Held,
    ) -> _Acquired:
        cap = self._cfg.receive_max_file_bytes
        granted = await budget.reserve_up_to(cap, deadline)
        if granted is None:
            raise _Skip(SkipReason.TIME_BUDGET)
        if granted <= 0:
            raise _Skip(SkipReason.TOTAL_LIMIT)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Skip(SkipReason.TIME_BUDGET)
            url = part.url or ""
            headers: dict[str, str] | None = None
            if _credentials_allowed(url, spec) and not auth_config_is_invalid(
                spec.auth
            ):
                headers = auth_headers(spec.auth) or None
                query = auth_query(spec.auth)
                if query:
                    url = with_query(url, query)
            try:
                fetched = await self._download(
                    url,
                    max_bytes=granted,
                    timeout_s=remaining,
                    policy=self._cfg.ssrf_policy,
                    headers=headers,
                )
            except ssrf_guard.SsrfBlockedError:
                raise _Skip(SkipReason.BLOCKED_DESTINATION) from None
            except ssrf_guard.FetchTooLargeError:
                raise _Skip(
                    SkipReason.TOO_LARGE if granted >= cap else SkipReason.TOTAL_LIMIT
                ) from None
            except ssrf_guard.FetchTimeoutError:
                raise _Skip(SkipReason.TIME_BUDGET) from None
            except ssrf_guard.FetchError as exc:
                # Never str(exc): it may hold the URL (and a query-string API key).
                logger.warning(
                    "A2A incoming file download failed: %s", type(exc).__name__
                )
                raise _Skip(SkipReason.DOWNLOAD_FAILED) from None
        except BaseException:
            budget.abort(granted)
            raise
        if (
            len(fetched.content) > granted
        ):  # a downloader must honour max_bytes; never overshoot the budget
            budget.abort(granted)
            raise _Skip(
                SkipReason.TOO_LARGE if granted >= cap else SkipReason.TOTAL_LIMIT
            )
        budget.settle(granted, len(fetched.content))
        held.bytes = len(fetched.content)
        return _Acquired(
            fetched.content,
            [(part.media_type, part.name), (fetched.media_type, fetched.filename)],
            part.media_type or fetched.media_type,
            part.name or fetched.filename,
        )

    async def _save(
        self,
        working_dir: str,
        local: str,
        data: bytes,
        budget: TurnReceiveBudget,
        held: _Held,
    ) -> str:
        out_dir = os.path.join(working_dir, "output")

        def on_fallback(errno_name: str) -> None:
            if budget.claim_log("link_fallback"):
                logger.warning(
                    "A2A incoming file: hard links unsupported, direct write used (%s)",
                    errno_name,
                )

        def write() -> str:
            os.makedirs(out_dir, exist_ok=True)
            return self._write(out_dir, local, data, on_link_fallback=on_fallback)

        task = asyncio.ensure_future(asyncio.to_thread(write))
        try:
            final = await asyncio.shield(task)
        except asyncio.CancelledError:
            # The worker thread cannot be interrupted: wait for it, and keep what it wrote accounted for.
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue  # a further cancel must not abandon the wait (and drop ``kept``)
            if not task.cancelled() and task.exception() is None:
                held.kept = True
            raise
        except OSError as exc:
            if budget.claim_log("write_error"):
                logger.warning(
                    "A2A incoming file write failed (%s)",
                    errno.errorcode.get(exc.errno or 0, "UNKNOWN"),
                )
            raise _Skip(SkipReason.WRITE_FAILED) from None
        held.kept = True
        return final
