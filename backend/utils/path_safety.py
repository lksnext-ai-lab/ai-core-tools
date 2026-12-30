"""Helpers to build filesystem paths from untrusted input without escaping a base directory."""

import os


class UnsafePathError(ValueError):
    """Raised when a path resolves outside the directory it must stay in."""


def resolve_within(base_dir: str, *parts: str) -> str:
    """Join ``parts`` onto ``base_dir`` and return the resolved absolute path.

    Symlinks and ``..`` segments are resolved before the check, and an absolute
    part replaces everything before it (``os.path.join`` semantics), so the
    result is validated as a whole. Raises ``UnsafePathError`` if the result is
    not ``base_dir`` itself or a path inside it.
    """
    base = os.path.realpath(base_dir)
    candidate = os.path.realpath(os.path.join(base, *parts))
    if os.path.commonpath([base, candidate]) != base:
        raise UnsafePathError(f"Path escapes its base directory: {candidate}")
    return candidate


def validate_path_name(name: str) -> str:
    """Return ``name`` if it can be used as one file or folder name, else raise ``UnsafePathError``."""
    if not name or name in (".", ".."):
        raise UnsafePathError("Name cannot be empty, '.' or '..'")
    if any(char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in name):
        raise UnsafePathError("Name cannot contain slashes or control characters")
    return name


def repository_entry_path(repository_dir: str, *parts: str) -> str:
    """Absolute path of a file or folder strictly inside ``repository_dir``.

    ``parts`` are stored values (a folder path, a file name) that may predate name validation. Empty, ``.``
    and ``..`` segments are refused even when the result would stay inside, because they point at another
    folder than the one named, or at the repository itself. Raises ``UnsafePathError``.
    """
    segments = [segment for part in parts for segment in part.split("/")]
    if not segments or any(segment in ("", ".", "..") or "\x00" in segment for segment in segments):
        raise UnsafePathError(f"Unsafe repository path: {parts!r}")
    path = resolve_within(repository_dir, *segments)
    if path == os.path.realpath(repository_dir):
        raise UnsafePathError(f"Path is the repository folder itself: {parts!r}")
    return path
