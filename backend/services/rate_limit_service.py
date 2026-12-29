"""
Rate limiting service for per-agent execution limits scoped to an app.
Uses in-memory fixed-window counters with thread-safe access.
"""
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from utils.logger import get_logger

logger = get_logger(__name__)


def _env_positive_int(name: str, default: int) -> int:
    """Parse a positive int env var; a malformed or non-positive value falls back to ``default``."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("Invalid integer for %s=%r; using default %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("%s=%s must be positive; using default %s", name, value, default)
        return default
    return value

# Hard cap on the number of distinct keys tracked by the key-namespace limiter
# (check_and_consume_key), e.g. one entry per distinct client IP hitting a
# discovery endpoint. Without a cap, an attacker rotating IPs could grow this
# dict without bound. Once the cap is reached, *new* keys share a single
# overflow bucket (still rate-limited, just coarser) instead of being tracked
# individually. Env override lets ops tune it without a code change.
DEFAULT_KEY_NAMESPACE_MAX_TRACKED_KEYS = _env_positive_int("A2A_DISCOVERY_MAX_TRACKED_KEYS", 100000)

# The shared overflow bucket (see above) gets its own, wider budget instead of
# reusing a single caller's `max_per_minute` as-is: `max_per_minute * multiplier`.
# Without this, once the tracked-key cap is reached every *distinct new* caller
# for the rest of the window would share one caller's worth of budget, which
# would effectively lock out all of them (fail-closed in the worst possible way).
# Multiplying gives the overflow bucket room proportional to how many callers it
# is expected to absorb, while still being bounded (fail-closed by design, not
# unlimited). Env override lets ops tune it without a code change.
DEFAULT_KEY_NAMESPACE_OVERFLOW_MULTIPLIER = _env_positive_int("A2A_DISCOVERY_OVERFLOW_MULTIPLIER", 100)

# Sentinel key used once the per-key-namespace tracked-key cap is reached.
_OVERFLOW_KEY = "__overflow__"


@dataclass
class RateLimitState:
    """Rate limit state for a request budget."""
    remaining: int
    reset_epoch: int
    limit: int
    exceeded: bool = False
    window: int = -1  # keyed namespace: id of the window the call was counted in (for ``refund_key``)


class RateLimitService:
    """
    Thread-safe in-memory rate limiter using fixed-window approach.
    Each app-agent pair has a separate counter that resets every minute.
    """
    
    def __init__(
        self,
        key_namespace_max_tracked_keys: int = DEFAULT_KEY_NAMESPACE_MAX_TRACKED_KEYS,
        key_namespace_overflow_multiplier: int = DEFAULT_KEY_NAMESPACE_OVERFLOW_MULTIPLIER,
    ):
        # (app_id, agent_id) -> {window_start_epoch_minute, count}
        self._counters: dict[tuple[int, int], dict[str, int]] = {}
        self._lock = threading.RLock()
        self._cleanup_threshold = 100  # Clean up when we have this many counters
        self._cleanup_last_run_minute: int | None = None

        # Separate namespace for arbitrary string keys (e.g. per-IP discovery limits),
        # with its OWN lock so this traffic can never contend with, block, or in any
        # way interact with the per-agent `_lock`/`_counters` above.
        #
        # Unlike `_counters` (one window_start per app-agent pair, swept entry-by-entry),
        # all keys in this namespace share a single global window. On rollover the
        # whole dict is replaced in O(1) (the old dict is simply dropped and garbage
        # collected), instead of scanning every entry — so cleanup cost is paid at
        # most once per window, not once per insert. Memory is further bounded by
        # `_key_namespace_max_tracked_keys`: once that many distinct keys are seen in
        # a window, any *new* key is folded into a shared overflow bucket (still
        # rate-limited, just coarser, with its own wider budget — see
        # `_key_namespace_overflow_multiplier`) rather than growing the dict without
        # bound.
        #
        # The window boundary is tracked with `time.monotonic()`, not `time.time()`:
        # this namespace's fixed-window rollover must never jump backwards or skip
        # forward because of a wall-clock adjustment (NTP sync, DST, manual change).
        # `reset_epoch`/`Retry-After` shown to callers are still computed from
        # `time.time()`, since those are wall-clock values callers compare against.
        self._key_lock = threading.RLock()
        self._key_namespace_max_tracked_keys = key_namespace_max_tracked_keys
        self._key_namespace_overflow_multiplier = max(1, key_namespace_overflow_multiplier)
        self._key_window_start = int(time.monotonic() // 60)
        self._key_counts: dict[str, int] = {}
        # Per-namespace (key prefix before ":") bookkeeping: tracked-key counts and overflow-warning flags.
        self._key_ns_tracked: dict[str, int] = {}
        self._key_overflow_logged_ns: set[str] = set()
        self._key_overflow_denied_count = 0

    def check_and_consume_for_agent(
        self, app_id: int, agent_id: int, max_per_minute: int
    ) -> RateLimitState:
        """Check and consume the per-minute budget for one agent in an app."""
        if max_per_minute <= 0:
            # Unlimited - return a state indicating no limits
            return RateLimitState(
                remaining=-1,  # -1 indicates unlimited
                reset_epoch=int(time.time()) + 60,
                limit=max_per_minute
            )
        
        current_time = time.time()
        current_minute = int(current_time // 60)
        counter_key = (app_id, agent_id)
        
        with self._lock:
            # Get or create counter for this app-agent pair.
            if counter_key not in self._counters:
                self._counters[counter_key] = {
                    'window_start': current_minute,
                    'count': 0
                }
            
            counter = self._counters[counter_key]
            
            # Reset window if we're in a new minute
            if counter['window_start'] < current_minute:
                counter['window_start'] = current_minute
                counter['count'] = 0
            
            # Check if we can make the request
            if counter['count'] >= max_per_minute:
                # Rate limit exceeded
                reset_epoch = (current_minute + 1) * 60  # Next minute
                return RateLimitState(
                    remaining=0,
                    reset_epoch=reset_epoch,
                    limit=max_per_minute,
                    exceeded=True,
                )
            
            # Consume one request
            counter['count'] += 1
            
            # Cleanup old entries at most once per minute when the map is large.
            self._cleanup_if_needed()
            
            # Calculate remaining requests
            remaining = max_per_minute - counter['count']
            reset_epoch = (current_minute + 1) * 60  # Next minute
            
            return RateLimitState(
                remaining=remaining,
                reset_epoch=reset_epoch,
                limit=max_per_minute
            )
    
    def check_and_consume_key(self, key: str, max_per_minute: int) -> RateLimitState:
        """
        Check if an arbitrary string key can make a request and consume one if allowed.

        This uses a separate counter namespace (own lock, own dict) from
        the agent execution counters, so callers such as the A2A discovery
        limiter (per client IP) can never drain, collide with, or contend on the lock
        for an app's `agent_rate_limit` budget.

        Unlike the per-app counters, every key in this namespace shares one global
        fixed window: on rollover the whole counts dict is replaced in O(1) rather
        than scanned entry-by-entry, so the only per-window cost is the eventual
        garbage collection of the old dict (paid once per window, not once per call).

        To keep memory bounded against an attacker rotating through many distinct
        keys (e.g. IPs), once `_key_namespace_max_tracked_keys` distinct keys have
        been seen in the current window, any *new* key is folded into a single
        shared overflow bucket for the rest of that window. This is a deliberate
        **fail-closed** design: once the cap is reached, truly new callers get a
        coarser, shared budget rather than an unbounded individual one. That shared
        budget is not simply `max_per_minute` — scaled naively, one caller's budget
        would effectively lock out every other caller sharing the bucket for the rest
        of the window — so the overflow bucket's own budget is
        `max_per_minute * _key_namespace_overflow_multiplier`
        (`A2A_DISCOVERY_OVERFLOW_MULTIPLIER`, default 100). A WARNING that the cap was
        reached is logged at most once per window; a second WARNING, logged once at
        the *next* rollover (i.e. covering the just-ended window), reports how many
        requests the overflow bucket denied, if any.

        Args:
            key: The namespaced key identifying the caller (e.g. "a2a_discovery:1.2.3.4").
            max_per_minute: Maximum requests per minute (<= 0 = unlimited).

        Returns:
            RateLimitState with remaining count and reset time.
        """
        if max_per_minute <= 0:
            return RateLimitState(
                remaining=-1,
                reset_epoch=int(time.time()) + 60,
                limit=max_per_minute
            )

        # Window boundary uses the monotonic clock so a wall-clock jump can never
        # skip or repeat a rollover. Headers shown to callers still use time.time().
        current_minute = int(time.monotonic() // 60)
        wall_minute = int(time.time() // 60)
        reset_epoch = (wall_minute + 1) * 60

        with self._key_lock:
            # Rollover: O(1) wholesale reset instead of an O(n) per-key scan.
            if current_minute > self._key_window_start:
                if self._key_overflow_denied_count > 0:
                    logger.warning(
                        f"Rate limit key-namespace overflow bucket denied "
                        f"{self._key_overflow_denied_count} request(s) in the previous window."
                    )
                self._key_window_start = current_minute
                self._key_counts = {}
                self._key_ns_tracked = {}
                self._key_overflow_logged_ns = set()
                self._key_overflow_denied_count = 0

            # Namespace = prefix before ":". Keys without a prefix all share the default (empty) namespace, with
            # one common tracked-key cap and overflow bucket.
            namespace = key.partition(":")[0] if ":" in key else ""
            effective_key = key
            is_overflow = False
            if key not in self._key_counts and self._key_ns_tracked.get(namespace, 0) >= self._key_namespace_max_tracked_keys:
                # The cap is per namespace: a flood of keys in one namespace (e.g. anonymous IPs) folds into
                # that namespace's own overflow bucket and never exhausts another namespace's budgets.
                effective_key = _OVERFLOW_KEY if not namespace else f"{_OVERFLOW_KEY}\x00{namespace}"
                is_overflow = True
                if namespace not in self._key_overflow_logged_ns:
                    self._key_overflow_logged_ns.add(namespace)
                    logger.warning(
                        f"Rate limit key-namespace tracked-key cap "
                        f"({self._key_namespace_max_tracked_keys}) reached; "
                        f"new keys share a coarser overflow bucket for this window."
                    )

            effective_limit = (
                max_per_minute * self._key_namespace_overflow_multiplier if is_overflow else max_per_minute
            )

            count = self._key_counts.get(effective_key, 0)

            if count >= effective_limit:
                if is_overflow:
                    self._key_overflow_denied_count += 1
                return RateLimitState(
                    remaining=0,
                    reset_epoch=reset_epoch,
                    limit=effective_limit,
                    exceeded=True,
                    window=self._key_window_start,
                )

            count += 1
            if effective_key not in self._key_counts and not is_overflow:
                self._key_ns_tracked[namespace] = self._key_ns_tracked.get(namespace, 0) + 1
            self._key_counts[effective_key] = count

            return RateLimitState(
                remaining=effective_limit - count,
                reset_epoch=reset_epoch,
                limit=effective_limit,
                window=self._key_window_start,
            )

    def peek_key(self, key: str, max_per_minute: int) -> RateLimitState:
        """Report whether ``key`` has spent its budget WITHOUT consuming it or allocating any state.

        For coarse pre-checks that must not let a caller create tracked keys. A key that is not tracked (or whose
        window has rolled over) has spent nothing. ``max_per_minute <= 0`` = unlimited.
        """
        reset_epoch = (int(time.time() // 60) + 1) * 60
        if max_per_minute <= 0:
            return RateLimitState(remaining=-1, reset_epoch=reset_epoch, limit=max_per_minute)
        with self._key_lock:
            fresh = int(time.monotonic() // 60) > self._key_window_start
            count = 0 if fresh else self._key_counts.get(key, 0)
        return RateLimitState(
            remaining=max(0, max_per_minute - count),
            reset_epoch=reset_epoch,
            limit=max_per_minute,
            exceeded=count >= max_per_minute,
        )

    def refund_key(self, key: str, window: int) -> None:
        """Give back one unit of ``key`` consumed in ``window`` (``RateLimitState.window``).

        A no-op when that window has rolled over (the unit belongs to a window that no longer exists) or the key
        is not tracked: it never allocates, and never goes below zero.
        """
        with self._key_lock:
            count = self._key_counts.get(key, 0)
            if window == self._key_window_start and count > 0:
                self._key_counts[key] = count - 1

    def reset_for_tests(self) -> None:
        """Drop every counter (per-agent and keyed). Test isolation only."""
        with self._lock:
            self._counters = {}
            self._cleanup_last_run_minute = None
        with self._key_lock:
            self._key_counts = {}
            self._key_ns_tracked = {}
            self._key_overflow_logged_ns = set()
            self._key_overflow_denied_count = 0

    def _cleanup_if_needed(self):
        """Clean up stale app-agent counters at most once per minute."""
        current_minute = int(time.time() // 60)
        if (
            self._cleanup_last_run_minute is not None
            and current_minute <= self._cleanup_last_run_minute
        ):
            return
        if len(self._counters) <= self._cleanup_threshold:
            return

        self._cleanup_last_run_minute = current_minute
        stale_counters = []
        
        for counter_key, counter in self._counters.items():
            # Remove entries older than 2 minutes
            if counter['window_start'] < current_minute - 1:
                stale_counters.append(counter_key)
        
        for counter_key in stale_counters:
            del self._counters[counter_key]

    def get_app_agent_usage_stats(
        self, app_id: int, max_per_minute: int
    ) -> list[dict[str, Any]]:
        """Return current-window usage for agents with activity in an app."""
        if max_per_minute <= 0:
            return []

        current_time = time.time()
        current_minute = int(current_time // 60)
        reset_in_seconds = max(
            0, (current_minute + 1) * 60 - int(current_time)
        )
        agent_stats = []

        with self._lock:
            for (tracked_app_id, agent_id), counter in self._counters.items():
                if tracked_app_id != app_id:
                    continue
                if counter["window_start"] < current_minute:
                    counter["window_start"] = current_minute
                    counter["count"] = 0

                current_usage = counter["count"]
                if current_usage == 0:
                    continue

                agent_stats.append({
                    "agent_id": agent_id,
                    "usage_percentage": round(
                        (current_usage / max_per_minute) * 100, 1
                    ),
                    "current_usage": current_usage,
                    "limit": max_per_minute,
                    "remaining": max(0, max_per_minute - current_usage),
                    "reset_in_seconds": reset_in_seconds,
                    "is_over_limit": current_usage > max_per_minute,
                })

        return sorted(
            agent_stats,
            key=lambda stats: (-stats["current_usage"], stats["agent_id"]),
        )
# Global instance
rate_limit_service = RateLimitService()
