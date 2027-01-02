"""Background sweep that enforces TTL on uploaded files.

Two concerns live here:

- **Ephemeral orphans**: files under ``data/tmp/ephemeral/{session_key}/``
  that the per-request ``finally`` failed to clean up (request crashed,
  worker was killed mid-stream, etc.). These should never be older than
  the duration of a single chat turn; ``TMP_EPHEMERAL_ORPHAN_HOURS``
  (default 1h) is the safety net.

- **Persistent TTL**: files under ``data/tmp/persistent/{session_key}/``
  associated with a memory-enabled conversation. We expire them after
  ``TMP_PERSISTENT_TTL_DAYS`` of inactivity (mtime-based), matching the
  OpenAI Threads convention of "7 days from last activity".

Notification outputs and their metadata are exempt from these sweeps until
their associated deliveries expire, even when the files predate the delivery.

The worker follows the existing ``services.crawl.worker`` pattern:
asyncio task started from ``main.lifespan``, ``asyncio.CancelledError``
for graceful shutdown, no extra dependencies. The actual filesystem
walk is blocking I/O so it runs in a thread (``asyncio.to_thread``) to
keep the event loop free.

**Multi-worker coordination**: uvicorn forks one process per
``UVICORN_WORKERS``, each running its own lifespan. Without coordination
every worker would launch its own sweep loop, all competing to delete
the same files. ``start_file_cleanup_worker()`` therefore acquires a
non-blocking exclusive ``filelock.FileLock`` on
``$TMP_BASE_FOLDER/.cleanup.lock`` (cross-platform: fcntl on POSIX,
msvcrt on Windows). Only the first worker that wins the lock runs the
sweep; others log a notice and return ``None``. The OS releases the lock
automatically on process exit (including SIGKILL) so no manual lockfile
cleanup is needed.

**About the staggered "starting" logs**: with multiple uvicorn workers
each lifespan runs in its own process. The second worker typically
finishes its lifespan ~30 s after the first because the slow steps
(plugin discovery, checkpointer pool initialization) are per-process.
That is normal — only one of those workers will go on to register an
active cleanup sweep; the other will log the "another worker holds the
leader lock" notice.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import List

from filelock import FileLock, Timeout

from utils.logger import get_logger
from utils.clock import utcnow_naive
from utils.repository_files import STAGING_DIRECTORY_NAME

logger = get_logger(__name__)


def _config() -> dict:
    """Read cleanup config lazily so tests can monkey-patch env vars."""
    from utils.config import get_app_config

    return get_app_config()


def _protected_output_paths(tmp_base: str) -> set[str]:
    """Keep notification artifacts, including sidecars, until delivery expiry."""
    from sqlalchemy import or_

    from db.database import SessionLocal
    from models.output_delivery import OutputDelivery
    from models.scheduled_task import ScheduledTaskRun

    with SessionLocal() as db:
        outputs = db.query(ScheduledTaskRun.output_files).filter(
            ScheduledTaskRun.output_deliveries.any(
                (OutputDelivery.status != "cancelled") & or_(
                    OutputDelivery.expires_at.is_(None),
                    OutputDelivery.expires_at > utcnow_naive(),
                )
            )
        ).all()
    file_ids = {str(item["file_id"]) for (files,) in outputs for item in (files or []) if item.get("file_id")}
    if not file_ids:
        return set()
    protected: set[str] = set()
    for tree in ("persistent", "ephemeral"):
        root = os.path.join(tmp_base, tree)
        for directory, subdirectories, filenames in os.walk(root):
            if directory != root:
                # Records are directly in a session's folder. Below it, files have names chosen by users.
                subdirectories.clear()
            for filename in filenames:
                if not filename.endswith(".json") or filename[:-5] not in file_ids:
                    continue
                metadata_path = os.path.join(directory, filename)
                # An unreadable reference must abort the sweep: its backing file
                # may still be needed by a notification.
                with open(metadata_path, encoding="utf-8") as handle:
                    metadata = json.load(handle)
                protected.add(os.path.realpath(metadata_path))
                protected.add(os.path.realpath(os.path.join(directory, filename[:-5] + ".content")))
                if metadata.get("file_path"):
                    protected.add(os.path.realpath(os.path.join(tmp_base, metadata["file_path"])))
                else:
                    # Legacy references can omit file_path and resolve by name.
                    for candidate in filenames:
                        if candidate.startswith(filename[:-5]) or candidate == metadata.get("filename"):
                            protected.add(os.path.realpath(os.path.join(directory, candidate)))
    return protected


def _collect_expired_files(root: str, cutoff: float, name_pattern: re.Pattern | None = None) -> List[str]:
    """Return paths under ``root`` older than ``cutoff``, only reading the date of names matching the pattern."""
    victims: List[str] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            if name_pattern and not name_pattern.fullmatch(filename):
                continue
            full = os.path.join(dirpath, filename)
            try:
                if os.path.getmtime(full) < cutoff:
                    victims.append(full)
            except OSError:
                # File disappeared mid-walk; harmless.
                continue
    return victims


def _remove_files(paths: List[str], label: str) -> int:
    """Best-effort removal; returns count of files actually removed."""
    removed = 0
    for path in paths:
        try:
            os.remove(path)
            removed += 1
        except OSError as exc:
            logger.warning(
                "file_cleanup_worker[%s]: could not remove %s: %s",
                label, path, exc,
            )
    return removed


def _prune_empty_dirs(root: str) -> None:
    """Remove now-empty subdirectories of ``root`` bottom-up."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        if dirnames or filenames:
            continue
        try:
            os.rmdir(dirpath)
        except OSError:
            # Race with a new upload re-creating the directory; skip.
            pass


def _purge_tree_older_than(root: str, ttl_seconds: int, *, label: str, protected_paths: set[str] | None = None) -> int:
    """Walk ``root`` and remove files whose mtime is older than the TTL.

    After per-file removal, empty directories under ``root`` are removed
    too so the tree does not accumulate empty session_key folders.

    Returns the number of files removed.
    """
    if not os.path.isdir(root):
        return 0

    cutoff = time.time() - ttl_seconds
    try:
        protected = protected_paths or set()
        victims = [
            path for path in _collect_expired_files(root, cutoff)
            if os.path.realpath(path) not in protected
        ]
        removed = _remove_files(victims, label)
        _prune_empty_dirs(root)
        return removed
    except Exception as exc:
        logger.error(
            "file_cleanup_worker[%s]: unexpected error during sweep: %s",
            label, exc, exc_info=True,
        )
        return 0


# The temporary file of utils.repository_files.place_new_file: only a killed process leaves one behind.
_STAGED_UPLOAD_NAME = re.compile(r"\.upload-[0-9a-f]{32}\.tmp")
STAGED_UPLOAD_MAX_AGE_SECONDS = 86400


def _remove_stale_staged_uploads(repositories_root: str) -> int:
    """Remove old temporary upload files from repository storage, and nothing else."""
    if not os.path.isdir(repositories_root):
        return 0
    cutoff = time.time() - STAGED_UPLOAD_MAX_AGE_SECONDS
    victims = _collect_expired_files(repositories_root, cutoff, _STAGED_UPLOAD_NAME)
    return _remove_files(victims, "staged-uploads")


# What each kind of utils.repository_files.staging_directory can hold; one with anything else is left alone.
_STAGED_MEDIA_CONTENT = {"download": re.compile(r"\d+\..+"), "audio": re.compile(r".+_audio\.wav")}


def _abandoned_files(directory: str, content: re.Pattern, cutoff: float) -> List[str] | None:
    """The files of a staging directory nothing wrote to since ``cutoff``; None if it must be kept."""
    try:
        newest = os.lstat(directory).st_mtime
        files = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.is_file(follow_symlinks=False) or not content.fullmatch(entry.name):
                    return None
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                files.append(entry.path)
    except OSError:
        return None
    return files if newest < cutoff else None


def _remove_stale_media_directories(repositories_root: str) -> int:
    """Remove the staging directories of media tasks that were killed.

    No symlink is followed. A directory named as some folder of a repository is kept, and nothing is removed
    when the folders cannot be read.
    """
    from db.database import SessionLocal
    from repositories.folder_repository import FolderRepository

    if not os.path.isdir(repositories_root):
        return 0
    cutoff = time.time() - STAGED_UPLOAD_MAX_AGE_SECONDS
    abandoned: dict[str, List[str]] = {}
    for dirpath, dirnames, _filenames in os.walk(repositories_root):  # does not descend into symlinks
        for name in dirnames:
            staged = STAGING_DIRECTORY_NAME.fullmatch(name)
            path = os.path.join(dirpath, name)
            if staged is None or os.path.islink(path):
                continue
            files = _abandoned_files(path, _STAGED_MEDIA_CONTENT[staged["kind"]], cutoff)
            if files is not None:
                abandoned[path] = files
    if not abandoned:
        return 0

    try:
        with SessionLocal() as db:
            folders = FolderRepository.get_existing_names(db, [os.path.basename(path) for path in abandoned])
    except Exception as exc:  # noqa: BLE001
        logger.error("file_cleanup_worker[staged-media]: folders unreadable, nothing removed (%s)", type(exc).__name__)
        return 0

    removed = 0
    for path, files in abandoned.items():
        if os.path.basename(path) in folders:
            continue
        _remove_files(files, "staged-media")
        try:
            os.rmdir(path)
        except OSError as exc:
            logger.warning("file_cleanup_worker[staged-media]: could not remove %s: %s", path, exc)
            continue
        removed += 1
    return removed


ORPHAN_TEMP_REPO_BATCH = 20
ORPHAN_TEMP_REPO_GRACE_MINUTES = 15


def sweep_orphan_chat_temp_repositories(batch: int = ORPHAN_TEMP_REPO_BATCH, session_factory=None) -> int:
    """Remove App Chat temp repositories (silo, vectors, parser) whose conversation no longer has their session.

    A temp repository is named ``_playground_{agent_id}_{session_id}``. One whose internal-chat agent has no
    conversation with that session is unreachable (a late upload after a delete/reset, a failed cleanup). Only the
    hidden internal-chat agent's repositories are swept: for ordinary agents a missing conversation can also mean a
    transient state (marketplace / API sessions) that this rule is not proven safe for. Bounded batch, repositories
    older than a grace period only, ids only in the log. ``session_factory`` is for tests. Returns how many were removed.
    """
    from datetime import datetime, timedelta

    from db.database import SessionLocal
    from models.repository import Repository
    from repositories.internal_chat_repository import InternalChatAgentRepository
    from services.repository_service import RepositoryService

    removed = 0
    with (session_factory or SessionLocal)() as db:
        # Repository.create_date is written with datetime.now() (server local time), so the grace threshold uses
        # the same clock; utcnow_naive() would be off by the UTC offset on a non-UTC server.
        ids = InternalChatAgentRepository.list_orphan_temp_repository_ids(
            db, datetime.now() - timedelta(minutes=ORPHAN_TEMP_REPO_GRACE_MINUTES), batch
        )
        for repository_id in ids:
            try:
                repo = db.get(Repository, repository_id)
                if repo is not None:
                    RepositoryService.delete_repository(repo, db)
                    removed += 1
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                logger.error(
                    "file_cleanup_worker: could not remove orphan chat temp repository %s (%s)",
                    repository_id, type(exc).__name__,
                )
    if removed:
        logger.info("file_cleanup_worker: removed %d orphan chat temp repositor(y/ies)", removed)
    return removed


def _run_one_sweep_sync() -> None:
    """Single pass over the temporary trees and the leftovers of repository storage (blocking)."""
    cfg = _config()
    if not cfg.get('TMP_CLEANUP_ENABLED', True):
        logger.debug("file_cleanup_worker: cleanup disabled via TMP_CLEANUP_ENABLED=false")
        return

    repositories_root = os.getenv("REPO_BASE_FOLDER")
    if repositories_root:
        removed = _remove_stale_staged_uploads(os.path.abspath(repositories_root))
        if removed:
            logger.info("file_cleanup_worker: removed %d abandoned upload file(s)", removed)
        removed = _remove_stale_media_directories(os.path.abspath(repositories_root))
        if removed:
            logger.info("file_cleanup_worker: removed %d abandoned media directorie(s)", removed)

    tmp_base = cfg['TMP_BASE_FOLDER']
    ephemeral_root = os.path.join(tmp_base, "ephemeral")
    persistent_root = os.path.join(tmp_base, "persistent")
    uploads_root = os.path.join(tmp_base, "uploads")

    ephemeral_ttl_seconds = int(cfg['TMP_EPHEMERAL_ORPHAN_HOURS']) * 3600
    persistent_ttl_seconds = int(cfg['TMP_PERSISTENT_TTL_DAYS']) * 86400

    try:
        protected_paths = _protected_output_paths(tmp_base)
    except Exception:
        logger.exception("file_cleanup_worker: skipping sweep because notification file protection is unavailable")
        return

    ephemeral_removed = _purge_tree_older_than(
        ephemeral_root, ephemeral_ttl_seconds, label="ephemeral", protected_paths=protected_paths,
    )
    uploads_removed = _purge_tree_older_than(
        uploads_root, ephemeral_ttl_seconds, label="uploads", protected_paths=protected_paths,
    )
    persistent_removed = _purge_tree_older_than(
        persistent_root, persistent_ttl_seconds, label="persistent", protected_paths=protected_paths,
    )

    try:
        sweep_orphan_chat_temp_repositories()
    except Exception as exc:  # noqa: BLE001
        logger.error("file_cleanup_worker: orphan chat temp repository sweep failed (%s)", type(exc).__name__)

    if ephemeral_removed or uploads_removed or persistent_removed:
        logger.info(
            "file_cleanup_worker: removed %d ephemeral, %d upload, %d persistent file(s)",
            ephemeral_removed, uploads_removed, persistent_removed,
        )


async def _worker_loop() -> None:
    """Periodic loop. Sleeps between sweeps, cancelable from lifespan.

    The actual sweep is blocking I/O, so it runs in a thread via
    ``asyncio.to_thread`` to avoid stalling the event loop on large trees.
    """
    cfg = _config()
    interval_seconds = max(1, int(cfg['TMP_CLEANUP_INTERVAL_MINUTES']) * 60)

    logger.info(
        "file_cleanup_worker: starting (interval=%ds, persistent_ttl=%dd, ephemeral_orphan=%dh)",
        interval_seconds,
        int(cfg['TMP_PERSISTENT_TTL_DAYS']),
        int(cfg['TMP_EPHEMERAL_ORPHAN_HOURS']),
    )

    while True:
        try:
            await asyncio.to_thread(_run_one_sweep_sync)
        except asyncio.CancelledError:
            logger.info("file_cleanup_worker: shutting down")
            raise
        except Exception as exc:
            logger.error(
                "file_cleanup_worker: sweep failed: %s", exc, exc_info=True,
            )
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            logger.info("file_cleanup_worker: shutting down")
            raise


# Module-level lock for leader election, held for the lifetime of the leader
# process and released on shutdown. filelock gives cross-process, cross-platform
# locking (fcntl on POSIX, msvcrt on Windows), so this works under Docker,
# bare-metal, and multiple uvicorn workers alike.
_leader_lock: FileLock | None = None


def _try_acquire_leader_lock() -> bool:
    """Try to become the cleanup leader.

    Returns True if this process acquired the lock and should run the sweep;
    False if another worker already holds it. The lock file lives under
    ``$TMP_BASE_FOLDER/.cleanup.lock`` so every worker on the same host sees it.
    """
    global _leader_lock
    cfg = _config()
    lock_dir = cfg['TMP_BASE_FOLDER']
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, '.cleanup.lock')

    lock = FileLock(lock_path)
    try:
        lock.acquire(timeout=0)  # non-blocking; Timeout means another worker leads
    except Timeout:
        return False
    _leader_lock = lock
    return True


def _release_leader_lock() -> None:
    """Release the leader lock if held. Idempotent and exception-safe."""
    global _leader_lock
    if _leader_lock is None:
        return
    try:
        _leader_lock.release()
    except Exception:
        pass
    _leader_lock = None


def start_file_cleanup_worker() -> asyncio.Task | None:
    """Start the cleanup task on the leader worker only.

    With multiple uvicorn workers each lifespan runs in its own process.
    Only the first one to acquire the cleanup leader lock returns an
    asyncio.Task; the others return None and the sweep does not run in
    their event loop. Callers should still pass the (possibly None)
    return value to ``stop_file_cleanup_worker`` during shutdown so the
    lock is released cleanly.
    """
    if not _try_acquire_leader_lock():
        logger.info(
            "file_cleanup_worker: another worker holds the leader lock; "
            "not starting in this process",
        )
        return None
    return asyncio.create_task(_worker_loop(), name="file-cleanup-worker")


async def stop_file_cleanup_worker(task: asyncio.Task | None) -> None:
    """Cancel the cleanup task and release the leader lock.

    Tolerates ``task is None`` (non-leader worker) — in that case there
    is no task to cancel; the lock release is also a no-op since
    non-leaders never acquired it.
    """
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # Expected: the worker task we just cancelled. Only propagate if
            # this shutdown coroutine is itself being cancelled.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
        except Exception:
            logger.warning(
                "file_cleanup_worker: unexpected error while awaiting "
                "task shutdown",
                exc_info=True,
            )
    _release_leader_lock()
