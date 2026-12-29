"""``InputChannel`` row -> ``InputChannelRead`` (never credentials)."""

from __future__ import annotations

from connectors.core.contracts import InboundProvider
from connectors.core.settings import read_credentials
from models.input_channel import InputChannel
from schemas.input_channel_schemas import InputChannelRead
from utils.input_channels_config import InputChannelsConfig
from utils.public_base_url import resolve_public_base_url


def messaging_endpoint_url(public_id: str, cfg: InputChannelsConfig) -> str | None:
    """Absolute webhook URL from ``public_id`` and the configured public base only.

    The base is ``INPUT_CHANNELS_PUBLIC_BASE_URL``, else ``FRONTEND_URL``; the request host is never used (a
    forged ``Host`` must not shape the URL an admin pastes into the bot registration). ``None`` without a base.
    """
    base = cfg.public_base_url or resolve_public_base_url(None, None)
    if not base:
        return None
    return f"{base}/public/v1/channels/{public_id}/events"


def to_read(
    channel: InputChannel,
    provider: InboundProvider | None,
    cfg: InputChannelsConfig,
    agent_name: str | None,
) -> InputChannelRead:
    """Build the read model; ``provider`` is ``None`` for a stored key that is no longer registered."""
    return InputChannelRead(
        id=channel.id,
        public_id=channel.public_id,
        name=channel.name,
        provider_key=channel.provider_key,
        provider_name=provider.descriptor.name if provider is not None else None,
        provider_supported=provider is not None,
        agent_id=channel.agent_id,
        agent_name=agent_name,
        enabled=channel.enabled,
        reply_language=channel.reply_language,
        public_config=dict(channel.public_config or {}),
        has_credentials=bool(read_credentials(channel.credentials)),
        messaging_endpoint_url=messaging_endpoint_url(channel.public_id, cfg),
        last_event_at=channel.last_event_at,
        last_reply_at=channel.last_reply_at,
        last_error_code=channel.last_error_code,
        last_error_at=channel.last_error_at,
        warning_code=channel.warning_code,
        created_at=channel.created_at,
        updated_at=channel.updated_at,
    )
