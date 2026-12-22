"""
Rate limiting helpers for external agent execution endpoints.
Enforces per-agent execution limits using in-memory counters.
"""

import time
from collections.abc import MutableMapping

from fastapi import HTTPException, status
from models.app import App
from services.rate_limit_service import RateLimitState, rate_limit_service
from utils.logger import get_logger

logger = get_logger(__name__)


def apply_agent_rate_limit(
    app: App,
    agent_id: int,
    response_headers: MutableMapping[str, str],
) -> None:
    """Apply the app's per-agent execution limit and set standard rate-limit headers."""
    rate_limit = app.agent_rate_limit or 0

    if rate_limit <= 0:
        response_headers["X-RateLimit-Limit"] = "0"
        response_headers["X-RateLimit-Remaining"] = "-1"
        response_headers["X-RateLimit-Reset"] = str(int(time.time()) + 60)
        return

    state = rate_limit_service.check_and_consume_for_agent(
        app.app_id, agent_id, rate_limit
    )
    response_headers["X-RateLimit-Limit"] = str(state.limit)
    response_headers["X-RateLimit-Remaining"] = str(max(0, state.remaining))
    response_headers["X-RateLimit-Reset"] = str(state.reset_epoch)

    if state.exceeded:
        retry_after = max(1, state.reset_epoch - int(time.time()))
        logger.info(
            "Rate limit exceeded for app %s agent %s: %s requests per minute",
            app.app_id,
            agent_id,
            rate_limit,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded. Maximum {rate_limit} requests per minute allowed.",
            headers={
                "Retry-After": str(retry_after),
                "X-RateLimit-Limit": str(state.limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(state.reset_epoch),
            },
        )

    logger.debug(
        "Rate limit check passed for app %s agent %s: %s remaining",
        app.app_id,
        agent_id,
        state.remaining,
    )


class RateLimitExceededError(HTTPException):
    """429 raised by :func:`enforce_keyed_rate_limit`; carries an optional machine-readable ``error_code``."""

    def __init__(
        self, detail: str, headers: dict[str, str], error_code: str | None = None
    ):
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers=headers,
        )
        self.error_code = error_code


def enforce_keyed_rate_limit(
    key: str, limit_per_minute: int, error_code: str | None = None
) -> RateLimitState:
    """Consume one request of a per-minute budget identified by ``key``.

    Fail-closed: any unexpected error propagates and rejects the request. In-memory, per worker process.
    A ``limit_per_minute`` <= 0 means unlimited.

    Args:
        key: Namespaced budget key, e.g. ``a2a_client_admin:{app_id}:{user_id}``.
        limit_per_minute: Maximum requests per minute for this key.
        error_code: Optional code added to the 429 body by routes using ``app_error_route``.

    Returns:
        The caller's state when the budget is not spent.

    Raises:
        RateLimitExceededError: 429 with ``Retry-After`` / ``X-RateLimit-*`` headers when the budget is spent.
    """
    state = rate_limit_service.check_and_consume_key(key, limit_per_minute)
    if not state.exceeded:
        return state
    namespace = key.partition(":")[0]
    logger.info(
        "Rate limit exceeded for namespace '%s': %s requests per minute",
        namespace,
        limit_per_minute,
    )
    raise RateLimitExceededError(
        detail=f"Rate limit exceeded. Maximum {limit_per_minute} requests per minute allowed.",
        headers={
            "Retry-After": str(max(1, state.reset_epoch - int(time.time()))),
            "X-RateLimit-Limit": str(state.limit),
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(state.reset_epoch),
        },
        error_code=error_code,
    )
