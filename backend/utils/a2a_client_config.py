"""Centralized A2A *client* (outbound Agent2Agent) environment configuration.

See plan.md AD-6. Mirrors ``utils/a2a_config.py``: a frozen :class:`A2AClientConfig`
plus a process-wide cached :func:`get_a2a_client_config`. Numbers and booleans are
parsed defensively (a malformed value logs a warning and falls back to the default).
The one exception is ``A2A_CLIENT_ALLOWED_PRIVATE_HOSTS``: a malformed entry raises
:class:`A2AClientConfigError` so a typo can never silently widen or drop the SSRF
allowlist; the lifespan hook lets it fail startup.

Tests that mutate env vars between cases must call ``get_a2a_client_config.cache_clear()``.
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from functools import lru_cache

from utils.env_parsing import get_bool, get_float, get_int
from utils.logger import get_logger
from utils.ssrf_guard import SsrfPolicy, is_hard_blocked_network

logger = get_logger(__name__)

_ALLOWLIST_VAR = "A2A_CLIENT_ALLOWED_PRIVATE_HOSTS"
_HOSTNAME_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
# A label that is a decimal or 0x-hex number: a hostname made only of these is an
# IPv4-ish form (``1.2.3``, ``10``, ``10.0.0.0x1``) some resolvers expand to an address.
_NUMERIC_LABEL = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")

# Upper bounds for the seconds fields; larger values are clamped with a warning.
_MAX_CONNECT_TIMEOUT_S = 60.0
_MAX_CARD_TIMEOUT_S = 60.0
_MAX_CALL_TIMEOUT_S = 900.0
_MAX_CANCEL_TIMEOUT_S = 60.0
_MAX_RECEIVE_BUDGET_S = 300.0
# Delegation depth cap; kept well below ``a2a_hops.MAX_HOP`` so a capped inbound hop always exceeds it.
_MAX_HOPS_LIMIT = 100

# Address space in which an allowlist entry is expected (private/shared/documentation).
_EXPECTED_ALLOWLIST_SPACE = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "198.18.0.0/15",
        "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "fc00::/7", "2001:db8::/32",
    )
)

_MB = 1024 * 1024

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class A2AClientConfigError(ValueError):
    """Raised for a malformed ``A2A_CLIENT_ALLOWED_PRIVATE_HOSTS`` entry (fails startup)."""


def _is_valid_hostname(entry: str) -> bool:
    """RFC-1123 hostname: labels ``[a-z0-9-]{1,63}``, no edge hyphens, <= 253 chars, not IPv4-ish."""
    if not entry or len(entry) > 253:
        return False
    labels = entry.split(".")
    if not all(_HOSTNAME_LABEL.match(label) for label in labels):
        return False
    # Every label numeric/hex (e.g. 999.1.1.1, 1.2.3, 10, 10.0.0.0x1) is an address-like typo.
    return not all(_NUMERIC_LABEL.match(label) for label in labels)


def parse_private_allowlist(raw: str) -> tuple[frozenset[str], tuple[IPNetwork, ...]]:
    """Parse ``A2A_CLIENT_ALLOWED_PRIVATE_HOSTS``.

    Comma-separated; entries are stripped and empties skipped. An entry with ``/``
    is a strict CIDR; an IP literal becomes a /32 or /128; anything else must be an
    RFC-1123 hostname (lower-cased). Wildcards, schemes, ports and paths are rejected.

    A listed hostname trusts its own DNS: it may resolve (and rebind) to any private address that is not
    hard-blocked; hard-blocked ranges (metadata, link-local, ...) are blocked for every entry. A CIDR entry
    only permits addresses inside that network.

    Raises:
        A2AClientConfigError: for any invalid entry, naming it.
    """
    hosts: set[str] = set()
    networks: list[IPNetwork] = []
    for part in (raw or "").split(","):
        entry = part.strip()
        if not entry:
            continue
        if "%" in entry:  # IPv6 zone ids are never meaningful here.
            raise A2AClientConfigError(f"{_ALLOWLIST_VAR}: invalid entry {entry!r}")
        if "/" in entry:
            try:
                networks.append(ipaddress.ip_network(entry, strict=True))
            except ValueError as exc:
                raise A2AClientConfigError(f"{_ALLOWLIST_VAR}: invalid entry {entry!r}") from exc
            continue
        try:
            ip = ipaddress.ip_address(entry)
        except ValueError:
            host = entry.lower()
            if not _is_valid_hostname(host):
                raise A2AClientConfigError(f"{_ALLOWLIST_VAR}: invalid entry {entry!r}") from None
            hosts.add(host)
        else:
            networks.append(ipaddress.ip_network(f"{ip}/{ip.max_prefixlen}"))
    return frozenset(hosts), tuple(networks)


@dataclass(frozen=True)
class A2AClientConfig:
    """Resolved A2A client configuration (AD-6). Immutable; use get_a2a_client_config()."""

    enabled: bool
    allowed_private_hosts: frozenset[str]
    allowed_private_networks: tuple[IPNetwork, ...]
    ssrf_policy: SsrfPolicy
    max_hops: int
    connect_timeout_s: float
    card_timeout_s: float
    card_max_bytes: int
    call_timeout_s: float
    cancel_timeout_s: float
    max_response_bytes: int
    max_result_chars: int
    max_concurrent_calls: int
    admin_rate_limit_per_minute: int
    send_max_files: int
    send_max_file_bytes: int
    send_max_total_bytes: int
    receive_max_files: int
    receive_max_file_bytes: int
    receive_max_total_bytes: int
    receive_time_budget_s: float


@lru_cache(maxsize=1)
def get_a2a_client_config() -> A2AClientConfig:
    """Return the process-wide A2A client config, reading env vars once (cached).

    Raises:
        A2AClientConfigError: if ``A2A_CLIENT_ALLOWED_PRIVATE_HOSTS`` has a malformed entry.

    Tests that change env vars must call ``get_a2a_client_config.cache_clear()`` first.
    """
    hosts, networks = parse_private_allowlist(os.getenv(_ALLOWLIST_VAR, ""))
    policy = SsrfPolicy(
        allowed_private_hosts=hosts,
        allowed_private_networks=networks,
        allowed_schemes=("https", "http"),
        plain_http_only_for_allowlisted=True,
    )
    call_timeout_s = _clamped_seconds("A2A_CLIENT_CALL_TIMEOUT_S", 120.0, _MAX_CALL_TIMEOUT_S)
    connect_timeout_s = _clamped_seconds("A2A_CLIENT_CONNECT_TIMEOUT_S", 5.0, _MAX_CONNECT_TIMEOUT_S)
    card_timeout_s = _clamped_seconds("A2A_CLIENT_CARD_TIMEOUT_S", 10.0, _MAX_CARD_TIMEOUT_S)
    if connect_timeout_s > call_timeout_s:
        logger.warning(
            "A2A_CLIENT_CONNECT_TIMEOUT_S=%s exceeds A2A_CLIENT_CALL_TIMEOUT_S=%s; clamping", connect_timeout_s, call_timeout_s
        )
        connect_timeout_s = call_timeout_s
    if card_timeout_s > call_timeout_s:
        logger.warning(
            "A2A_CLIENT_CARD_TIMEOUT_S=%s exceeds A2A_CLIENT_CALL_TIMEOUT_S=%s; clamping", card_timeout_s, call_timeout_s
        )
        card_timeout_s = call_timeout_s
    return A2AClientConfig(
        enabled=get_bool("A2A_CLIENT_ENABLED", True),
        allowed_private_hosts=hosts,
        allowed_private_networks=networks,
        ssrf_policy=policy,
        # 0 = no outbound delegation at all.
        max_hops=get_int("A2A_CLIENT_MAX_HOPS", 5, min_value=0, max_value=_MAX_HOPS_LIMIT),
        connect_timeout_s=connect_timeout_s,
        card_timeout_s=card_timeout_s,
        card_max_bytes=get_int("A2A_CLIENT_CARD_MAX_KB", 256, min_value=1) * 1024,
        call_timeout_s=call_timeout_s,
        cancel_timeout_s=_clamped_seconds("A2A_CLIENT_CANCEL_TIMEOUT_S", 10.0, _MAX_CANCEL_TIMEOUT_S),
        max_response_bytes=get_int("A2A_CLIENT_MAX_RESPONSE_MB", 140, min_value=1) * _MB,
        max_result_chars=get_int("A2A_CLIENT_MAX_RESULT_CHARS", 20000, min_value=1),
        # 0 = unlimited.
        max_concurrent_calls=get_int("A2A_CLIENT_MAX_CONCURRENT_CALLS", 16, min_value=0),
        # 0 = unlimited; negatives fall back to the default.
        admin_rate_limit_per_minute=get_int("A2A_CLIENT_ADMIN_RATE_LIMIT_PER_MINUTE", 10, min_value=0),
        send_max_files=get_int("A2A_CLIENT_SEND_MAX_FILES", 5, min_value=0),
        send_max_file_bytes=get_int("A2A_CLIENT_SEND_MAX_FILE_BYTES", 10 * _MB, min_value=1),
        send_max_total_bytes=get_int("A2A_CLIENT_SEND_MAX_TOTAL_BYTES", 20 * _MB, min_value=1),
        receive_max_files=get_int("A2A_CLIENT_RECEIVE_MAX_FILES", 10, min_value=0),
        receive_max_file_bytes=get_int("A2A_CLIENT_RECEIVE_MAX_FILE_BYTES", 50 * _MB, min_value=1),
        receive_max_total_bytes=get_int("A2A_CLIENT_RECEIVE_MAX_TOTAL_BYTES", 100 * _MB, min_value=1),
        receive_time_budget_s=_clamped_seconds("A2A_CLIENT_RECEIVE_TIME_BUDGET_S", 30.0, _MAX_RECEIVE_BUDGET_S),
    )


def _clamped_seconds(name: str, default: float, max_value: float) -> float:
    """Parse a seconds env var (> 0, finite) and clamp it to ``max_value`` with a warning."""
    value = get_float(name, default, min_value=0.0, exclusive=True)
    if value > max_value:
        logger.warning("%s=%s is above the maximum %s; clamping", name, value, max_value)
        return max_value
    return value


def _is_over_broad(network: IPNetwork) -> bool:
    """True for a network that is suspiciously wide or reaches public (global) addresses."""
    min_prefix = 8 if network.version == 4 else 16
    if network.prefixlen < min_prefix:
        return True
    return not (
        is_hard_blocked_network(network)
        or any(c.version == network.version and network.subnet_of(c) for c in _EXPECTED_ALLOWLIST_SPACE)
    )


def _warn_if_call_exceeds_run_timeout(cfg: A2AClientConfig, run_timeout_s: float | None) -> None:
    """One WARNING when a single call may outlast the agent-run timeout (the turn guard would cut it)."""
    if run_timeout_s is not None and cfg.call_timeout_s >= run_timeout_s:
        logger.warning(
            "A2A_CLIENT_CALL_TIMEOUT_S=%s is not below AICT_AGENT_RUN_TIMEOUT_SECONDS=%s: late calls are "
            "ended early to fit the turn",
            cfg.call_timeout_s,
            run_timeout_s,
        )


def log_effective_a2a_client_config(cfg: A2AClientConfig, run_timeout_s: float | None = None) -> None:
    """Log the effective config once at INFO, plus a WARNING per useless allowlist network.

    A listed network whose first and last addresses are both hard-blocked (e.g.
    ``127.0.0.0/8``) can never be allowed and has no effect. No secrets are logged.
    """
    logger.info(
        "A2A client: enabled=%s allowed_private_hosts=%s allowed_private_networks=%s max_hops=%s "
        "connect_timeout_s=%s card_timeout_s=%s card_max_bytes=%s call_timeout_s=%s cancel_timeout_s=%s "
        "max_response_bytes=%s max_result_chars=%s max_concurrent_calls=%s admin_rate_limit_per_minute=%s "
        "send(files=%s file_bytes=%s total_bytes=%s) receive(files=%s file_bytes=%s total_bytes=%s budget_s=%s)",
        cfg.enabled,
        sorted(cfg.allowed_private_hosts),
        [str(n) for n in cfg.allowed_private_networks],
        cfg.max_hops,
        cfg.connect_timeout_s,
        cfg.card_timeout_s,
        cfg.card_max_bytes,
        cfg.call_timeout_s,
        cfg.cancel_timeout_s,
        cfg.max_response_bytes,
        cfg.max_result_chars,
        cfg.max_concurrent_calls,
        cfg.admin_rate_limit_per_minute,
        cfg.send_max_files,
        cfg.send_max_file_bytes,
        cfg.send_max_total_bytes,
        cfg.receive_max_files,
        cfg.receive_max_file_bytes,
        cfg.receive_max_total_bytes,
        cfg.receive_time_budget_s,
    )
    for network in cfg.allowed_private_networks:
        if is_hard_blocked_network(network):
            logger.warning(
                "%s entry %s only covers always-blocked address space (loopback/link-local/metadata/"
                "multicast/reserved); it has no effect",
                _ALLOWLIST_VAR,
                network,
            )
        elif _is_over_broad(network):
            logger.warning(
                "%s entry %s is over-broad (very wide or reaching public addresses); it permits every "
                "non-hard-blocked private address inside it",
                _ALLOWLIST_VAR,
                network,
            )
    _warn_if_call_exceeds_run_timeout(cfg, run_timeout_s)
    if cfg.max_concurrent_calls == 0:
        logger.warning("A2A_CLIENT_MAX_CONCURRENT_CALLS=0: concurrent remote calls are unlimited (protection off)")
    if cfg.admin_rate_limit_per_minute == 0:
        logger.warning("A2A_CLIENT_ADMIN_RATE_LIMIT_PER_MINUTE=0: admin rate limit is off (unlimited)")
    if cfg.send_max_file_bytes > cfg.send_max_total_bytes:
        logger.warning("A2A_CLIENT_SEND_MAX_FILE_BYTES exceeds A2A_CLIENT_SEND_MAX_TOTAL_BYTES; the total cap binds")
    if cfg.receive_max_file_bytes > cfg.receive_max_total_bytes:
        logger.warning(
            "A2A_CLIENT_RECEIVE_MAX_FILE_BYTES exceeds A2A_CLIENT_RECEIVE_MAX_TOTAL_BYTES; the total cap binds"
        )
    if cfg.receive_max_total_bytes * 4 // 3 > cfg.max_response_bytes:
        logger.warning(
            "A2A_CLIENT_RECEIVE_MAX_TOTAL_BYTES (x4/3 for base64) exceeds A2A_CLIENT_MAX_RESPONSE_MB; "
            "large inline file responses will be refused"
        )
