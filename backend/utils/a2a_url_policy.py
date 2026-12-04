"""Pure URL rules for admin-entered A2A card URLs (stdlib only; shared by schemas and ``card_policy``)."""

from __future__ import annotations

import urllib.parse

MAX_CARD_URL_LEN = 2048


def has_userinfo(url: str) -> bool:
    """True when the URL carries a username or password (``https://user:pw@host``)."""
    try:
        parsed = urllib.parse.urlsplit(url)
        return bool(parsed.username or parsed.password or "@" in parsed.netloc)
    except ValueError:
        return False


def normalize_card_url(url: str) -> str | None:
    """The stripped ``url`` when it is an acceptable admin-entered card URL, else ``None``.

    Rejected: empty / over 2048 chars, whitespace or control characters, a non-http(s) scheme, no host or a
    bad port, userinfo (``user:pw@``), and any query string or fragment (a query-string API key belongs in
    the API-key-in-query authentication, never in the stored URL).
    """
    text = (url or "").strip()
    if (
        not text
        or len(text) > MAX_CARD_URL_LEN
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in text)
    ):
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    if has_userinfo(text) or parts.query or parts.fragment:
        return None
    return text
