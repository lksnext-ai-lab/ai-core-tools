"""Tool naming for A2A connections (plan.md AD-10). Pure; step_013 extends this module."""

from __future__ import annotations

import re
import unicodedata

TOOL_NAME_PREFIX = "a2a_"
TOOL_NAME_MAX_LEN = 64
_FALLBACK = "agent"
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")


def tool_name_for(name: str) -> str:
    """The LangChain tool name of a connection: ``a2a_`` + the sanitized name, at most 64 chars.

    Accents are stripped (``Añadir`` -> ``Anadir``), every other character outside ``[A-Za-z0-9_-]`` (each
    run of them) becomes one ``_``, and edge underscores are trimmed. A name with no Latin letters or digits
    falls back to ``agent``. Different names can sanitize to the same tool name; the caller enforces
    uniqueness per App.
    """
    ascii_name = "".join(
        c
        for c in unicodedata.normalize("NFKD", name or "")
        if not unicodedata.combining(c)
    )
    bare = _UNSAFE.sub("_", ascii_name)
    bare = re.sub(r"_+", "_", bare).strip("_") or _FALLBACK
    return (TOOL_NAME_PREFIX + bare)[:TOOL_NAME_MAX_LEN]
