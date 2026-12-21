"""Shared fixtures for the tool-authorization suites."""
import logging

import pytest


@pytest.fixture
def tenuo_default_logger_level():
    """``tool_policy`` pins the "tenuo" logger (process-wide) on first use. The frozen contract suite observes
    Tenuo's own DEBUG/INFO records, so it opts into this fixture to start from the library default. The
    translator tests deliberately do NOT use it: they run with the real production pin."""
    logger = logging.getLogger("tenuo")
    saved = logger.level
    logger.setLevel(logging.NOTSET)
    try:
        yield
    finally:
        logger.setLevel(saved)


@pytest.fixture
def tool_policy_reset():
    """Forget the translator's cached engine, issuer key, once-only log flags and compiled policies."""
    from tools.middleware import tool_policy

    tool_policy.reset_for_tests()
    yield tool_policy
    tool_policy.reset_for_tests()
