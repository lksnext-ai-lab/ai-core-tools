"""Bounded delivery of the files a sandbox produced into the turn's local output folder.

Runs in a worker thread (provider SDK calls are blocking and ``read_file`` loads whole files into memory) with:

* per-turn limits: max files, max bytes per file, max total bytes (``SANDBOX_PULL_*`` settings, 0 = no limit);
  sizes come from one ``stat`` call in the sandbox (``SandboxProvider.file_sizes``); a file whose size is unknown
  is read and dropped when it turns out to be over the limit;
* an overall time budget and a small process-wide limiter (``SANDBOX_PULL_MAX_CONCURRENT`` threads);
* safe local names: only the base name is used, never absolute / hidden / control-character names, sandbox
  symlinks are skipped, two remote files with the same base name never overwrite each other, files are written to
  a temp name and moved into place, and a destination that is a symlink is replaced, never followed.

A slow, failing or oversized pull never fails the turn: the caller keeps the answer and just gets a content-free
outcome (counts only). No file name or provider error text is ever logged on a Chat turn.

:func:`fetch_output_file` copies one of those files in the middle of a turn, into a directory of the caller's
choosing, under the same limits, slots, lease and bounded read. It has its own per-turn counter
(:class:`FetchBudget`), so it never uses up the turn-end delivery.
"""
from __future__ import annotations

import asyncio
import itertools
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum
from typing import Any, Callable, Optional

import config as settings
from tools.sandbox.chat_guard import pull_guard, redacted_logs
from tools.sandbox.provider import SandboxExpiredError
from utils.workspace_files import safe_local_name, unique_name  # noqa: F401  (re-exported)
from utils.logger import get_logger

logger = get_logger(__name__)

_MAX_STAT_PATHS = 200
_MAX_LIST_RESULTS = 5000  # entries of ``list_files`` ever looked at (a sandbox can create millions)
SLOT_WAIT_S = 5.0  # how long a delivery waits for a free slot before skipping (within its time budget)

_pool_lock = threading.Lock()
_pool: ThreadPoolExecutor | None = None
_slots: threading.BoundedSemaphore | None = None
_workers = 0


def _executor() -> tuple[ThreadPoolExecutor, threading.BoundedSemaphore]:
    """The pull pool and its slot semaphore (a job only starts with a slot in hand, never queued in the pool)."""
    global _pool, _slots, _workers
    with _pool_lock:
        if _pool is None:
            _workers = max(1, int(getattr(settings, "SANDBOX_PULL_MAX_CONCURRENT", 2)))
            _pool = ThreadPoolExecutor(max_workers=_workers, thread_name_prefix="sandbox_pull")
            _slots = threading.BoundedSemaphore(_workers)
        return _pool, _slots


async def _wait_for_slot(take: Callable[[], bool], wait_s: float) -> bool:
    """Poll ``take`` (a non-blocking slot acquisition) for up to ``wait_s`` without blocking the loop."""
    deadline = time.monotonic() + wait_s
    while not take():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return True


def _take_spare_slot(slots: threading.BoundedSemaphore) -> bool:
    """Take a slot for a fetch only if another one stays free for the turn-end deliveries.

    With ``SANDBOX_PULL_MAX_CONCURRENT=1`` there is no spare one, so a fetch may use the only slot: deliveries wait
    ``SLOT_WAIT_S`` for it, and a turn whose fetch timed out does not fetch again. Polled by the fetch for up to
    ``SLOT_WAIT_S``.
    """
    if not slots.acquire(blocking=False):
        return False
    if _workers == 1:
        return True
    if slots.acquire(blocking=False):
        slots.release()
        return True
    slots.release()
    return False


def _run_in_slot(pool: ThreadPoolExecutor, slots: threading.BoundedSemaphore, job: Callable[[], Any]):
    """Run ``job`` in the pool; the slot already taken is freed when the worker really ends (or never starts)."""

    def run():
        try:
            return job()
        finally:
            slots.release()  # a timed-out job keeps its slot until then

    try:
        future = pool.submit(run)
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda done: slots.release() if done.cancelled() else None)
    return asyncio.wrap_future(future)


@dataclass(frozen=True)
class PullLimits:
    max_files: int
    max_file_bytes: int
    max_total_bytes: int
    time_budget_s: float

    @classmethod
    def from_settings(cls) -> "PullLimits":
        return cls(
            max_files=max(0, int(getattr(settings, "SANDBOX_PULL_MAX_FILES", 20))),
            max_file_bytes=max(0, int(getattr(settings, "SANDBOX_PULL_MAX_FILE_BYTES", 50 * 1024 * 1024))),
            max_total_bytes=max(0, int(getattr(settings, "SANDBOX_PULL_MAX_TOTAL_BYTES", 100 * 1024 * 1024))),
            time_budget_s=max(0.0, float(getattr(settings, "SANDBOX_PULL_TIME_BUDGET_S", 20.0))),  # 0 = no budget
        )


def _slot_wait_s(limits: PullLimits) -> float:
    return min(SLOT_WAIT_S, limits.time_budget_s or SLOT_WAIT_S)


def _remaining_budget(limits: PullLimits, started: float) -> PullLimits:
    """The wait for a slot is part of the time budget (0 stays "no budget")."""
    if not limits.time_budget_s:
        return limits
    return replace(limits, time_budget_s=max(0.1, limits.time_budget_s - (time.monotonic() - started)))


@dataclass
class PullOutcome:
    """Counts only. ``incomplete`` = a timeout or an error stopped the pull (files may be missing)."""

    pulled: int = 0
    skipped: int = 0
    incomplete: bool = False
    refused: bool = False  # the provider cannot bound a read: nothing was pulled from it

    @property
    def undelivered(self) -> int:
        """What to tell the user: skipped files, or 1 when the pull itself failed / ran out of time."""
        return self.skipped if self.skipped else (1 if self.incomplete else 0)


def _write_into(output_dir: str, name: str, data: bytes, cancel: threading.Event) -> bool:
    """Temp file then ``os.replace`` (replaces a symlink at the destination instead of following it)."""
    root = os.path.realpath(output_dir)
    dest = os.path.join(root, name)  # ``name`` is a safe base name: the parent is ``root``; the leaf is never resolved
    tmp = os.path.join(root, f".pull-{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        if cancel.is_set():  # the budget ran out while writing: the answer is already final
            return False
        os.replace(tmp, dest)
        return True
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _blocking_pull(
    provider: Any,
    handle: Any,
    *,
    is_output_file: Callable[[str], bool],
    to_relative: Callable[[str], str],
    pre_existing: set,
    output_dir: str,
    limits: PullLimits,
    lease: Callable[[], Any],
    cancel: threading.Event,
    chat: bool,
    log_key: str,
) -> PullOutcome:
    outcome = PullOutcome()
    deadline = time.monotonic() + limits.time_budget_s if limits.time_budget_s else None
    with redacted_logs(chat), pull_guard(cancel, deadline):
        try:
            with lease():
                remote_files = list(itertools.islice(provider.list_files(handle), _MAX_LIST_RESULTS))
                candidates: list[tuple[str, str]] = []
                for remote_path in remote_files:
                    if not is_output_file(remote_path):
                        continue
                    rel = to_relative(remote_path)
                    if rel in pre_existing:
                        continue
                    if safe_local_name(rel) is None:
                        outcome.skipped += 1
                        continue
                    candidates.append((remote_path, rel))

                sizes: dict = {}
                if candidates:
                    try:
                        found = provider.file_sizes(handle, [rel for _, rel in candidates[:_MAX_STAT_PATHS]])
                        sizes = found if isinstance(found, dict) else {}
                    except Exception as exc:  # noqa: BLE001
                        _log(chat, "sandbox pull: size lookup failed (%s) key=%s", exc, log_key)

                used: set = set()
                total = 0
                for index, (remote_path, rel) in enumerate(candidates):
                    if cancel.is_set():
                        outcome.incomplete = True
                        break
                    if limits.max_files and outcome.pulled >= limits.max_files:
                        outcome.skipped += 1
                        continue
                    # ``sizes`` come from a shell INSIDE the sandbox (forgeable): a pre-filter that saves a read,
                    # never what bounds memory. The read itself is always bounded.
                    size = sizes.get(rel)
                    if size == -1:  # reported as not a regular file (symlink, ...)
                        outcome.skipped += 1
                        continue
                    if size is not None and (
                        (limits.max_file_bytes and size > limits.max_file_bytes)
                        or (limits.max_total_bytes and total + size > limits.max_total_bytes)
                    ):
                        outcome.skipped += 1
                        continue
                    if limits.max_total_bytes and total >= limits.max_total_bytes:
                        outcome.skipped += 1
                        continue
                    caps = [c for c in (
                        limits.max_file_bytes,
                        (limits.max_total_bytes - total) if limits.max_total_bytes else 0,
                    ) if c]
                    cap = min(caps) if caps else None
                    try:
                        if cap is None:  # an administrator turned every size cap off
                            data = provider.read_file(handle, rel)
                        else:
                            data = provider.read_file_limited(handle, rel, cap)
                    except NotImplementedError:
                        # This provider cannot bound a read: refuse rather than load whole files.
                        outcome.skipped += len(candidates) - index
                        outcome.refused = True
                        break
                    except Exception as exc:  # noqa: BLE001
                        _log(chat, "sandbox pull: read failed (%s) key=%s", exc, log_key)
                        outcome.incomplete = True
                        continue
                    if not isinstance(data, (bytes, bytearray)):
                        outcome.incomplete = True
                        continue
                    if cap is not None and len(data) > cap:
                        outcome.skipped += 1  # more than the cap (or the file grew): dropped, never stored
                        continue
                    name = unique_name(safe_local_name(rel), used)
                    if _write_into(output_dir, name, data, cancel):
                        total += len(data)
                        outcome.pulled += 1
                    else:
                        outcome.skipped += 1
        except Exception as exc:  # noqa: BLE001
            _log(chat, "sandbox pull failed (%s) key=%s", exc, log_key)
            outcome.incomplete = True
    return outcome


def _log(chat: bool, message: str, exc: BaseException, key: str) -> None:
    if chat:
        logger.warning(message, type(exc).__name__, key)  # class name + session key only
    else:
        logger.warning(message + " detail=%s", type(exc).__name__, key, exc)


async def pull_outputs(
    provider: Any,
    handle: Any,
    *,
    is_output_file: Callable[[str], bool],
    to_relative: Callable[[str], str],
    pre_existing: set,
    output_dir: str,
    lease: Callable[[], Any],
    chat: bool,
    log_key: str,
    limits: PullLimits | None = None,
) -> PullOutcome:
    """Run the pull in a worker thread under the overall time budget; never raises (except cancellation)."""
    limits = limits or PullLimits.from_settings()
    cancel = threading.Event()
    pool, slots = _executor()
    started = time.monotonic()
    if not await _wait_for_slot(lambda: slots.acquire(blocking=False), _slot_wait_s(limits)):
        # Every pull slot stayed busy (hung or slow pulls of other turns).
        logger.warning("sandbox pull skipped: all pull slots busy key=%s", log_key)
        return PullOutcome(incomplete=True)
    limits = _remaining_budget(limits, started)

    def job() -> PullOutcome:
        return _blocking_pull(
            provider, handle, is_output_file=is_output_file, to_relative=to_relative, pre_existing=pre_existing,
            output_dir=output_dir, limits=limits, lease=lease, cancel=cancel, chat=chat, log_key=log_key,
        )

    future = _run_in_slot(pool, slots, job)
    try:
        return await asyncio.wait_for(future, timeout=limits.time_budget_s or None)
    except asyncio.TimeoutError:
        cancel.set()
        logger.warning("sandbox pull exceeded %ss; files skipped key=%s", limits.time_budget_s, log_key)
        return PullOutcome(incomplete=True)
    except Exception as exc:  # noqa: BLE001
        cancel.set()
        _log(chat, "sandbox pull failed (%s) key=%s", exc, log_key)
        return PullOutcome(incomplete=True)


class FetchStatus(str, Enum):
    """Outcome of a fetch, and what the caller may do with the local copy of a generated file.

    * ``FETCHED``: use the fetched copy.
    * ``LOCAL``: no remote sandbox (shared disk): the local output files are the current ones.
    * ``NOT_FOUND``: the sandbox was checked and has no such file: a local copy may be used, saying it is the last
      delivered version.
    * ``GONE``: the sandbox of earlier turns is no longer here: same as ``NOT_FOUND``.
    * ``OVER_LIMIT`` / ``FAILED``: a newer file may exist: refuse generated files.
    """

    FETCHED = "fetched"
    LOCAL = "local"
    NOT_FOUND = "not_found"
    GONE = "gone"
    OVER_LIMIT = "over_limit"
    FAILED = "failed"


class Retry(StrEnum):
    """When asking again for a file that was not given (``OVER_LIMIT``, ``FAILED``) can work."""

    NOW = "now"  # a temporary problem
    NEXT_TURN = "next_turn"  # a limit of this turn, or this turn's sandbox is gone
    NEVER = "never"  # the file, or the provider, does not allow it


@dataclass(frozen=True)
class FetchResult:
    """``path`` and ``size`` only when fetched; ``reason`` is a fixed text, safe to show to the model."""

    status: FetchStatus
    path: Optional[str] = None
    size: int = 0
    reason: str = ""
    retry: Retry = Retry.NOW


@dataclass
class FetchBudget:
    """What one turn has fetched so far (separate from the turn-end pull). Fetches of a turn run one at a time."""

    attempts: int = 0  # fetches that got a slot, successful or not; ``SANDBOX_PULL_MAX_FILES`` per turn
    bytes: int = 0
    timed_out: bool = False  # after one timeout the turn fetches no more: the worker may still hold its slot
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


_OUTPUT_PREFIX = "output/"


def _failed(reason: str, retry: Retry = Retry.NOW) -> FetchResult:
    return FetchResult(FetchStatus.FAILED, reason=reason, retry=retry)


def _turn_limit(reason: str) -> FetchResult:
    return FetchResult(FetchStatus.OVER_LIMIT, reason=reason, retry=Retry.NEXT_TURN)


def _over_size(size: int, limits: PullLimits) -> FetchResult:
    """``size`` is over what can be read now: over a limit for good, or only over what is left for this turn."""
    absolute = [limit for limit in (limits.max_file_bytes, limits.max_total_bytes) if limit]
    if absolute and size > min(absolute):
        return FetchResult(
            FetchStatus.OVER_LIMIT, reason="the file is over the size limit for sandbox files", retry=Retry.NEVER
        )
    return _turn_limit("the size limit for sandbox files fetched in one turn is used up")


def _blocking_fetch(
    provider: Any,
    handle: Any,
    name: str,
    dest_dir: str,
    *,
    is_output_file: Callable[[str], bool],
    to_relative: Callable[[str], str],
    budget: FetchBudget,
    limits: PullLimits,
    lease: Callable[[], Any],
    cancel: threading.Event,
    chat: bool,
    log_key: str,
    earlier_turn: bool,
    replaced: bool,
) -> FetchResult:
    deadline = time.monotonic() + limits.time_budget_s if limits.time_budget_s else None
    with redacted_logs(chat), pull_guard(cancel, deadline):
        try:
            with lease() as leased:
                if leased is False:  # destroyed or evicted since it was looked up
                    return _failed("the sandbox is no longer available", Retry.NEXT_TURN)
                matches = []
                for remote_path in itertools.islice(provider.list_files(handle), _MAX_LIST_RESULTS):
                    if is_output_file(remote_path):
                        rel = to_relative(remote_path)
                        if safe_local_name(rel) == name:
                            matches.append(rel)
                if not matches:
                    # Providers answer [] when listing fails, and the list is cut: ask the sandbox itself.
                    if not provider.output_file_absent(handle, name):
                        return _failed("the sandbox files could not be checked")
                    if replaced:  # the sandbox that had this turn's files expired
                        return _failed("the sandbox expired during this turn", Retry.NEXT_TURN)
                    return FetchResult(FetchStatus.NOT_FOUND)
                rel = _OUTPUT_PREFIX + name  # the top-level file wins over same-named ones in subfolders
                if rel not in matches:
                    if len(matches) > 1:
                        return _failed("several files in output/ have this name", Retry.NEVER)
                    rel = matches[0]

                size = None
                try:
                    found = provider.file_sizes(handle, [rel])
                    size = found.get(rel) if isinstance(found, dict) else None
                except Exception as exc:  # noqa: BLE001
                    _log(chat, "sandbox fetch: size lookup failed (%s) key=%s", exc, log_key)
                if size == -1:  # a symlink or anything else that is not a regular file
                    return _failed("it is not a regular file", Retry.NEVER)

                caps = [limits.max_file_bytes] if limits.max_file_bytes else []
                if limits.max_total_bytes:
                    remaining = limits.max_total_bytes - budget.bytes
                    if remaining <= 0:
                        return _turn_limit("the size limit for sandbox files fetched in one turn is used up")
                    caps.append(remaining)
                cap = min(caps) if caps else None
                # ``size`` comes from inside the sandbox (forgeable): the read itself is always bounded.
                if size is not None and cap is not None and size > cap:
                    return _over_size(size, limits)
                try:
                    data = (provider.read_file(handle, rel) if cap is None
                            else provider.read_file_limited(handle, rel, cap))
                except NotImplementedError:
                    return _failed("this sandbox provider cannot bound a file read", Retry.NEVER)
                if not isinstance(data, (bytes, bytearray)):
                    return _failed("the sandbox returned no file content")
                if cap is not None and len(data) > cap:
                    return _over_size(len(data), limits)
                if not _write_into(dest_dir, name, data, cancel):
                    return _failed("fetching the file took too long", Retry.NEXT_TURN)
                budget.bytes += len(data)
                return FetchResult(FetchStatus.FETCHED, path=os.path.join(os.path.realpath(dest_dir), name),
                                   size=len(data))
        except SandboxExpiredError as exc:
            _log(chat, "sandbox fetch: sandbox expired (%s) key=%s", exc, log_key)
            if earlier_turn:
                return FetchResult(FetchStatus.GONE)
            return _failed("the sandbox expired during this turn", Retry.NEXT_TURN)
        except Exception as exc:  # noqa: BLE001
            _log(chat, "sandbox fetch failed (%s) key=%s", exc, log_key)
            return _failed("the file could not be read from the sandbox")


def plain_output_name(name: str) -> Optional[str]:
    """``name`` or ``output/<name>`` as a plain file name, else None."""
    name = str(name or "")
    if name.startswith(_OUTPUT_PREFIX):
        name = name[len(_OUTPUT_PREFIX):]
    return name if safe_local_name(name) == name else None


async def fetch_output_file(
    provider: Any,
    handle: Any,
    name: str,
    dest_dir: str,
    *,
    is_output_file: Callable[[str], bool],
    to_relative: Callable[[str], str],
    budget: FetchBudget,
    lease: Callable[[], Any],
    chat: bool,
    log_key: str,
    limits: PullLimits | None = None,
    earlier_turn: bool = False,
    replaced: bool = False,
) -> FetchResult:
    """Copy the sandbox file ``output/<name>`` to ``dest_dir/<name>``; never raises (except cancellation).

    ``name`` is a plain file name (``output/<name>`` is accepted too). It also matches a single file of that name
    in a subfolder of ``output/``. Files left by earlier turns are included: the sandbox copy is the current one.
    ``dest_dir`` must exist and be outside the turn's ``output/`` folder, or the file would be delivered twice.
    ``earlier_turn``: ``handle`` is the live sandbox of earlier turns; ``replaced``: this turn's sandbox expired.
    See :class:`FetchStatus` for what the caller may do with each result.
    """
    name = plain_output_name(name)
    if name is None:
        return _failed("not a plain file name", Retry.NEVER)
    limits = limits or PullLimits.from_settings()

    async with budget.lock:  # parallel tool calls of one turn: one counter, one slot at a time
        if budget.timed_out:
            return _failed("an earlier fetch of this turn took too long", Retry.NEXT_TURN)
        if limits.max_files and budget.attempts >= limits.max_files:
            return _turn_limit("too many sandbox files fetched in this turn")
        cancel = threading.Event()
        pool, slots = _executor()
        started = time.monotonic()
        if not await _wait_for_slot(lambda: _take_spare_slot(slots), _slot_wait_s(limits)):
            logger.warning("sandbox fetch skipped: pull slots busy key=%s", log_key)
            return _failed("the sandbox is busy delivering files")
        budget.attempts += 1
        limits = _remaining_budget(limits, started)

        def job() -> FetchResult:
            return _blocking_fetch(
                provider, handle, name, dest_dir, is_output_file=is_output_file, to_relative=to_relative,
                budget=budget, limits=limits, lease=lease, cancel=cancel, chat=chat, log_key=log_key,
                earlier_turn=earlier_turn, replaced=replaced,
            )

        future = _run_in_slot(pool, slots, job)
        try:
            return await asyncio.wait_for(future, timeout=limits.time_budget_s or None)
        except asyncio.TimeoutError:
            cancel.set()
            budget.timed_out = True
            logger.warning("sandbox fetch exceeded %ss key=%s", limits.time_budget_s, log_key)
            return _failed("fetching the file took too long", Retry.NEXT_TURN)
        except asyncio.CancelledError:
            cancel.set()  # the worker must not write into a directory the caller is about to remove
            raise
        except Exception as exc:  # noqa: BLE001
            cancel.set()
            _log(chat, "sandbox fetch failed (%s) key=%s", exc, log_key)
            return _failed("the file could not be read from the sandbox")
