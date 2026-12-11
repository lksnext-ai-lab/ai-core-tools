"""Description of the registered input providers for the UI (from the descriptor and ``describe_config``)."""

from __future__ import annotations

from connectors.core.contracts import InboundProvider
from connectors.registry import list_input_providers
from schemas.input_channel_schemas import (
    CredentialFieldRead,
    InputChannelProviderRead,
    ProviderCapabilitiesRead,
    ProviderConfigRead,
)


def describe_provider(provider: InboundProvider) -> InputChannelProviderRead:
    descriptor = provider.descriptor
    caps = descriptor.inbound
    assert caps is not None
    config = provider.describe_config()
    return InputChannelProviderRead(
        key=descriptor.key,
        name=descriptor.name,
        capabilities=ProviderCapabilitiesRead(
            typing_indicator=caps.typing_indicator,
            max_reply_chars=caps.max_reply_chars,
            reply_format=caps.reply_format.value,
            mention_required_in_shared=caps.mention_required_in_shared,
            credential_bound_fields=list(caps.credential_bound_fields),
            connection_test_fields=list(caps.connection_test_fields),
        ),
        config=ProviderConfigRead(
            public_config_schema=config.public_config_schema,
            credential_fields=[
                CredentialFieldRead(name=f.name, required=f.required)
                for f in config.credential_fields
            ],
        ),
    )


def list_provider_descriptions() -> list[InputChannelProviderRead]:
    return [describe_provider(p) for p in list_input_providers()]
