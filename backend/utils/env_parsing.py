"""Defensive environment-variable parsers shared by the A2A config modules.

A malformed or out-of-range value never raises: it logs one warning and falls back
to the documented default.
"""

from __future__ import annotations

import math
import os
from typing import Optional

from utils.logger import get_logger

logger = get_logger(__name__)

_TRUTHY = {"true", "1", "yes", "on"}
_FALSY = {"false", "0", "no", "off"}


def get_bool(name: str, default: bool) -> bool:
    """Parse a boolean env var; malformed values fall back to ``default`` with a warning."""
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    logger.warning("Invalid boolean for %s=%r; using default %s", name, raw, default)
    return default


def get_int(
    name: str, default: int, *, min_value: Optional[int] = None, max_value: Optional[int] = None
) -> int:
    """Parse an int env var; malformed or out-of-[``min_value``, ``max_value``] values fall back to ``default``."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        logger.warning("Invalid integer for %s=%r; using default %s", name, raw, default)
        return default
    if min_value is not None and value < min_value:
        logger.warning("%s=%s is below the minimum %s; using default %s", name, value, min_value, default)
        return default
    if max_value is not None and value > max_value:
        logger.warning("%s=%s is above the maximum %s; using default %s", name, value, max_value, default)
        return default
    return value


def get_float(
    name: str,
    default: float,
    *,
    min_value: Optional[float] = None,
    exclusive: bool = False,
    max_value: Optional[float] = None,
) -> float:
    """Parse a float env var; malformed, non-finite or out-of-range values fall back to ``default``.

    ``exclusive`` makes ``min_value`` itself invalid. A value above ``max_value`` also
    falls back to ``default``.
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        logger.warning("Invalid float for %s=%r; using default %s", name, raw, default)
        return default
    if not math.isfinite(value):
        logger.warning("Non-finite float for %s=%r; using default %s", name, raw, default)
        return default
    if min_value is not None:
        below = value <= min_value if exclusive else value < min_value
        if below:
            logger.warning(
                "%s=%s is %s the minimum %s; using default %s",
                name, value, "at or below" if exclusive else "below", min_value, default,
            )
            return default
    if max_value is not None and value > max_value:
        logger.warning("%s=%s is above the maximum %s; using default %s", name, value, max_value, default)
        return default
    return value
