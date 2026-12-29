"""Helpers shared by the conformance check modules (kept apart from ``checks`` to avoid import cycles)."""

from collections.abc import Callable
from typing import Any

PUBLIC_IPS = ("20.1.2.3",)
BLOCKED_ADDRESSES = (
    "10.0.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "fd00::1", "fe80::1",
    "::ffff:127.0.0.1",
)
EVIL_URL = "https://evil.example.net/steal"


def expect_raises(exc_type: type[BaseException], call: Callable[[], Any], what: str) -> BaseException:
    """Return the raised exception; fail (AssertionError) when nothing or something else is raised."""
    try:
        call()
    except exc_type as exc:
        return exc
    except Exception as exc:
        raise AssertionError(f"{what}: expected {exc_type.__name__}, got {type(exc).__name__}") from exc
    raise AssertionError(f"{what}: expected {exc_type.__name__}, nothing was raised")
