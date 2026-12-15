"""Shared fixtures for the A2A client unit tests."""

from __future__ import annotations

import pytest
from services.a2a_client import sdk_adapter


@pytest.fixture(autouse=True)
def _capture_a2a_client_logs(caplog):
    """``utils.logger`` loggers do not propagate, so attach caplog's handler to them directly.

    Without this, ``caplog`` assertions about leaked secrets would pass vacuously.
    """
    sdk_adapter.logger.addHandler(caplog.handler)
    yield
    sdk_adapter.logger.removeHandler(caplog.handler)
