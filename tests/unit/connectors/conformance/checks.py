"""Provider-neutral conformance checks: ``check_*(provider, env)`` raise ``AssertionError`` on violation.

The checks live in ``outbound_checks`` and ``inbound_checks``; this module keeps the helpers they share, re-exports
every check (so ``checks.check_x`` keeps working) and defines ``DIRECTION_CHECKS``: the checks every provider
declaring a direction must pass. Shared helpers live in ``_support``.
"""

import inspect
from collections.abc import Callable
from typing import Any

from connectors.core.contracts import Direction

from ._support import BLOCKED_ADDRESSES, EVIL_URL, PUBLIC_IPS, expect_raises  # noqa: F401
from .env import ConformanceEnv
from .inbound_checks import *
from .inbound_checks import INBOUND_CHECKS, check_unconfigured_secret_fails_closed  # noqa: F401
from .inbound_fixtures import example_settings  # noqa: F401
from .outbound_checks import *
from .outbound_checks import OUTBOUND_CHECKS, make_request, make_view  # noqa: F401


async def run_check(check: Callable[..., Any], provider: object, env: ConformanceEnv) -> None:
    result = check(provider, env)
    if inspect.isawaitable(result):
        await result
    env.assert_no_dns_attempts()  # fail-closed provider code swallows the tripwire's own exception



DIRECTION_CHECKS: dict[Direction, tuple[Callable[..., Any], ...]] = {
    Direction.OUTBOUND: OUTBOUND_CHECKS,
    Direction.INBOUND: INBOUND_CHECKS,
}
