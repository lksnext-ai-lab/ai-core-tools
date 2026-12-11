"""Explicit allowlisted provider registry (the only module that imports concrete providers)."""

from collections.abc import Mapping
from typing import Annotated

from pydantic import ConfigDict, Field, TypeAdapter

from connectors.core.contracts import (
    Direction,
    InboundCapabilities,
    InboundProvider,
    OutboundProvider,
)
from connectors.core.messages import JsonValue
from connectors.core.registry import ProviderRegistry
from connectors.core.settings import DestinationSettingsBase, InboundSettingsBase
from connectors.providers.teams_bot import TeamsBotProvider
from connectors.providers.teams_bot.config import TeamsBotChannelSettings
from connectors.providers.teams_workflow import TeamsWorkflowProvider
from connectors.providers.teams_workflow.config import TeamsWorkflowSettings
from connectors.providers.webhook import WebhookProvider
from connectors.providers.webhook.config import WebhookSettings

DestinationSettings = Annotated[WebhookSettings | TeamsWorkflowSettings, Field(discriminator="provider_key")]
# hide_input_in_errors is honoured only on the root validator: parse untrusted dicts through this adapter,
# not a bare TypeAdapter(DestinationSettings), so ValidationError text never echoes secrets.
DESTINATION_SETTINGS_ADAPTER: TypeAdapter[DestinationSettingsBase] = TypeAdapter(
    DestinationSettings, config=ConfigDict(hide_input_in_errors=True),
)

# Single member today: a one-element union cannot carry a ``discriminator``, so the type is used directly and a test
# (``test_input_union_members_match_providers``) requires the members to equal the settings types of the registered
# input providers. When a second provider arrives, switch to ``Annotated[A | B, Field(discriminator="provider_key")]``.
InputChannelSettings = TeamsBotChannelSettings
# The settings model already carries ``hide_input_in_errors`` (Pydantic forbids ``config`` on a BaseModel adapter).
INPUT_CHANNEL_SETTINGS_ADAPTER: TypeAdapter[InboundSettingsBase] = TypeAdapter(InputChannelSettings)

# Provider assumed for stored rows that predate the ``provider_key`` column semantics.
LEGACY_DEFAULT_PROVIDER_KEY = "teams_workflow"

_REGISTRY = ProviderRegistry({
    "teams_bot": TeamsBotProvider(),
    "teams_workflow": TeamsWorkflowProvider(),
    "webhook": WebhookProvider(),
})


def get_output_provider(provider_key: str) -> OutboundProvider:
    """Return the outbound provider or raise ``ProviderNotFoundError`` (a ``ValueError``)."""
    return _REGISTRY.get_outbound(provider_key)


def find_output_provider(provider_key: str | None) -> OutboundProvider | None:
    return _REGISTRY.find_outbound(provider_key)


def list_output_providers() -> list[OutboundProvider]:
    return _REGISTRY.list_outbound()


def list_providers(direction: Direction | None = None) -> list[object]:
    return _REGISTRY.list(direction)


def registered_keys() -> frozenset[str]:
    return _REGISTRY.keys()


def spool_attachment_provider_keys() -> tuple[str, ...]:
    return _REGISTRY.outbound_keys_where(lambda capabilities: capabilities.spooled_attachments)


def parse_destination_settings(
    provider_key: str, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
) -> DestinationSettingsBase:
    """Parse typed settings through the provider (raises ``ValueError`` with the historical texts)."""
    return get_output_provider(provider_key).parse_settings(public_config, credentials)


def get_input_provider(provider_key: str) -> InboundProvider:
    """Return the inbound provider or raise ``InboundProviderNotFoundError`` (a ``ValueError``)."""
    return _REGISTRY.get_inbound(provider_key)


def get_input_capabilities(provider_key: str) -> InboundCapabilities:
    """Return the provider's inbound capabilities or raise ``InboundProviderNotFoundError``."""
    return _REGISTRY.inbound_capabilities(provider_key)


def find_input_provider(provider_key: str | None) -> InboundProvider | None:
    return _REGISTRY.find_inbound(provider_key)


def list_input_providers() -> list[InboundProvider]:
    return _REGISTRY.list_inbound()


def parse_input_channel_settings(
    provider_key: str, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
) -> InboundSettingsBase:
    """Parse typed input-channel settings through the provider.

    Raises ``InboundProviderNotFoundError`` for unknown keys; providers raise ``ValueError`` with fixed,
    non-echoing messages.
    """
    return get_input_provider(provider_key).parse_channel_settings(public_config, credentials)
