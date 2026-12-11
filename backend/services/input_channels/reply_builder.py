"""Agent result -> the parts of the reply that are sent (FR-8.6, FR-9, AD-12). Pure functions.

Order: structured output / text -> remove internal ``file://`` markers -> neutralise markdown
(``sanitize_reply_markdown``) -> split into provider-sized messages with the notes (attachments ignored, files not
sent, truncated) in the channel's language. An empty answer becomes the "no response" system message.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from services.input_channels import system_messages as sm
from services.input_channels.response_text import (
    response_to_text,
    sanitize_reply_markdown,
    split_reply,
)

K = sm.SystemMessageKey
# ``![alt](file://...)`` / ``[label](file://...)`` markers that ``_inject_file_markers`` adds for files of the run:
# internal storage references that must never reach a chat. Three passes: the exact markers rebuilt from
# ``files_data`` (filenames may contain ``]`` or newlines), the well-formed generic shape, and any leftover URL.
_FILE_MARKER_RE = re.compile(r"!?\[[^\]\n]*\]\(file://[^)\n]*\)")
_FILE_URL_RE = re.compile(r"file://\S+")


def _exact_marker_re(files: Sequence[Any] | None) -> re.Pattern[str] | None:
    """Pattern of the markers ``_inject_file_markers`` builds for these files (image and link variants)."""
    alternatives: list[str] = []
    for f in files or ():
        file_id = f.get("file_id") if isinstance(f, Mapping) else None
        name = f.get("filename") if isinstance(f, Mapping) else None
        if not file_id or name is None:
            continue
        file_id, name = str(file_id), str(name)
        tail = re.escape(f"(file://{file_id})")
        alternatives.append(re.escape(f"![{name}]") + tail)
        alternatives.append(re.escape(f"[\U0001f4ce {name}]") + tail)
    return re.compile("|".join(alternatives)) if alternatives else None


def strip_file_markers(text: str, files: Sequence[Any] | None) -> tuple[str, int]:
    """``text`` without internal file markers, and how many were removed."""
    count = 0
    exact = _exact_marker_re(files)
    for pattern in (exact, _FILE_MARKER_RE, _FILE_URL_RE):
        if pattern is not None:
            text, n = pattern.subn("", text)
            count += n
    return text, count


def system_part(
    key: sm.SystemMessageKey, language: str, correlation_id: str
) -> list[str]:
    """A single system message as the (one-element) list of parts."""
    return [sm.render(key, language, correlation_id=correlation_id)]


def build_reply_parts(
    result: Mapping[str, Any] | None,
    *,
    language: str,
    correlation_id: str,
    max_chars: int,
    max_messages: int,
    attachments_ignored: bool,
) -> list[str]:
    """The parts to send for a completed agent turn (never empty)."""
    result = result or {}
    converted = response_to_text(result.get("response"), files=result.get("files_data"))
    if converted.empty:
        return system_part(K.NO_RESPONSE, language, correlation_id)
    text, markers = strip_file_markers(converted.text, result.get("files_data"))
    notes: list[str] = []
    if attachments_ignored:
        notes.append(sm.render(K.ATTACHMENTS_IGNORED_NOTE, language))
    if converted.had_files or markers:
        notes.append(sm.render(K.FILES_NOT_SENT_NOTE, language))
    parts = split_reply(
        sanitize_reply_markdown(text),
        max_chars,
        max_messages,
        notes,
        truncated_note=sm.render(K.TRUNCATED_NOTE, language),
    )
    return parts or system_part(K.NO_RESPONSE, language, correlation_id)
