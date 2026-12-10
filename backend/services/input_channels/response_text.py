"""Agent result -> reply text, and splitting into provider-sized messages (FR-8.6, FR-9, AD-12).

Pure functions; the provider's per-message limit and the message cap are passed in.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from services.input_channels.reply_markdown import (
    MAX_PROTECTED_CODE_SPAN,
    Fence,
    fence_state,
    find_code_spans,
    normalize_newlines,
    sanitize_reply_markdown,
)

__all__ = [
    "ResponseText",
    "response_to_text",
    "sanitize_reply_markdown",
    "split_reply",
]

FENCE = "```"
_NOTE_SEP = "\n\n"
_MIN_MAX_CHARS = 16
_MIN_CUT_FRACTION = (
    4  # a separator in the first 1/4 of the window is too early to cut at
)
_LEADING_BLANK_LINES_RE = re.compile(r"^(?:[ \t]*\n)+")


@dataclass(frozen=True)
class ResponseText:
    text: str = field(repr=False)
    had_files: bool
    empty: bool


def response_to_text(
    result: Any, *, files: Sequence[Any] | None = None
) -> ResponseText:
    """Convert an agent result: str as is, structured output as a fenced JSON block, nothing -> empty."""
    had_files = bool(files)
    if result is None:
        return ResponseText("", had_files, True)
    if hasattr(result, "model_dump"):
        result = result.model_dump(mode="json")
    if isinstance(result, str):
        text = result if result.strip() else ""
    elif isinstance(result, (Mapping, list, tuple)):
        if not result:
            return ResponseText("", had_files, True)
        body = json.dumps(result, indent=2, ensure_ascii=False, default=str)
        text = f"{FENCE}json\n{body}\n{FENCE}"
    else:
        text = str(result) if str(result).strip() else ""
    return ResponseText(text, had_files, not text)


# --- Splitting ----------------------------------------------------------------------------------


def _strip_leading_blank_lines(text: str) -> str:
    return _LEADING_BLANK_LINES_RE.sub("", text)


def _find_cut(text: str, limit: int) -> tuple[int, int]:
    """Return (head_end, rest_start) cutting ``text`` within ``limit``: paragraph, line, space, hard."""
    window = text[:limit]
    for sep in ("\n\n", "\n", " "):
        idx = window.rfind(sep)
        if idx >= max(1, limit // _MIN_CUT_FRACTION) and window[:idx].strip():
            return _avoid_code_span(text, idx, idx + len(sep))
    return _avoid_code_span(text, limit, limit)


def _avoid_code_span(text: str, end: int, rest_start: int) -> tuple[int, int]:
    """Move a cut that falls inside a protected inline code span to just before the span, so a chunk
    never starts in the middle of it (the rest would render as plain markdown). If that would leave an
    empty head (span wider than the window), the original cut stands."""
    for start, stop in find_code_spans(text[: end + MAX_PROTECTED_CODE_SPAN]):
        if start < end < stop and text[:start].strip():
            return start, start
    return end, rest_start


def _take(
    remaining: str, fence: Fence | None, limit: int
) -> tuple[str, str, Fence | None]:
    """Take one message (<= limit) from ``remaining``; return (message, rest, fence to reopen)."""
    prefix = fence.opener + "\n" if fence else ""
    if len(prefix) + len(remaining) <= limit and not fence_state(prefix + remaining):
        return prefix + remaining, "", None
    body_limit = max(1, limit - len(prefix))
    end, rest_start = _find_cut(remaining, body_limit)
    head = prefix + remaining[:end]
    open_fence = fence_state(head)
    if open_fence and len(head) + len(open_fence.closer) > limit:
        end, rest_start = _find_cut(
            remaining, max(1, body_limit - len(open_fence.closer))
        )
        head = prefix + remaining[:end]
        open_fence = fence_state(head)
    rest = remaining[rest_start:]
    if open_fence:
        head = head.rstrip("\n") + open_fence.closer
        if len(open_fence.opener) + len(open_fence.closer) + 2 > limit:
            # Opener (with its info string) too long to repeat: reopen with the bare marker.
            bare = open_fence.char * open_fence.length
            fits = len(bare) + len(open_fence.closer) + 2 <= limit
            open_fence = (
                Fence(open_fence.char, open_fence.length, bare) if fits else None
            )
    else:
        head = head.rstrip()
        rest = _strip_leading_blank_lines(rest)
    return head, rest, open_fence


def _chunk(text: str, limit: int, max_count: int) -> list[str]:
    """Split into messages of at most ``limit``; stops once more than ``max_count`` exist."""
    chunks: list[str] = []
    fence: Fence | None = None
    remaining = text
    while len(chunks) <= max_count:
        if fence is None:
            remaining = _strip_leading_blank_lines(remaining)
        if not remaining.strip():
            break
        prefix_len = len(fence.opener) + 1 if fence else 0
        if prefix_len + len(remaining) <= limit:
            chunks.append(((fence.opener + "\n" if fence else "") + remaining).rstrip())
            break
        head, remaining, fence = _take(remaining, fence, limit)
        if head.strip():
            chunks.append(head)
    return chunks


def _tail(chunk: str, notes: Sequence[str]) -> str:
    fence = fence_state(chunk)
    return (fence.closer if fence else "") + _NOTE_SEP + _NOTE_SEP.join(notes)


def _fit_notes(notes: list[str], budget: int, truncated_note: str) -> list[str]:
    """Drop whole notes from the end (keeping ``truncated_note`` if possible) until they fit ``budget``."""
    notes = [n for n in notes if len(n) <= budget]
    while len(_NOTE_SEP.join(notes)) > budget and notes:
        droppable = [i for i, n in enumerate(notes) if n != truncated_note]
        notes.pop(droppable[-1] if droppable else len(notes) - 1)
    return notes


def split_reply(
    text: str,
    max_chars: int,
    max_messages: int,
    notes: Sequence[str] = (),
    *,
    truncated_note: str = "",
) -> list[str]:
    """Split ``text`` into at most ``max_messages`` non-blank messages of at most ``max_chars``.

    ``max_chars`` counts Python code points; providers that count UTF-16 units or bytes count an emoji
    as 2 or more, so callers must pass a conservative limit.

    Cuts prefer a paragraph, then a line, then a space, then a hard cut, and plain-text edges are
    stripped. A cut inside a fenced block (CommonMark: 3+ backticks or tildes, indent <= 3) closes it
    with a fence of the same character and length and reopens it with the exact opener in the next
    message. ``notes`` go at the end of the last message and count against the limit; excess text is
    dropped and ``truncated_note`` (if given) is added to the notes. If notes cannot fit, whole notes
    are dropped (too-long ones first, then from the end), never sliced.

    Line endings are normalised to ``\\n``. A cut never falls inside a single-line inline code span of
    at most 500 characters (``MAX_PROTECTED_CODE_SPAN``): it moves before the opening backticks. The
    guarantee that no chunk starts inside a span needs ``max_chars`` well above 500 (Teams uses 7000);
    when a span is wider than the window, a hard cut is allowed.
    """
    if max_chars < _MIN_MAX_CHARS or max_messages < 1:
        raise ValueError("max_chars must be >= 16 and max_messages >= 1")
    text = normalize_newlines(text)
    note_list = [n for n in notes if n and n.strip()]
    chunks = _chunk(text, max_chars, max_messages) if text else []
    if len(chunks) > max_messages:
        chunks = chunks[:max_messages]
        if truncated_note:
            note_list.append(truncated_note)
    if not note_list:
        return chunks
    if not chunks:
        fitted = _fit_notes(note_list, max_chars, truncated_note)
        return [_NOTE_SEP.join(fitted)] if fitted else []
    tail = _tail(chunks[-1], note_list)
    if len(chunks[-1]) + len(tail) <= max_chars:
        chunks[-1] += tail
    elif len(chunks) < max_messages:
        fitted = _fit_notes(note_list, max_chars, truncated_note)
        if fitted:
            chunks.append(_NOTE_SEP.join(fitted))
    else:
        if truncated_note and truncated_note not in note_list:
            note_list.append(truncated_note)
        note_list = _fit_notes(note_list, max_chars // 2, truncated_note)
        if not note_list:
            return chunks
        footer_len = len(_NOTE_SEP) + len(_NOTE_SEP.join(note_list))
        fence = fence_state(chunks[-1])
        room = max_chars - footer_len - (len(fence.closer) if fence else 0)
        head, _, _ = _take(chunks[-1], None, max(1, room))
        chunks[-1] = (head + _tail(head, note_list))[:max_chars]
    return [c for c in chunks if c.strip()]
