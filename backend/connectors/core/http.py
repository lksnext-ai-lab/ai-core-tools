"""HTTP helpers shared by outbound providers (SSRF host check, Retry-After, log redaction)."""

from datetime import datetime, timezone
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


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


install_httpx_url_redaction()
