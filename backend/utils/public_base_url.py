"""Neutral parsing/resolution of a public base URL taken from an environment variable.

Shared by the A2A and input channels configuration. Warnings name only the variable and the reason,
never the raw value (it may carry credentials).
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from utils.logger import get_logger

logger = get_logger(__name__)

_VALID_URL_SCHEMES = {"http", "https"}


def _reject(var_name: str, reason: str) -> None:
    logger.warning("Malformed %s (%s); ignoring", var_name, reason)


def parse_public_base_url(var_name: str) -> str | None:
    """Parse and validate a base URL env var.

    Must be ``http(s)://host[:port][/path]`` with no userinfo, query string or fragment (it is a base to
    concatenate onto). The trailing slash is stripped. Returns ``None``, with a warning that does not echo
    the value, for anything else, including an unset or empty value.
    """
    raw = os.getenv(var_name)
    if not raw:
        return None
    stripped = raw.strip().rstrip("/")
    if not stripped:
        return None
    try:
        parts = urlsplit(stripped)
        has_userinfo = (
            parts.username is not None
            or parts.password is not None
            or "@" in parts.netloc
        )
        _ = parts.port  # raises ValueError on an invalid port
    except ValueError:
        _reject(var_name, "invalid URL")
        return None
    if parts.scheme not in _VALID_URL_SCHEMES:
        _reject(var_name, "scheme must be http or https")
        return None
    if not parts.netloc or not parts.hostname:
        _reject(var_name, "missing host")
        return None
    if has_userinfo:
        _reject(var_name, "must not include credentials")
        return None
    if parts.query or parts.fragment:
        _reject(var_name, "must not include a query string or fragment")
        return None
    return stripped


def resolve_public_base_url(
    var_name: str | None, request_base_url: str | None = None
) -> str | None:
    """Resolve the public base URL: ``var_name``, then ``FRONTEND_URL``, then ``request_base_url``.

    ``var_name=None`` skips the variable (the caller already resolved it). Returns ``None`` if none are available. The trailing slash is always stripped.
    """
    configured = parse_public_base_url(var_name) if var_name else None
    if configured:
        return configured
    for candidate in (os.getenv("FRONTEND_URL"), request_base_url):
        if candidate:
            candidate = candidate.strip().rstrip("/")
            if candidate:
                return candidate
    return None
