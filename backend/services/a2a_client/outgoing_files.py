"""Resolve the file references of an outgoing A2A call into bytes (plan.md AD-12, FR-18).

All-or-nothing: either every reference resolves within the caps, or :class:`OutgoingFilesRejected`
lists a problem code per reference. File access is behind ``fms`` (the file management service), so tests
pass a fake. Filesystem work runs off the event loop; a file is opened with ``O_NOFOLLOW`` and must still
be the regular file that was checked (same inode and device), so a swap between check and read is refused.
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import stat
from dataclasses import dataclass
from collections.abc import Collection
from typing import Any, Protocol

from services.a2a_client.card_policy import mime_accepted
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.file_type_policy import normalize_mime
from services.a2a_client.types import OutgoingFile
from utils.a2a_client_config import A2AClientConfig
from utils.logger import get_logger
from utils.path_safety import UnsafePathError, resolve_within

logger = get_logger(__name__)

_DRIVE_LETTER = re.compile(r"^[A-Za-z]:")


class FileLister(Protocol):
    """The subset of ``FileManagementService`` the resolver uses."""

    tmp_base_folder: str

    async def list_attached_files(
        self,
        agent_id: int,
        user_context: dict | None = None,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]: ...


class OutgoingFilesRejected(Exception):
    """One or more references could not be sent. ``problems`` is a list of ``(ref, code)``."""

    def __init__(
        self,
        problems: list[tuple[str, A2AErrorCode]],
        ambiguous: dict[str, list[str]] | None = None,
    ):
        self.problems = problems
        self.ambiguous = ambiguous or {}
        super().__init__(", ".join(sorted({str(code) for _, code in problems})))


@dataclass(frozen=True)
class _Candidate:
    file_id: str  # "" for a file produced this turn
    name: str
    path: str
    mime: str | None


@dataclass(frozen=True)
class _Chosen:
    ref: str
    cand: _Candidate
    ino: int
    dev: int
    mime: str


def _is_path_like(ref: str) -> bool:
    return (
        not ref
        or "/" in ref
        or "\\" in ref
        or ".." in ref
        or "\x00" in ref
        or os.path.isabs(ref)
        or bool(_DRIVE_LETTER.match(ref))
    )


def _read_checked(path: str, ino: int, dev: int, limit: int) -> bytes:
    """Open without following links, require the file that was checked, read at most ``limit + 1`` bytes."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_ino, st.st_dev) != (ino, dev):
            raise OSError("file changed")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read(limit + 1)
    finally:
        os.close(fd)


class OutgoingFileResolver:
    """Turns names or file ids into :class:`OutgoingFile` objects."""

    def __init__(self, fms: FileLister, cfg: A2AClientConfig):
        self._fms = fms
        self._cfg = cfg

    def _scan(
        self,
        listed: list[dict[str, Any]],
        refs: list[str],
        working_dir: str | None,
        pre_turn_output: frozenset[str],
        accepted_modes: Collection[str] | None,
    ) -> tuple[list[_Chosen], list[tuple[str, A2AErrorCode]], dict[str, list[str]]]:
        """Blocking part: candidates, matching, lstat checks and caps (runs in a worker thread)."""
        cfg = self._cfg
        cands: list[_Candidate] = []
        for item in listed:
            if item.get("processing_status") != "ready" or not item.get("file_path"):
                continue
            try:
                if os.path.islink(
                    os.path.join(self._fms.tmp_base_folder, item["file_path"])
                ):
                    continue  # resolve_within follows links; a stored file is never a symlink
                path = resolve_within(self._fms.tmp_base_folder, item["file_path"])
            except UnsafePathError:
                logger.warning(
                    "A2A outgoing file skipped: path outside the base folder"
                )
                continue
            cands.append(
                _Candidate(
                    str(item.get("file_id", "")),
                    str(item.get("filename", "")),
                    path,
                    item.get("mime_type"),
                )
            )
        if working_dir:
            out_dir = os.path.join(working_dir, "output")
            try:
                names = os.listdir(out_dir)
            except OSError:
                names = []
            cands.extend(
                _Candidate("", n, os.path.join(out_dir, n), None)
                for n in names
                if not n.startswith(".") and n not in pre_turn_output
            )

        problems: list[tuple[str, A2AErrorCode]] = []
        ambiguous: dict[str, list[str]] = {}
        chosen: list[_Chosen] = []
        total = 0
        for ref in refs:
            if _is_path_like(ref):
                problems.append((ref, A2AErrorCode.A2A_FILE_REJECTED))
                continue
            matches = [c for c in cands if c.file_id and c.file_id == ref] or [
                c for c in cands if c.name == ref
            ]
            if not matches:
                problems.append((ref, A2AErrorCode.A2A_FILE_NOT_FOUND))
                continue
            if len(matches) > 1:
                ambiguous[ref] = [c.file_id or c.name for c in matches]
                problems.append((ref, A2AErrorCode.A2A_FILE_REJECTED))
                continue
            cand = matches[0]
            try:
                st = os.lstat(cand.path)
            except OSError:
                problems.append((ref, A2AErrorCode.A2A_FILE_NOT_FOUND))
                continue
            if not stat.S_ISREG(st.st_mode):
                problems.append((ref, A2AErrorCode.A2A_FILE_REJECTED))
                continue
            if st.st_size > cfg.send_max_file_bytes:
                problems.append((ref, A2AErrorCode.A2A_FILES_TOO_LARGE))
                continue
            mime = (
                normalize_mime(cand.mime)
                or mimetypes.guess_type(cand.name)[0]
                or "application/octet-stream"
            )
            if not mime_accepted(mime, accepted_modes):
                problems.append((ref, A2AErrorCode.A2A_FILE_TYPE_NOT_ACCEPTED))
                continue
            total += st.st_size
            if total > cfg.send_max_total_bytes:
                problems.append((ref, A2AErrorCode.A2A_FILES_TOO_LARGE))
                continue
            chosen.append(_Chosen(ref, cand, st.st_ino, st.st_dev, mime))
        return chosen, problems, ambiguous

    async def resolve(
        self,
        refs: list[str],
        *,
        root_agent_id: int,
        user_context: dict | None,
        conversation_id: Any,
        working_dir: str | None,
        pre_turn_output: frozenset[str],
        accepted_modes: Collection[str] | None,
    ) -> list[OutgoingFile]:
        """Resolve ``refs`` (base names or file ids) to files ready to send.

        Without a ``user_id`` in ``user_context`` only this turn's output files are candidates (the file
        service cannot scope attachments to an unknown user).

        Raises:
            OutgoingFilesRejected: any reference is unusable or a cap is exceeded (nothing is returned).
        """
        cfg = self._cfg
        refs = list(dict.fromkeys(refs))  # the same ref twice is sent once
        if cfg.send_max_files and len(refs) > cfg.send_max_files:
            raise OutgoingFilesRejected(
                [(r, A2AErrorCode.A2A_FILES_TOO_LARGE) for r in refs]
            )

        listed: list[dict[str, Any]] = []
        if user_context and user_context.get("user_id"):
            listed = (
                await self._fms.list_attached_files(
                    root_agent_id,
                    user_context,
                    str(conversation_id) if conversation_id else None,
                )
                or []
            )
        chosen, problems, ambiguous = await asyncio.to_thread(
            self._scan, listed, refs, working_dir, pre_turn_output, accepted_modes
        )
        if problems:
            raise OutgoingFilesRejected(problems, ambiguous)

        files: list[OutgoingFile] = []
        for item in chosen:
            try:
                data = await asyncio.to_thread(
                    _read_checked,
                    item.cand.path,
                    item.ino,
                    item.dev,
                    cfg.send_max_file_bytes,
                )
            except OSError:
                raise OutgoingFilesRejected(
                    [(item.ref, A2AErrorCode.A2A_FILE_REJECTED)]
                ) from None
            if len(data) > cfg.send_max_file_bytes:  # grew after the stat
                raise OutgoingFilesRejected(
                    [(item.ref, A2AErrorCode.A2A_FILES_TOO_LARGE)]
                )
            files.append(
                OutgoingFile(name=item.cand.name, media_type=item.mime, data=data)
            )
        if sum(len(f.data) for f in files) > cfg.send_max_total_bytes:
            raise OutgoingFilesRejected(
                [(i.ref, A2AErrorCode.A2A_FILES_TOO_LARGE) for i in chosen]
            )
        return files
