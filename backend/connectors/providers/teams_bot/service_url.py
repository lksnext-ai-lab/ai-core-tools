"""Validation of the Bot Connector ``serviceUrl`` before any request (token or reply) is made.

The URL comes from an authenticated but untrusted activity, and the bearer token would be sent to it: it must be an
https URL on an allowlisted host that resolves only to public addresses. The raw string is validated (not the
``urlsplit`` normalisation) so nothing the parser would silently tidy up can slip through.
"""

import asyncio
import re
from enum import StrEnum

from utils import ssrf_guard
from utils.logger import get_logger
from utils.ssrf_guard import is_blocked_ip

from connectors.providers.teams_bot.constants import (
    MAX_SERVICE_URL_LENGTH,
    SERVICE_URL_ALLOWED_HOSTS,
    SERVICE_URL_DNS_TIMEOUT_S,
)

logger = get_logger(__name__)

# https://host[:443][/path]; the path only uses unreserved characters (no %, ?, #, backslash, userinfo).
_URL_RE = re.compile(
    r"https://(?P<host>[A-Za-z0-9.-]{1,253})(?::443)?(?P<path>(?:/[A-Za-z0-9._~-]*)*)"
)


def _normalized_base(url: object) -> tuple[str, str] | None:
    """Return ``(host, base)`` for a structurally valid raw URL, else ``None``."""
    if (
        not isinstance(url, str)
        or not url.isascii()
        or len(url) > MAX_SERVICE_URL_LENGTH
    ):
        return None
    match = _URL_RE.fullmatch(url)
    if match is None:
        return None
    host = match["host"].lower()
    segments = match["path"].split("/")[1:]
    if any(segment in {".", ".."} for segment in segments):
        return None
    if host not in SERVICE_URL_ALLOWED_HOSTS:
        return None
    path = "/".join(segment for segment in segments if segment)
    return host, f"https://{host}/{path}/" if path else f"https://{host}/"


class ServiceUrlFault(StrEnum):
    """Why no base URL is available: attacker-controlled input (rejected) or an infrastructure fault (DNS)."""

    REJECTED = "rejected"
    UNRESOLVED = "unresolved"


async def check_service_url(url: str) -> str | ServiceUrlFault:
    """Validate a ``serviceUrl``: its normalised base (trailing ``/``) or the fault that stops the reply.

    Structure, allowlist and non-public addresses give ``REJECTED``; a DNS error, timeout or empty answer for an
    allowlisted host gives ``UNRESOLVED`` (transient). Nothing is requested besides the DNS lookup.
    """
    parsed = _normalized_base(url)
    if parsed is None:
        return ServiceUrlFault.REJECTED
    host, base = parsed
    try:
        async with asyncio.timeout(SERVICE_URL_DNS_TIMEOUT_S):
            # Called through the module so test harnesses can patch it.
            addresses = await ssrf_guard.resolve_host_async(host)
    except (OSError, TimeoutError):
        return ServiceUrlFault.UNRESOLVED
    if not addresses:
        return ServiceUrlFault.UNRESOLVED
    if any(is_blocked_ip(address) for address in addresses):
        logger.warning("Teams bot serviceUrl host resolves to a non-public address")
        return ServiceUrlFault.REJECTED
    return base
