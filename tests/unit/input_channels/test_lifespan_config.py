"""A malformed INPUT_CHANNELS_* value fails startup, naming the variable and never its value (step_015)."""

import logging

import pytest
from utils.input_channels_config import (
    InputChannelsConfigError,
    get_input_channels_config,
)

SECRET_VALUE = "super-secret-value-xyz"


@pytest.fixture(autouse=True)
def _fresh_config():
    get_input_channels_config.cache_clear()
    yield
    get_input_channels_config.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variable",
    [
        "INPUT_CHANNELS_MAX_BODY_BYTES",
        "INPUT_CHANNELS_MAX_PER_APP",
        "INPUT_CHANNELS_ENABLED",
    ],
)
async def test_lifespan_fails_on_an_invalid_value_before_any_side_effect(
    monkeypatch, caplog, variable
):
    import main

    monkeypatch.setenv(variable, SECRET_VALUE)
    monkeypatch.setattr(main, "validate_secret_key", lambda: None)
    started = []

    async def initialize_dbos():
        started.append(True)
        return False

    import scheduling.periodic_agent_task as scheduling_module

    monkeypatch.setattr(scheduling_module, "initialize_dbos", initialize_dbos)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(InputChannelsConfigError, match=variable) as caught:
        async with main.lifespan(main.app):
            pass  # pragma: no cover
    assert SECRET_VALUE not in str(caught.value)
    assert SECRET_VALUE not in caplog.text
    assert started == []
