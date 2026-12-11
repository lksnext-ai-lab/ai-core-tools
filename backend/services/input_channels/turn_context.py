"""What the step functions of a turn need to know about a channel: its provider, settings and scope (AD-7, AD-9).

Synchronous database reads (callers run them in the threadpool). Provider-neutral: the provider is looked up by the
channel's stored key and only the generic inbound contract is used. Nothing here keeps message data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from connectors.core.contracts import InboundCapabilities, InboundProvider
from connectors.core.inbound_types import InboundScope
from connectors.core.settings import InboundSettingsBase, read_credentials
from connectors.registry import find_input_provider
from db.database import SessionLocal
from models.input_channel import InputChannel
from repositories.input_channel_repository import InputChannelRepository
from services.input_channels.runtime_errors import FixedMessageError
from sqlalchemy.orm import Session
from utils.input_channels_config import get_input_channels_config
from utils.logger import get_logger

logger = get_logger(__name__)


class ChannelConfigUnreadable(FixedMessageError):
    """The channel's stored settings or provider cannot be used (fixed message; the text could carry secrets)."""

    def __init__(self) -> None:
        super().__init__("input channel configuration is unreadable")


@dataclass(frozen=True)
class ChannelRuntime:
    """A usable channel: enabled, provider registered, settings parsed. ``settings`` holds secrets: never logged."""

    channel_id: int
    app_id: int
    agent_id: int
    provider_key: str
    reply_language: str
    provider: InboundProvider = field(repr=False)
    caps: InboundCapabilities = field(repr=False)
    settings: InboundSettingsBase = field(repr=False)
    scope: InboundScope = field(repr=False)


def kill_switch_active() -> bool:
    """True while ``INPUT_CHANNELS_ENABLED`` allows processing (FR-8.2b)."""
    return bool(get_input_channels_config().enabled)


def runtime_of(channel: InputChannel) -> ChannelRuntime:
    """Build the runtime of an ENABLED channel row.

    Raises:
        ChannelConfigUnreadable: the provider is not registered as an input provider, or its settings do not parse.
    """
    provider: Any = find_input_provider(channel.provider_key)
    if provider is None or provider.descriptor.inbound is None:
        raise ChannelConfigUnreadable
    try:
        settings = provider.parse_channel_settings(
            channel.public_config, read_credentials(channel.credentials)
        )
        scope = InboundScope(app_id=channel.app_id, channel_id=channel.id)
    except Exception as exc:  # noqa: BLE001 - fail closed; the text could carry configuration
        logger.warning(
            "Input channel configuration is unreadable: %s", type(exc).__name__
        )
        raise ChannelConfigUnreadable from None
    return ChannelRuntime(
        channel_id=channel.id,
        app_id=channel.app_id,
        agent_id=channel.agent_id,
        provider_key=channel.provider_key,
        reply_language=channel.reply_language or "en",
        provider=provider,
        caps=provider.descriptor.inbound,
        settings=settings,
        scope=scope,
    )


def load_channel_runtime(
    db: Session, channel_id: int
) -> tuple[InputChannel | None, ChannelRuntime | None]:
    """The single ordering of "can this channel process now": ``(channel, runtime)``.

    ``(None, None)``: the channel is gone. ``(channel, None)``: it exists but is disabled or the kill switch is off
    (cancel the event). ``(channel, runtime)``: usable.

    Raises:
        ChannelConfigUnreadable: the channel exists and is enabled but cannot be used.
    """
    channel = InputChannelRepository.get_by_id(db, channel_id)
    if channel is None:
        return None, None
    if not channel.enabled or not kill_switch_active():
        return channel, None
    return channel, runtime_of(channel)


def load_runtime(db: Session, channel_id: int) -> ChannelRuntime | None:
    """The runtime of the channel, or ``None`` when it is gone, disabled or the kill switch is off.

    Raises:
        ChannelConfigUnreadable: the channel exists and is enabled but cannot be used.
    """
    return load_channel_runtime(db, channel_id)[1]


def channel_is_active(channel_id: int) -> bool:
    """Cheap re-check with its own session: the channel exists, is enabled and the kill switch is on."""
    db = SessionLocal()
    try:
        channel = InputChannelRepository.get_by_id(db, channel_id)
        return bool(channel is not None and channel.enabled and kill_switch_active())
    finally:
        db.close()
