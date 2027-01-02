"""Map a raw remote outcome to the text the local LLM sees (plan.md AD-12, FR-8, FR-19, NFR-4). Pure.

Every remote-derived string is sanitized, stripped of URLs (clean first, then strip), capped and placed
inside a nonce-delimited untrusted frame. Trusted, platform-authored sentences stay outside the frames.
Error messages are the fixed ``codes.MESSAGES`` text: never exception text, never URLs.

``max_chars`` of :func:`render_result` is a TOTAL cap on the output. The remote content is shrunk first;
if the fixed parts still do not fit, the file lists are dropped, and as a last resort a short plain text
(with no frame) is returned. A frame is never sliced.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from services.a2a_client.codes import MESSAGES, A2AErrorCode, SkipReason
from services.a2a_client.types import MaterializeReport, RemoteOutcome, RemoteState
from services.a2a_client.untrusted_text import clean_block, clean_line, frame_external

_STATUS_CAP = 500
_NAME_CAP = 200
_MIME_CAP = 100
_REF_CAP = 80
_MAX_FILE_LINES = 50
_MAX_DEPTH = 64
_TASK_ID_RE = re.compile(r"[A-Za-z0-9-]{8,64}")
_REF_DROP_RE = re.compile(r"[^\w.\- ]")

SKIP_PHRASES: dict[SkipReason, str] = {
    SkipReason.TOO_LARGE: "file too large",
    SkipReason.TOO_MANY: "too many files",
    SkipReason.TOTAL_LIMIT: "total size limit reached",
    SkipReason.TIME_BUDGET: "download time budget exceeded",
    SkipReason.BLOCKED_DESTINATION: "download destination not allowed",
    SkipReason.UNSUPPORTED_SCHEME: "link type not supported",
    SkipReason.UNSUPPORTED_TYPE: "file type not allowed",
    SkipReason.DOWNLOAD_FAILED: "download failed",
    SkipReason.NO_WORKSPACE: "no workspace to save files",
    SkipReason.WRITE_FAILED: "could not be saved",
}
_FALLBACK_SKIP = "not retrieved"

FILES_ONLY = "The remote agent replied with files only."
NO_CONTENT = "The remote agent returned no content."
OMITTED = "The remote agent's reply was omitted because it exceeds the size limit."
AUTH_REQUIRED_TEXT = "The remote agent requires additional authorization that Mattin cannot provide interactively."


def _message(code: A2AErrorCode) -> str:
    return MESSAGES.get(code, MESSAGES[A2AErrorCode.A2A_PROTOCOL_ERROR])


def _coerce_code(code: A2AErrorCode | str | None) -> A2AErrorCode:
    try:
        return A2AErrorCode(code) if code else A2AErrorCode.A2A_PROTOCOL_ERROR
    except ValueError:
        return A2AErrorCode.A2A_PROTOCOL_ERROR


def _clean_data(value: Any, depth: int = 0) -> Any:
    """Sanitize every string (keys too) of a JSON-like value; unknown objects become sanitized strings.

    Two keys that sanitize to the same string collapse into one (the later wins); deeper than
    ``_MAX_DEPTH`` the value is replaced by a placeholder.
    """
    if depth > _MAX_DEPTH:
        return "[nested data omitted]"
    if isinstance(value, str):
        return clean_block(value, None)
    if isinstance(value, dict):
        return {
            clean_block(str(k), None): _clean_data(v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clean_data(v, depth + 1) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return clean_block(str(value), None)


def _dump(item: Any) -> str:
    try:
        return json.dumps(_clean_data(item), separators=(",", ":"), ensure_ascii=False)
    except (RecursionError, ValueError, TypeError):
        return "[data could not be rendered]"


def _cap_total(text: str, max_chars: int) -> str:
    """``text`` cut so that, with the truncation marker, it is at most ``max_chars`` long."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text

    def marker(omitted: int) -> str:
        return f"\n[truncated: {omitted} characters omitted]"

    upper = marker(len(text))  # the real count has no more digits than this one
    keep = max_chars - len(upper)
    if keep <= 0:
        return upper.lstrip()[:max_chars]
    return text[:keep] + marker(len(text) - keep)


def _content_text(outcome: RemoteOutcome) -> str:
    pieces = [clean_block(t, None) for t in outcome.texts]
    pieces += [_dump(d) for d in outcome.data]
    joined = "\n\n".join(p for p in pieces if p.strip())
    return clean_block(joined, None)


def _file_lines(lines: list[str]) -> str:
    if len(lines) > _MAX_FILE_LINES:
        extra = len(lines) - _MAX_FILE_LINES
        lines = lines[:_MAX_FILE_LINES] + [f"- ... and {extra} more"]
    return "\n".join(lines)


def _files_section(report: MaterializeReport | None, label: str) -> str:
    if report is None:
        return ""
    out: list[str] = []
    if report.saved:
        lines = [
            f"- {clean_line(name, _NAME_CAP)} "
            f"({clean_line(mime, _MIME_CAP) or 'unknown type'}, {int(size)} bytes)"
            for name, mime, size in report.saved
        ]
        out.append("Files received:" + frame_external(label, _file_lines(lines)))
    if report.skipped:
        lines = [
            f"- {clean_line(name, _NAME_CAP) or 'unnamed file'}: "
            f"{SKIP_PHRASES.get(reason, _FALLBACK_SKIP)}"
            for name, reason in report.skipped
        ]
        out.append("Files not retrieved:" + frame_external(label, _file_lines(lines)))
    return "\n\n".join(out)


def _task_note(outcome: RemoteOutcome) -> str:
    notes = []
    if _TASK_ID_RE.fullmatch(outcome.task_id or ""):
        notes.append(
            f"The remote task may still be running (task id: {outcome.task_id})."
        )
    if outcome.cancel_attempted:
        notes.append("A cancellation was requested.")
    return " ".join(notes)


def render_error(
    code: A2AErrorCode | str,
    problems: Iterable[tuple[str, A2AErrorCode | str]] | None = None,
) -> str:
    """``Error (<code>): <fixed message>`` plus one line per rejected file reference.

    There is deliberately no free-text ``detail`` parameter: nothing may carry exception text or remote
    strings through here. Problem references are capped (80), reduced to a strict charset and URL-stripped;
    their reason is the fixed message.
    """
    code = _coerce_code(code)
    text = f"Error ({code.value}): {_message(code)}"
    lines = []
    for ref, pcode in problems or ():
        pcode = _coerce_code(pcode)
        safe_ref = _REF_DROP_RE.sub("", clean_line(ref, _REF_CAP)).strip() or "file"
        lines.append(f"- {safe_ref} ({pcode.value}): {_message(pcode)}")
    if lines:
        text += "\n" + "\n".join(lines)
    return text


def _compose(outcome: RemoteOutcome, label: str, files: str, content_cap: int) -> str:
    state = outcome.state
    has_files = bool(outcome.files) or bool(files)
    status = clean_line(outcome.status_text, _STATUS_CAP)

    def framed_content(content: str) -> str:
        return frame_external(label, _cap_total(content, content_cap)).lstrip("\n")

    if state in (RemoteState.COMPLETED, RemoteState.MESSAGE):
        content = _content_text(outcome)
        if not content:
            body = FILES_ONLY if has_files else NO_CONTENT
        elif content_cap <= 0:
            body = OMITTED
        else:
            body = framed_content(content)
    elif state is RemoteState.INPUT_REQUIRED:
        lead = "The remote agent needs more input"
        follow = "Reply in a follow-up call to continue the same task."
        body = (
            f"{lead}:{frame_external(label, status)}\n{follow}"
            if status
            else f"{lead}. {follow}"
        )
    elif state is RemoteState.AUTH_REQUIRED:
        body = AUTH_REQUIRED_TEXT
    elif state in (RemoteState.FAILED, RemoteState.REJECTED, RemoteState.CANCELED):
        head = (
            f"Error ({A2AErrorCode.A2A_REMOTE_FAILED.value}): "
            f"the remote agent reported {state.value}"
        )
        body = f"{head}:{frame_external(label, status)}" if status else head
    else:  # TIMEOUT / ERROR
        default = (
            A2AErrorCode.A2A_TIMEOUT
            if state is RemoteState.TIMEOUT
            else A2AErrorCode.A2A_PROTOCOL_ERROR
        )
        body = render_error(outcome.error_code or default)
        note = _task_note(outcome)
        if note:
            body += "\n" + note
        partial = _content_text(outcome)
        if partial and content_cap > 0:
            lead = (
                "Only fully received results are shown below."
                if outcome.complete_artifacts_only
                else "Partial results received before the failure:"
            )
            body += (
                "\n" + lead + frame_external(label, _cap_total(partial, content_cap))
            )
    return body + ("\n\n" + files if files else "")


def _plain_fallback(outcome: RemoteOutcome) -> str:
    state = outcome.state
    if state in (RemoteState.TIMEOUT, RemoteState.ERROR):
        code = outcome.error_code or (
            A2AErrorCode.A2A_TIMEOUT
            if state is RemoteState.TIMEOUT
            else A2AErrorCode.A2A_PROTOCOL_ERROR
        )
        return render_error(code)
    if state in (RemoteState.FAILED, RemoteState.REJECTED, RemoteState.CANCELED):
        return f"Error ({A2AErrorCode.A2A_REMOTE_FAILED.value}): the remote agent reported {state.value}."
    if state is RemoteState.INPUT_REQUIRED:
        return "The remote agent needs more input. Reply in a follow-up call to continue the same task."
    if state is RemoteState.AUTH_REQUIRED:
        return AUTH_REQUIRED_TEXT
    return OMITTED


def _fit(outcome: RemoteOutcome, label: str, files: str, max_chars: int) -> str | None:
    cap = max_chars
    for _ in range(5):
        out = _compose(outcome, label, files, cap)
        excess = len(out) - max_chars
        if excess <= 0:
            return out
        if cap <= 0:
            return None
        cap = max(cap - excess, 0)
    return None


def render_result(
    outcome: RemoteOutcome,
    report: MaterializeReport | None,
    *,
    connection_name: str,
    max_chars: int,
) -> str:
    """The tool result for ``outcome`` (every :class:`RemoteState`), then the file lists.

    ``max_chars`` caps the whole output, frames and file lists included.
    """
    if max_chars <= 0:
        return ""
    label = clean_line(connection_name, 100)
    files = _files_section(report, label)
    for candidate in (files, ""):
        out = _fit(outcome, label, candidate, max_chars)
        if out is not None:
            return out
    return _plain_fallback(outcome)[:max_chars]
