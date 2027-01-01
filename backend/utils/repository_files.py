"""Put files into repository storage without ever overwriting an existing entry.

A name is claimed with ``os.link``, which fails if the entry exists (even as a dangling symlink), so it is safe
between threads and processes. Where hard links are unsupported, the name is reserved with ``O_CREAT|O_EXCL``
and replaced. A collision gets a suffix: ``report.pdf``, ``report-2.pdf``, ``report-3.pdf``...

Directories are always passed in: this module does not know where repositories live.
"""

import errno
import os
import re
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import BinaryIO

from utils.logger import get_logger
from utils.workspace_files import hard_links_unsupported

logger = get_logger(__name__)

MAX_NAME_BYTES = 200
MAX_ATTEMPTS = 10_000

NameTaken = Callable[[str], bool]

# The names of :func:`staging_directory`: nobody names a folder like this by chance.
STAGING_DIRECTORY_NAME = re.compile(r"\.(?P<kind>download|audio)-[0-9a-f]{32}")


@contextmanager
def staging_directory(parent: str, kind: str) -> Iterator[str]:
    """A private directory in ``parent`` for a file being downloaded or extracted (``kind``), removed on exit.

    The clean-up worker recognises by its name one that a killed process left behind.
    """
    path = os.path.join(parent, f".{kind}-{uuid.uuid4().hex}")
    os.mkdir(path, 0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def audio_companion(path: str) -> str:
    """Path (or name) of the audio extracted from the media file ``path``."""
    return f"{os.path.splitext(path)[0]}_audio.wav"


def remove_if_present(path: str) -> None:
    """Remove the file ``path``; a missing one is not an error."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def place_new_file(
    directory: str,
    desired_name: str,
    write: Callable[[BinaryIO], None],
    *,
    is_taken: NameTaken | None = None,
) -> str:
    """Create a new file in ``directory`` under the first free name based on ``desired_name``.

    The content goes to a hidden temporary file first, so the final name never shows a partial file and a
    crash leaves only that temporary file. The file gets the same permissions as one made with ``open()``.

    Args:
        directory: Existing directory to write into.
        desired_name: One safe path name (see ``utils.path_safety.validate_path_name``).
        write: Writes the content into the open file it receives.
        is_taken: Optional extra check for names that are in use without being on disk.

    Returns:
        The final name.

    Raises:
        OSError: No free name, or any other filesystem error.
    """
    staged = os.path.join(directory, f".upload-{uuid.uuid4().hex}.tmp")
    descriptor = _create_exclusively(staged)
    try:
        with os.fdopen(descriptor, "wb") as output:
            write(output)
        return _claim_free_name(directory, desired_name, is_taken, partial(_link_or_replace, staged))
    finally:
        remove_if_present(staged)


def move_new_file(
    source: str,
    directory: str,
    desired_name: str,
    *,
    keep_source: bool = False,
    is_taken: NameTaken | None = None,
) -> str:
    """Give the file ``source`` the first free name in ``directory``; see :func:`place_new_file`.

    Args:
        source: Existing file.
        directory: Existing directory to move it into.
        desired_name: One safe path name.
        keep_source: Leave ``source`` in place (the new name is a hard link to it, or a copy).
        is_taken: Optional extra check for names that are in use without being on disk.

    Returns:
        The final name.
    """
    def link(destination: str) -> None:
        os.link(source, destination, follow_symlinks=False)

    try:
        name = _claim_free_name(directory, desired_name, is_taken, link)
    except OSError as exc:
        if not (hard_links_unsupported(exc) or exc.errno == errno.EXDEV):
            raise
        name = place_new_file(directory, desired_name, partial(_copy_content, source), is_taken=is_taken)
    if not keep_source:
        os.unlink(source)
    return name


def free_name(directory: str, desired_name: str, *, is_taken: NameTaken | None = None) -> str:
    """The first free name in ``directory``, without creating anything (for a row whose file is missing)."""
    return _claim_free_name(directory, desired_name, is_taken, _require_absent)


def _claim_free_name(
    directory: str, desired_name: str, is_taken: NameTaken | None, claim: Callable[[str], None]
) -> str:
    for name in _candidate_names(desired_name):
        if is_taken is not None and is_taken(name):
            continue
        try:
            claim(os.path.join(directory, name))
        except FileExistsError:
            continue
        return name
    raise OSError(f"No free file name after {MAX_ATTEMPTS} attempts")


def _candidate_names(desired_name: str) -> Iterator[str]:
    """``name``, ``stem-2.ext``, ``stem-3.ext``..., each shortened to ``MAX_NAME_BYTES`` keeping the extension."""
    stem, extension = os.path.splitext(desired_name)
    if len(os.fsencode(extension)) > MAX_NAME_BYTES // 2:  # not a real extension
        stem, extension = desired_name, ""
    for number in range(1, MAX_ATTEMPTS + 1):
        tail = extension if number == 1 else f"-{number}{extension}"
        room = MAX_NAME_BYTES - len(os.fsencode(tail))
        yield os.fsencode(stem)[:room].decode("utf-8", "ignore") + tail


def _create_exclusively(path: str) -> int:
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o666)


def _link_or_replace(staged: str, destination: str) -> None:
    """Publish our own ``staged`` file as ``destination``, which must not exist yet."""
    try:
        os.link(staged, destination, follow_symlinks=False)
    except OSError as exc:
        if not hard_links_unsupported(exc):
            raise
        logger.warning("Hard links are unsupported in repository storage; reserving the file name instead")
        os.close(_create_exclusively(destination))
        try:
            os.replace(staged, destination)
        except BaseException:
            remove_if_present(destination)
            raise


def _require_absent(path: str) -> None:
    if os.path.lexists(path):
        raise FileExistsError(path)


def _copy_content(source: str, output: BinaryIO) -> None:
    with open(source, "rb") as content:
        while chunk := content.read(1024 * 1024):
            output.write(chunk)
