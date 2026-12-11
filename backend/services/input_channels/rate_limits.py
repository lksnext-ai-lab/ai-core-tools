"""Per-minute in-memory limiters of the webhook: channel, sender and unauthenticated error writes (AD-11).

Counters live in ``RateLimitService`` (per process, fixed one-minute window, ``<= 0`` = unlimited). Nothing here
raises ``HTTPException``: callers get a boolean.

Deciding whether a limited message gets the "too many messages" notice (one per window and conversation) is NOT
done here: ``event_registry.register`` takes that decision under the thread lock with ``thread.last_notice_at``,
which is race free across workers (an in-memory copy could not be). The counters only say "limited or not".

Keys are namespaced (``ic_channel``, ``ic_sender``, ``ic_error``, ``ic_unres``, ``ic_ipch``, ``ic_ceil``) so they
never collide with other budgets. The sender id enters the key only as a keyed hash: neither process memory nor the
limiter's logs hold external ids.

Pre-authentication IP budgets (the webhook is anonymous and every tenant arrives from a few Microsoft egress IPs).
Invariants: an attacker-chosen id NEVER allocates a limiter key; every request that a fine budget rejects still
counts toward something ``preflight`` peeks BEFORE the body is read; and one hot channel cannot spend the budget of
other channels. Hence: (1) ``preflight`` only PEEKS the per-IP ceiling and, for a well-formed id, that channel's
``(ip, public_id)`` key (peeks allocate nothing, so an over-budget real channel is refused before the body read and
the database lookup, without touching the shared ceiling); (2) a request whose channel does not resolve is charged
to ONE per-IP "unresolved" key and ALWAYS to the ceiling, so a flood of random ids trips ``preflight`` after
``limit x IP_CEILING_MULTIPLIER`` requests from that IP; (3) only after the channel resolved is
``(ip, public_id)`` charged (so only real channels allocate keys) and, when it passes, the ceiling. A 429 from the
per-channel key exists only for real channels, which already differ from the uniform 404 by design (accepted).

Preflight and unresolved 429s are deliberately NOT logged per request: there is no channel to attribute them to,
and a flood would turn into log amplification. Resolved-channel 429s are logged (``outcome=rate_limited``).
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass
from functools import cache

from services.rate_limit_service import rate_limit_service
from utils.secret_key import get_secret_key

_KEY_LABEL = b"mattin-input-channel-ratelimit-v1"
_SENDER_DIGEST_HEX = 32
# One state write per channel and error code each minute (the limiter's window), however much traffic arrives.
ERROR_WRITES_PER_MINUTE = 1


@cache
def _sender_key_material() -> bytes:
    return hmac.new(
        get_secret_key().encode("utf-8"), _KEY_LABEL, hashlib.sha256
    ).digest()


def channel_key(channel_id: int) -> str:
    return f"ic_channel:{channel_id}"


def sender_key(channel_id: int, sender_id: str) -> str:
    """``ic_sender:{channel}:{hmac(sender)}``; the same sender in two channels has two budgets."""
    message = f"{channel_id}\x1f{sender_id}".encode("utf-8", "surrogatepass")
    digest = hmac.new(_sender_key_material(), message, hashlib.sha256).hexdigest()
    return f"ic_sender:{channel_id}:{digest[:_SENDER_DIGEST_HEX]}"


@dataclass(frozen=True)
class MessageCharge:
    """What one message spent: ``limited`` tells the verdict; the flags say which counters to give back."""

    limited: bool
    sender_spent: bool
    channel_spent: bool
    channel_id: int
    sender_id: str = ""
    sender_window: int = -1
    channel_window: int = -1


def charge_message(
    channel_id: int,
    sender_id: str,
    *,
    channel_limit_per_minute: int,
    sender_limit_per_minute: int,
) -> MessageCharge:
    """Consume one message of the sender's budget and then the channel's.

    The sender goes first on purpose: a message rejected for its sender never spends the channel budget, so one
    noisy participant cannot starve the others of the same channel beyond its own per-sender limit.
    """
    sender_state = rate_limit_service.check_and_consume_key(
        sender_key(channel_id, sender_id), sender_limit_per_minute
    )
    if sender_state.exceeded:
        return MessageCharge(True, False, False, channel_id, sender_id)
    channel_state = rate_limit_service.check_and_consume_key(
        channel_key(channel_id), channel_limit_per_minute
    )
    return MessageCharge(
        channel_state.exceeded,
        True,
        not channel_state.exceeded,
        channel_id,
        sender_id,
        sender_state.window,
        channel_state.window,
    )


def refund_message(charge: MessageCharge) -> None:
    """Give back what ``charge`` spent (the registration it paid for failed and the platform will retry).

    A no-op for a counter whose window has rolled over meanwhile (see ``RateLimitService.refund_key``).
    """
    if charge.sender_spent:
        rate_limit_service.refund_key(
            sender_key(charge.channel_id, charge.sender_id), charge.sender_window
        )
    if charge.channel_spent:
        rate_limit_service.refund_key(
            channel_key(charge.channel_id), charge.channel_window
        )


# ------------------------------------------------------------------ pre-authentication IP budgets

# The ceiling is the aggregate over ALL channels of one source IP. Microsoft delivers many tenants' traffic from the
# same few IPs, so it must sit well above one channel's limit; 10 channels' worth at full rate is the point where one
# IP is clearly not a single bot's egress. It only bounds the total: the per-channel and "unresolved" budgets do the
# fine-grained work.
IP_CEILING_MULTIPLIER = 10


def _retry_after(reset_epoch: int) -> int:
    return max(1, reset_epoch - int(time.time()))


def _ceiling_limit(ip_limit: int) -> int:
    return ip_limit * IP_CEILING_MULTIPLIER if ip_limit > 0 else 0


def _channel_ip_key(ip: str, public_id: str) -> str:
    return f"ic_ipch:{ip}|{public_id}"


def preflight(ip: str, ip_limit: int, public_id: str | None = None) -> int | None:
    """Before the body is read: PEEK (never charge, never allocate) the per-IP ceiling and, when ``public_id`` is a
    well-formed id, that channel's ``(ip, public_id)`` budget.

    Returns:
        Seconds for ``Retry-After`` when a peeked budget is spent, else ``None``.
    """
    states = [rate_limit_service.peek_key(f"ic_ceil:{ip}", _ceiling_limit(ip_limit))]
    if public_id is not None:
        states.append(rate_limit_service.peek_key(_channel_ip_key(ip, public_id), ip_limit))
    spent = [s for s in states if s.exceeded]
    return _retry_after(max(s.reset_epoch for s in spent)) if spent else None


def _charge(key: str, limit: int) -> int | None:
    state = rate_limit_service.check_and_consume_key(key, limit)
    return _retry_after(state.reset_epoch) if state.exceeded else None


def charge_unresolved(ip: str, ip_limit: int) -> int | None:
    """A request whose channel did not resolve: one per-IP key at the configured limit AND the ceiling (both are
    always charged, so even a denied flood counts toward what ``preflight`` peeks).

    Returns ``Retry-After`` seconds when either budget is spent, else ``None``.
    """
    unresolved = _charge(f"ic_unres:{ip}", ip_limit)
    ceiling = _charge(f"ic_ceil:{ip}", _ceiling_limit(ip_limit))
    return unresolved if unresolved is not None else ceiling


def charge_resolved(ip: str, public_id: str, ip_limit: int) -> int | None:
    """A request for a real, enabled channel (``public_id`` is the canonical id of the RESOLVED channel, never
    raw input): ``(ip, public_id)`` at the configured limit, then (only if that passed) the ceiling.

    Returns ``Retry-After`` seconds when a budget is spent, else ``None``.
    """
    retry = _charge(_channel_ip_key(ip, public_id), ip_limit)
    return retry if retry is not None else _charge(f"ic_ceil:{ip}", _ceiling_limit(ip_limit))


def allow_error_write(channel_id: int, code: str) -> bool:
    """True at most once per minute for a ``(channel, code)``: bounds the writes unauthenticated traffic causes."""
    state = rate_limit_service.check_and_consume_key(
        f"ic_error:{channel_id}:{code}", ERROR_WRITES_PER_MINUTE
    )
    return not state.exceeded
