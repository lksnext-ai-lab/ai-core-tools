"""Provider connection test (FR-4): only a fixed status ever leaves this module."""

from __future__ import annotations

import asyncio

from connectors.core.contracts import InboundProvider
from connectors.core.inbound_types import ConnectionTestStatus, InboundScope
from connectors.core.settings import InboundSettingsBase, read_credentials
from connectors.registry import find_input_provider
from models.input_channel import InputChannel
from services.input_channels import api_errors as codes
from services.input_channels.api_errors import InputChannelError
from services.input_channels.config_change import parse_settings
from utils.logger import get_logger

logger = get_logger(__name__)

# Overall budget of one provider test (the provider has its own finer timeouts; this is the backstop).
TEST_TIMEOUT_S = 30.0


async def run_connection_test(
    provider: InboundProvider,
    settings: InboundSettingsBase,
    scope: InboundScope | None = None,
) -> ConnectionTestStatus:
    """Run ``provider.test_connection``; a timeout or any unexpected failure is reported as ``NETWORK_ERROR``.

    The provider's result carries a status only. Exceptions are logged by class name (their text could carry
    configuration or secrets) and are never propagated.
    """
    try:
        async with asyncio.timeout(TEST_TIMEOUT_S):
            result = await provider.test_connection(settings, scope)
    except Exception as exc:  # noqa: BLE001 - nothing from a provider may leak
        logger.warning("Input channel connection test crashed: %s", type(exc).__name__)
        return ConnectionTestStatus.NETWORK_ERROR
    status = getattr(result, "status", None)
    return (
        status
        if isinstance(status, ConnectionTestStatus)
        else ConnectionTestStatus.NETWORK_ERROR
    )


def plan_stored_test(
    channel: InputChannel,
) -> tuple[InboundProvider, InboundSettingsBase]:
    """Provider and typed settings of a stored channel, ready for a test (pure: no database, no network).

    Raises:
        InputChannelError: ``UNKNOWN_PROVIDER`` (key no longer registered), ``CREDENTIALS_REQUIRED`` (none stored)
            or ``INVALID_CONFIG``.
    """
    provider = find_input_provider(channel.provider_key)
    if provider is None:
        raise InputChannelError(codes.UNKNOWN_PROVIDER)
    credentials = read_credentials(channel.credentials)
    if not credentials:
        raise InputChannelError(codes.CREDENTIALS_REQUIRED)
    return provider, parse_settings(
        channel.provider_key, channel.public_config, credentials
    )
