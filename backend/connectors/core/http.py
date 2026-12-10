"""HTTP helpers shared by outbound providers (SSRF host check, Retry-After, log redaction)."""

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from utils.log_redaction import install_httpx_url_redaction
from utils.ssrf_guard import is_blocked_ip, pinned_async_transport, resolve_host


def pinned_client(timeout: float, *, connect_timeout: float = 5.0) -> httpx.AsyncClient:
    """Build the outbound HTTP client: pinned SSRF transport, no proxy env, no redirects.

    Webhook URLs are bearer credentials, so redirects are never followed.
    """
    return httpx.AsyncClient(
        transport=pinned_async_transport(),
        timeout=httpx.Timeout(timeout, connect=connect_timeout),
        follow_redirects=False,
        trust_env=False,
    )


def ensure_public_host(hostname: str, label: str) -> None:
    """Reject hosts that do not resolve or resolve to a non-public address (SSRF guard)."""
    try:
        addresses = resolve_host(hostname)
    except OSError as exc:
        raise ValueError(f"{label} host could not be resolved") from exc
    if not addresses:
        raise ValueError(f"{label} host could not be resolved")
    if any(is_blocked_ip(address) for address in addresses):
        raise ValueError(f"{label} URL cannot target a private or reserved network")


MAX_RETRY_AFTER_S = 86_400.0  # same ceiling as the outbound delivery processor clamp


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header: ``None`` when absent/invalid, else in ``[0, MAX_RETRY_AFTER_S]``."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=UTC)
            seconds = (target - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds):
        return None
    return min(max(0.0, seconds), MAX_RETRY_AFTER_S)


install_httpx_url_redaction()
