"""Sender attribution for shared (group / channel) conversations (FR-17, AD-12).

Pure functions. The display name is attacker-controlled personal data: it is sanitised to a single safe
line, never logged, and only ever reaches the agent inside the message text.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from dataclasses import dataclass, field

from connectors.core.inbound_types import ConversationKind
from utils.secret_key import get_secret_key

MAX_NAME_CHARS = 64
ELLIPSIS = "\u2026"
PSEUDONYM_HEX_LENGTH = 6
_PSEUDONYM_KEY_LABEL = b"mattin-input-channel-pseudonym-v1"
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_SPACE_CATEGORIES = frozenset({"Zl", "Zp"})
_REMOVED_CHARS = frozenset("[]<>`*_#|\\{}")
_LONE_SURROGATE_RE = re.compile("[\\ud800-\\udfff]")

# Marker skeleton: characters that never show up on screen (UCD Default_Ignorable_Code_Point subset),
# plus U+2800 (braille blank) and markdown emphasis characters a reader sees through.
_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x2800, 0x2800),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_SKELETON_DROPPED_CATEGORIES = frozenset({"Mn", "Me", "Mc", "Cf"})
_SKELETON_DROPPED_CHARS = frozenset("*_~")
_SKELETON_MAX_EXPANSION = 4
_SKELETON_FILLER = "\ufffd"
# UTS #39 subset (applied after NFKD + casefold): look-alikes of "sender", "participant", hex digits,
# ":" and "-".
_CONFUSABLES = {
    **dict.fromkeys("\u0435\u04bd\u1d07\u1971\u13ac\uab7c", "e"),
    **dict.fromkeys("\u0455\ua731\u13da\uabaa", "s"),
    **dict.fromkeys("\u0501\u1d05", "d"),
    **dict.fromkeys("\u0433\u0280\ua783", "r"),
    **dict.fromkeys("\u0578\u057c\u0274", "n"),
    **dict.fromkeys("\u0456\u0131", "i"),
    "\u0430": "a",
    "\u0441": "c",
    "\u0440": "p",
    "\u043e": "o",
    **dict.fromkeys("\ua789\u2236\u02d0\u0589\u02f8\u2982\ufe53\u05c3\u205a=", ":"),
    **dict.fromkeys(
        "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d", "-"
    ),
}
_OPENING_BRACKETS = (
    "[\u3010\u27e6\u3014\u2045\u3016\u301a\u2772\u27ec\u298b\u3018\u27ea\u2983"
    "\u27e8\u300c("
)
_CLOSING_BRACKETS = (
    "]\u3011\u27e7\u3015\u2046\u3017\u301b\u2773\u27ed\u298c\u3019\u27eb\u2984"
    "\u27e9\u300d)"
)
# Square-like brackets are dropped from display names; round ones stay (common in real names).
_NAME_REMOVED_BRACKETS = frozenset(
    (_OPENING_BRACKETS + _CLOSING_BRACKETS).replace("(", "").replace(")", "")
)
_SENDER_MARKER_RE = re.compile(
    "([" + re.escape(_OPENING_BRACKETS) + r"])(?= *sender *:)"
)
_PSEUDONYM_SHAPE_RE = re.compile(r"participant-[0-9a-f]{6}")
# An opening "(" that precedes a marker is neutralised differently from a real bracket (whose
# replacement is "("): "(" -> U+2039, so the two outputs stay distinguishable.
_PAREN_REPLACEMENT = "\u2039"


def _is_ignorable(code: int) -> bool:
    return any(lo <= code <= hi for lo, hi in _IGNORABLE_RANGES)


def _skeleton(text: str) -> tuple[str, list[int]]:
    """Return (skeleton, index map to ``text``): what a reader would see, reduced to a canonical form.

    A character whose NFKD form is longer than 4 characters (e.g. U+FDFA) cannot be part of a marker:
    it contributes one filler character, so the skeleton stays at most 4x the input and the rest of the
    text is still scanned.
    """
    chars: list[str] = []
    index: list[int] = []
    for i, original in enumerate(text):
        pieces = (
            [original]
            if original == "\ufe53"
            else unicodedata.normalize("NFKD", original)
        )
        if len(pieces) > _SKELETON_MAX_EXPANSION:
            chars.append(_SKELETON_FILLER)
            index.append(i)
            continue
        for piece in pieces:
            if (
                _is_ignorable(ord(piece))
                or piece in _SKELETON_DROPPED_CHARS
                or unicodedata.category(piece) in _SKELETON_DROPPED_CATEGORIES
            ):
                continue
            if piece.isspace():
                chars.append(" ")
                index.append(i)
                continue
            if unicodedata.category(piece) == "Cc":
                continue
            for folded in piece.casefold():
                chars.append(_CONFUSABLES.get(folded, folded))
                index.append(i)
    return "".join(chars), index


@dataclass(frozen=True)
class AgentInput:
    text: str = field(repr=False)
    truncated: bool


def sanitize_display_name(raw: str | None) -> str:
    """Return a single-line, delimiter-safe version of a display name (possibly empty)."""
    if not raw:
        return ""
    out: list[str] = []
    for ch in unicodedata.normalize("NFKC", raw):
        category = unicodedata.category(ch)
        if ch in _REMOVED_CHARS or ch in _NAME_REMOVED_BRACKETS:
            continue
        if category in _SPACE_CATEGORIES or ch.isspace():
            out.append(" ")
        elif category not in _REMOVED_CATEGORIES:
            out.append(ch)
    name = " ".join("".join(out).split())
    if len(name) > MAX_NAME_CHARS:
        name = name[: MAX_NAME_CHARS - len(ELLIPSIS)].rstrip() + ELLIPSIS
    return name


def _pseudonym_key() -> bytes:
    return hmac.new(
        get_secret_key().encode("utf-8"), _PSEUDONYM_KEY_LABEL, hashlib.sha256
    ).digest()


def pseudonym(sender_id: str, channel_id: int) -> str:
    """Stable, non-reversible ``participant-<6 hex>`` for a sender within a channel."""
    message = json.dumps(
        [channel_id, sender_id], ensure_ascii=True, separators=(",", ":")
    )
    digest = hmac.new(
        _pseudonym_key(), message.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return f"participant-{digest[:PSEUDONYM_HEX_LENGTH]}"


def neutralize_sender_markers(text: str) -> str:
    """Replace the opening bracket of any ``[sender:`` lookalike with ``(`` (an opening ``(`` becomes ``\u2039``).

    Matching runs on a skeleton (NFKD, invisible and combining characters dropped, casefolded, common
    look-alikes mapped, ``=`` treated as ``:``) and the ORIGINAL bracket character is replaced, so nobody
    can fake another participant's turn. Ordinary text is unchanged.
    """
    skeleton, index = _skeleton(text)
    hits = {
        index[m.start()]: _PAREN_REPLACEMENT if m.group(1) == "(" else "("
        for m in _SENDER_MARKER_RE.finditer(skeleton)
    }
    if not hits:
        return text
    return "".join(hits.get(i, ch) for i, ch in enumerate(text))


def build_agent_input(
    text: str,
    kind: ConversationKind | str,
    display_name: str | None,
    sender_id: str,
    channel_id: int,
    max_input_chars: int,
) -> AgentInput:
    """Cap the text, then (group/channel only) neutralise markers and prepend ``[sender: <name>]``.

    Lone surrogates and NUL characters are dropped first: PostgreSQL text columns cannot store ``\\x00``, so one
    such message would otherwise fail its insert on every retry.
    """
    text = _LONE_SURROGATE_RE.sub("", text).replace("\x00", "")
    truncated = len(text) > max_input_chars
    body = text[:max_input_chars] if truncated else text
    if ConversationKind(kind) is ConversationKind.PERSONAL:
        return AgentInput(text=body, truncated=truncated)
    name = sanitize_display_name(display_name)
    if not name or _PSEUDONYM_SHAPE_RE.search(_skeleton(name)[0]):
        name = pseudonym(sender_id, channel_id)
    return AgentInput(
        text=f"[sender: {name}]\n{neutralize_sender_markers(body)}",
        truncated=truncated,
    )
