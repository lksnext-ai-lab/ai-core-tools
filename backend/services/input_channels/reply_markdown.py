"""Fence tracking and markdown hardening of agent output (AD-12).

Pure, linear-time functions. Every regex here either has disjoint alternatives, bounded repeats
(titles) or possessive quantifiers, so hostile input cannot trigger catastrophic backtracking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_MAX_MARKDOWN_CHARS = 100_000
MAX_PROTECTED_CODE_SPAN = 500
_FENCE_LINE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


@dataclass(frozen=True)
class Fence:
    char: str
    length: int
    opener: str

    @property
    def closer(self) -> str:
        return "\n" + self.char * self.length


def fence_state(text: str, state: Fence | None = None) -> Fence | None:
    """CommonMark fence tracking: return the fence still open after ``text`` (None if closed)."""
    for line in text.split("\n"):
        match = _FENCE_LINE_RE.match(line)
        if state is not None:
            if (
                match
                and match.group(2)[0] == state.char
                and len(match.group(2)) >= state.length
                and not match.group(3).strip()
            ):
                state = None
        elif match:
            marker, info = match.group(2), match.group(3)
            if marker[0] == "`" and "`" in info:
                continue
            state = Fence(marker[0], len(marker), marker + info.rstrip())
    return state


_PLACEHOLDER_CHARS_RE = re.compile("[\ue000\ue001]")
_PLACEHOLDER_RE = re.compile("\ue000(\\d+)\ue001")
_BACKTICK_RUN_RE = re.compile(r"`+")
# Link text: escapes, plain characters and one level of nested brackets (alternatives are disjoint).
_LINK_TEXT = r"((?:\\.|[^\[\]\\]|\[(?:\\.|[^\[\]\\])*\])*+)"
# Escaped brackets never start a link (also keeps ``\\[\\[\\[...`` linear).
_LINK_START = r"(?<!\\)(!?)(?<!\\)\["
# Destination: up to two levels of balanced parentheses.
_LINK_URL = r"(?:[^()\s]|\((?:[^()\s]|\([^()\s]*+\))*+\))*+"
_TITLE = r"(?:\"[^\"]{0,300}\"|'[^']{0,300}'|\([^)]{0,300}\))"
_INLINE_LINK_RE = re.compile(
    _LINK_START + _LINK_TEXT + r"\]\(\s*+(?:<([^<>\n]{0,2000})>|(" + _LINK_URL + r"))"
    r"(?:\s++" + _TITLE + r")?+\s*+\)"
)
_REF_LINK_RE = re.compile(_LINK_START + _LINK_TEXT + r"\]\[([^\[\]\n]{0,200})\]")
_SHORTCUT_RE = re.compile(r"(!?)\[([^\[\]\n]{1,200})\](?![\[(])")
_REF_DEF_RE = re.compile(
    r"^ {0,3}\[([^\]\n]{1,200})\]:[ \t]*+(?:\n[ \t]*+)?+"
    r"(?:<([^<>\n]{0,2000})>|([^\s<>]{1,2000}))"
    r"(?:[ \t]++" + _TITLE + r")?+[ \t]*+$",
    re.MULTILINE,
)
_AUTOLINK_RE = re.compile("<(https?://[^\\s<>\ue000\ue001]{1,2000})>")
_HTML_TAG_START_RE = re.compile(r"<(?=[A-Za-z/!?])")
_BRACKET_RE = re.compile(r"\\[\s\S]|[\[\]]")


def _label_key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _render_link(bang: str, text: str, url: str, whole: str) -> str:
    text = text.strip()
    if not url:
        return text or whole
    if bang:
        return f"{text} ({url})" if text else f"({url})"
    if not text or text == url:
        return url
    return f"{text} ({url})"


def normalize_newlines(text: str) -> str:
    """``\\r\\n`` and lone ``\\r`` become ``\\n`` (renderers treat all three as line endings)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def find_code_spans(text: str) -> list[tuple[int, int]]:
    """Return (start, end) of every protected code span.

    A span is a backtick run plus the next run of the same length on the SAME line, at most
    ``MAX_PROTECTED_CODE_SPAN`` characters long. Everything else is plain text for the sanitizer (a
    renderer would start new blocks inside a multi-line span).

    A renderer pairs backtick runs across the lines of a paragraph, so an earlier run that this scan
    did not pair and protect (an unpaired run, a pair that is too long or crosses lines, or a run right
    after a backslash, which the renderer reads as a literal backtick) can pair with runs inside a later
    "span" and move its boundaries. So once any such run appears, no later span of the same
    blank-line-delimited block is protected. All uncertainty resolves to "plain", so a link is
    rewritten rather than left live. Linear time.
    """
    spans: list[tuple[int, int]] = []
    tainted = False
    offset = 0
    for line in text.split("\n"):
        if not line.strip():
            tainted = False
        elif "`" in line:
            tainted = _scan_line(line, offset, tainted, spans)
        offset += len(line) + 1
    return spans


def _scan_line(
    line: str, offset: int, tainted: bool, spans: list[tuple[int, int]]
) -> bool:
    """Pair the runs of one line; append protected spans; return the updated block taint flag."""
    runs = [(m.start(), m.end()) for m in _BACKTICK_RUN_RE.finditer(line)]
    nxt: list[int | None] = [None] * len(runs)
    last_seen: dict[int, int] = {}
    for i in range(len(runs) - 1, -1, -1):
        length = runs[i][1] - runs[i][0]
        nxt[i] = last_seen.get(length)
        last_seen[length] = i
    i = 0
    while i < len(runs):
        start = runs[i][0]
        j = nxt[i]
        if j is None:
            tainted = True
            i += 1
            continue
        end = runs[j][1]
        escaped = start > 0 and line[start - 1] == "\\"
        if tainted or escaped or end - start > MAX_PROTECTED_CODE_SPAN:
            tainted = True
        else:
            spans.append((offset + start, offset + end))
        i = j + 1
    return tainted


def _protect_code_spans(text: str) -> tuple[str, list[str]]:
    spans: list[str] = []
    out: list[str] = []
    pos = 0
    for start, end in find_code_spans(text):
        out.append(text[pos:start])
        spans.append(text[start:end])
        out.append(f"\ue000{len(spans) - 1}\ue001")
        pos = end
    out.append(text[pos:])
    return "".join(out), spans


def _sanitize_plain(text: str) -> str:
    text, spans = _protect_code_spans(_PLACEHOLDER_CHARS_RE.sub("", text))
    defs = {
        _label_key(m.group(1)): m.group(2) if m.group(2) is not None else m.group(3)
        for m in _REF_DEF_RE.finditer(text)
    }
    text = _REF_DEF_RE.sub("", text)

    def inline(m: re.Match[str]) -> str:
        url = m.group(3) if m.group(3) is not None else m.group(4)
        return _render_link(m.group(1), m.group(2), url, m.group(0))

    def reference(m: re.Match[str]) -> str:
        url = defs.get(_label_key(m.group(3) or m.group(2)))
        return (
            m.group(0) if url is None else _render_link(m.group(1), m.group(2), url, "")
        )

    def shortcut(m: re.Match[str]) -> str:
        url = defs.get(_label_key(m.group(2)))
        return (
            m.group(0) if url is None else _render_link(m.group(1), m.group(2), url, "")
        )

    text = _INLINE_LINK_RE.sub(inline, text)
    if defs:
        text = _REF_LINK_RE.sub(reference, text)
        text = _SHORTCUT_RE.sub(shortcut, text)
    text = _AUTOLINK_RE.sub(r"\1", text)
    text = _HTML_TAG_START_RE.sub("&lt;", text)
    # Whatever link syntax is left (nested, unmatched, malformed) must not render: escape every bracket.
    text = _BRACKET_RE.sub(
        lambda m: m.group(0) if m.group(0).startswith("\\") else "\\" + m.group(0), text
    )
    return _PLACEHOLDER_RE.sub(lambda m: spans[int(m.group(1))], text)


def sanitize_reply_markdown(
    text: str, max_chars: int = DEFAULT_MAX_MARKDOWN_CHARS
) -> str:
    """Neutralise agent markdown before it is sent to a chat provider (the caller, step_018, applies it
    to the agent text before ``split_reply``).

    Line endings are normalised to ``\\n`` and the input is cut to ``max_chars`` first. Only single-line code spans of at most 500 characters are protected; anything else is plain text, so links in it are rewritten. ``[text](url "title")`` and ``[text][ref]`` become
    ``text (url)`` (the url once when text == url); ``![alt](url)`` becomes ``alt (url)`` or ``(url)``.
    Raw HTML tags are escaped (``<`` -> ``&lt;``), and every remaining ``[`` / ``]`` in plain text is
    backslash-escaped so leftover link syntax is inert. Fenced code and inline code are untouched, and
    bare URLs are left alone (clients show their real target).
    """
    text = normalize_newlines(text)[:max_chars]
    pieces: list[str] = []
    plain: list[str] = []
    state: Fence | None = None
    for line in text.split("\n"):
        previous = state
        state = fence_state(line, previous)
        if previous is None and state is None:
            plain.append(line)
            continue
        if plain:
            pieces.append(_sanitize_plain("\n".join(plain)))
            plain = []
        pieces.append(line)
    if plain:
        pieces.append(_sanitize_plain("\n".join(plain)))
    return "\n".join(pieces)
