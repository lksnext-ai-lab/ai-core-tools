"""Safe naming and atomic no-overwrite writes for files placed in a workspace output directory."""

import errno
import os
import re
import uuid
from collections.abc import Callable

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MAX_NAME_BYTES = 200


def safe_local_name(remote_rel: str) -> str | None:
    """Base name usable inside the local output dir, or None. Never a path, hidden file or control characters."""
    name = os.path.basename(str(remote_rel or "").replace("\\", "/"))
    if not name or name in (".", "..") or name.startswith("."):
        return None
    if _CONTROL.search(name) or len(name.encode("utf-8", "ignore")) > _MAX_NAME_BYTES:
        return None
    return name


def unique_name(name: str, used: set) -> str:
    """``name``, or ``stem-2.ext``, ``stem-3.ext``... when already taken in this pull."""
    if name not in used:
        used.add(name)
        return name
    stem, ext = os.path.splitext(name)
    n = 2
    while f"{stem}-{n}{ext}" in used:
        n += 1
    chosen = f"{stem}-{n}{ext}"
    used.add(chosen)
    return chosen


_NO_HARDLINK_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK, errno.ENOSYS})


def hard_links_unsupported(exc: OSError) -> bool:
    """True when ``os.link`` failed because the filesystem cannot make hard links (not because the name exists)."""
    return not isinstance(exc, FileExistsError) and exc.errno in _NO_HARDLINK_ERRNOS


def _write_direct(dest: str, data: bytes) -> None:
    """Create ``dest`` exclusively (never overwrites, never follows a symlink) and write ``data``."""
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except BaseException:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise


def write_new_file(
    output_dir: str,
    desired_name: str,
    data: bytes,
    *,
    max_attempts: int = 100,
    on_link_fallback: Callable[[str], None] | None = None,
) -> str:
    """Write ``data`` to a new file in ``output_dir`` without ever overwriting or following a symlink.

    The data goes to a private temp file, which is then hard-linked to ``desired_name`` (or ``stem-2.ext``,
    ``stem-3.ext``...). ``os.link`` fails if the destination exists, even as a dangling symlink, so existing
    entries are never replaced or followed. The temp file is always removed. The link path is atomic for readers;
    on filesystems without hard links the remaining candidates are created directly with ``O_EXCL|O_NOFOLLOW``
    (still no overwrite, but not atomic for readers: acceptable because files are registered at end of turn).

    Args:
        output_dir: Existing directory to write into.
        desired_name: Safe base name (``safe_local_name(desired_name) == desired_name``).
        data: File content.
        max_attempts: Number of candidate names to try.
        on_link_fallback: Called once with the errno name (never a file name) when hard links are unsupported
            and the direct-write fallback is used.

    Returns:
        The final base name.

    Raises:
        ValueError: ``desired_name`` is not a safe base name.
        OSError: No free name within ``max_attempts``, or any other filesystem error.
    """
    if safe_local_name(desired_name) != desired_name:
        raise ValueError("unsafe file name")
    root = os.path.realpath(output_dir)
    tmp = os.path.join(root, f".a2a-{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        stem, ext = os.path.splitext(desired_name)
        use_link = True
        for attempt in range(max_attempts):
            candidate = desired_name if attempt == 0 else f"{stem}-{attempt + 1}{ext}"
            dest = os.path.join(root, candidate)
            if os.path.dirname(dest) != root:
                raise ValueError("unsafe file name")
            try:
                if use_link:
                    try:
                        os.link(tmp, dest, follow_symlinks=False)
                    except OSError as exc:
                        if not hard_links_unsupported(exc):
                            raise
                        use_link = False
                        if on_link_fallback is not None:
                            on_link_fallback(errno.errorcode.get(exc.errno, str(exc.errno)))
                        _write_direct(dest, data)
                else:
                    _write_direct(dest, data)
                return candidate
            except FileExistsError:
                continue
        # Never echo the name: it may come from a remote agent and errors can reach logs.
        raise OSError(f"no free file name after {max_attempts} attempts")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
