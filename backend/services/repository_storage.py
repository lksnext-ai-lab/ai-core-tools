"""Coordination between a repository's rows and its files, shared by the document and media services.

Callers pass the repository directory in; this module does not decide where repositories live. Folder create,
rename, move and delete and repository deletion take the same lock.
"""

import os
import re
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from models.folder import Folder
from models.media import Media
from repositories.folder_repository import FolderRepository
from repositories.media_repository import MediaRepository
from repositories.repository_repository import RepositoryRepository
from repositories.resource_repository import ResourceRepository
from services.folder_service import FolderService
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from utils.db_errors import commit_was_refused, is_lock_timeout
from utils.logger import get_logger
from utils.path_safety import UnsafePathError, repository_entry_path
from utils.repository_files import audio_companion, remove_if_present

logger = get_logger(__name__)

REPOSITORY_BUSY_MSG = "The repository is busy with another file operation. Try again in a few seconds"
LOCK_TIMEOUT_SECONDS = 5

MEDIA_PROCESSING_MSG = (
    "A video or audio file is still being processed. Try again when it has finished, or delete the item"
)
MEDIA_PATH_TOO_LONG_MSG = "The path of a video or audio file would be too long. Use shorter folder names"
# Media has no heartbeat: a task killed by a restart leaves its state behind, so an old one is ignored.
MEDIA_PROCESSING_MAX_AGE = timedelta(hours=12)
FINISHED_MEDIA_STATUSES = ("ready", "error")

FOLDER_BEING_DELETED_MSG = "The folder is being deleted. Try again when it has finished"
# A folder being deleted says so in its status: "deleting:<running deletions>:<time of the last sign of life>".
_DELETING_STATUS = re.compile(r"deleting:(\d+):(\d+)")
# A killed process leaves its mark behind, so one that was not renewed for this long is ignored.
FOLDER_DELETION_MAX_SILENCE_SECONDS = 600


class RepositoryBusyError(HTTPException):
    """The repository's lock was not obtained in time: nothing was changed by this operation."""

    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_409_CONFLICT, detail=REPOSITORY_BUSY_MSG)


@contextmanager
def repository_lock(db: Session, repository_id: int) -> Iterator[None]:
    """Hold the repository's lock for the block: resolve paths, change files and commit rows inside it.

    The lock lives as long as the transaction, so a commit inside the block releases it: make it the last
    step. The block is committed on exit and rolled back on error. Loaded rows are expired after locking, so
    they are read again as the previous holder left them. Never ``await`` or call an embedding or vector
    store inside it, and only use it from a worker thread (waiting blocks).

    Raises:
        RepositoryBusyError: 409 if the lock is not obtained in ``LOCK_TIMEOUT_SECONDS``.
    """
    try:
        try:
            RepositoryRepository.lock_repository(db, repository_id, timeout_seconds=LOCK_TIMEOUT_SECONDS)
        except DBAPIError as exc:
            if not is_lock_timeout(exc):
                raise
            logger.warning(f"Timed out waiting for the lock of repository {repository_id}")
            raise RepositoryBusyError() from exc
        db.expire_all()
        yield
        if db.is_active:
            db.commit()
        else:
            db.rollback()
    except BaseException:
        db.rollback()
        raise


def check_repository_is_free(db: Session, repository_id: int) -> None:
    """Take and release the lock, so a busy repository is refused before anything outside the database changes.

    Commits the session.

    Raises:
        RepositoryBusyError: 409.
    """
    with repository_lock(db, repository_id):
        pass


@contextmanager
def removing_files_if_refused(new_files: Iterable[str]) -> Iterator[None]:
    """Around the commit of the rows that point at ``new_files`` (files the caller has just created).

    The files are removed only if the server refused the commit. If the outcome is unknown the rows may
    exist, so the files are kept: an orphan file is acceptable, a row without its file is not. On a move the
    caller must keep the old files too, which raising achieves.
    """
    try:
        yield
    except Exception as exc:
        # A refused commit has already ended the transaction, and with it the lock. These files are still
        # ours to remove: they were created exclusively, and no committed row points at them.
        if commit_was_refused(exc):
            remove_files(new_files)
        else:
            kept = [os.path.basename(path) for path in new_files]
            logger.error(f"The outcome of a commit is unknown, keeping the new files {kept}: {type(exc).__name__}")
        raise


def check_media_not_processing(media_items: Iterable[Media]) -> None:
    """Refuse to move media whose background task still holds its paths.

    Raises:
        HTTPException: 409 if an item created less than ``MEDIA_PROCESSING_MAX_AGE`` ago is not finished.
    """
    oldest_running = datetime.now() - MEDIA_PROCESSING_MAX_AGE  # create_date is local time too
    for media in media_items:
        unfinished = media.status not in FINISHED_MEDIA_STATUSES
        if unfinished and media.create_date and media.create_date > oldest_running:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=MEDIA_PROCESSING_MSG)


def folder_deletions_running(folder: Folder) -> int:
    """How many deletions of this folder are running, as its status says."""
    match = _DELETING_STATUS.fullmatch(str(folder.status))
    if not match or time.time() - int(match[2]) > FOLDER_DELETION_MAX_SILENCE_SECONDS:
        return 0
    return int(match[1])


def set_folder_deletions_running(folder: Folder, running: int) -> None:
    """Write the folder's status for ``running`` deletions. The caller commits."""
    folder.status = f"deleting:{running}:{int(time.time())}" if running > 0 else "active"


def check_folder_not_being_deleted(folder_id: int | None, db: Session) -> None:
    """Refuse to move something out of a folder that is being deleted. Call under the repository lock.

    Raises:
        HTTPException: 409 if the folder or one of its parents is being deleted.
    """
    while folder_id:
        folder = FolderRepository.get_by_id(db, folder_id)
        if not folder:
            return
        if folder_deletions_running(folder):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=FOLDER_BEING_DELETED_MSG)
        folder_id = folder.parent_folder_id


def check_media_path_fits(path: str) -> None:
    """Refuse a media path that its column cannot store.

    Raises:
        HTTPException: 400.
    """
    if len(path) > Media.file_path.type.length:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=MEDIA_PATH_TOO_LONG_MSG)


def remove_files(paths: Iterable[str]) -> None:
    """Remove files that no saved row needs, such as those of an operation that failed. Never raises."""
    for path in paths:
        try:
            remove_if_present(path)
        except OSError as exc:
            logger.warning(f"Could not remove {path}: {exc}")


def stored_path(db: Session, repository_dir: str, folder_id: int | None, uri: str) -> str | None:
    """Where the file of a document row is, or None (logged) if its stored values are unsafe."""
    parts = [uri]
    if folder_id:
        parts.insert(0, FolderService.get_folder_path(folder_id, db))
    try:
        return repository_entry_path(repository_dir, *parts)
    except UnsafePathError as exc:
        logger.warning(f"Unsafe stored path in {repository_dir}: {exc}")
        return None


def names_in_use(
    db: Session,
    repository_id: int,
    folder_id: int | None,
    directory: str,
    *,
    exclude_resource_id: int | None = None,
    exclude_media_id: int | None = None,
) -> set[str]:
    """File names that rows hold in ``directory``, including rows whose file is lost: they must not be reused."""
    names = set(ResourceRepository.get_uris_in_folder(db, repository_id, folder_id, exclude_resource_id))
    target = os.path.realpath(directory)
    # Media rows store a path, not a folder: an upload stays at the root whatever its folder is.
    for path in MediaRepository.get_file_paths(db, repository_id, exclude_media_id):
        if os.path.realpath(os.path.dirname(path)) == target:
            name = os.path.basename(path)
            names.update((name, audio_companion(name)))
    return names


def is_file_referenced(db: Session, repository_id: int, repository_dir: str, path: str) -> bool:
    """True if any document or media row of the repository still points at the resolved ``path``."""
    for resource in ResourceRepository.get_by_file_name(db, repository_id, os.path.basename(path)):
        if stored_path(db, repository_dir, resource.folder_id, resource.uri) == path:
            return True
    for media_path in MediaRepository.get_file_paths(db, repository_id):
        real = os.path.realpath(media_path)
        if path in (real, audio_companion(real)):
            return True
    return False


def remove_unreferenced_files(
    db: Session, repository_id: int, repository_dir: str, locate: Callable[[], Iterable[str | None]]
) -> None:
    """After a row change was committed, remove the files that no row points at any more.

    ``locate`` returns their resolved paths and runs under the lock, so a path built from a folder is current.
    Never raises: the change is already committed, and a failure only leaves an orphan file.
    """
    try:
        with repository_lock(db, repository_id):
            for path in locate():
                if path and os.path.isfile(path) and not is_file_referenced(db, repository_id, repository_dir, path):
                    os.remove(path)
                    logger.info(f"File {path} deleted from disk")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Could not remove an unused file of repository {repository_id}: {exc}")
