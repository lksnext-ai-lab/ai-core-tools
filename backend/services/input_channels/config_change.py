"""Pure planning of a channel's configuration change (no database, no network, no credential writes).

Provider-neutral: what must be re-tested or re-credentialed comes from the provider contract
(``credential_bound_fields``, ``connection_test_fields``). Credential writes stay in ``channel_service.py`` (R4).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from connectors.core.contracts import InboundProvider
from connectors.core.settings import InboundSettingsBase, read_credentials
from connectors.registry import parse_input_channel_settings
from models.input_channel import InputChannel
from pydantic import SecretStr
from schemas.input_channel_schemas import InputChannelCreate
from services.input_channels import api_errors as codes
from services.input_channels.api_errors import InputChannelError


def clean_credentials(values: Mapping[str, SecretStr | str | None]) -> dict[str, str]:
    """Plain credentials of a request: all present and non-blank, else ``CREDENTIALS_REQUIRED`` (400)."""
    plain: dict[str, str] = {}
    for name, value in values.items():
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        if not isinstance(raw, str) or not raw.strip():
            raise InputChannelError(codes.CREDENTIALS_REQUIRED)
        plain[name] = raw
    if not plain:
        raise InputChannelError(codes.CREDENTIALS_REQUIRED)
    return plain


def parse_settings(
    provider_key: str,
    public_config: Mapping[str, Any] | None,
    credentials: Mapping[str, str],
) -> InboundSettingsBase:
    """Typed settings through the provider; any ``ValueError`` becomes a fixed ``INVALID_CONFIG`` (400)."""
    try:
        return parse_input_channel_settings(provider_key, public_config, credentials)
    except ValueError:  # the provider's message is fixed too, but a fixed one of ours is returned regardless
        raise InputChannelError(codes.INVALID_CONFIG) from None


def snapshot(channel: InputChannel) -> tuple[Any, ...]:
    """What a concurrent writer could change under us (compared before and after a wait / under a lock)."""
    return (
        channel.provider_key,
        channel.agent_id,
        channel.name,
        channel.enabled,
        dict(channel.public_config or {}),
        read_credentials(channel.credentials),
    )


@dataclass(frozen=True)
class ConfigPlan:
    settings: InboundSettingsBase
    needs_test: bool


@dataclass(frozen=True)
class UpdatePlan:
    provider: InboundProvider | None
    settings: InboundSettingsBase | None
    needs_test: bool
    snapshot: tuple[Any, ...]
    lock: bool  # read-modify-write of config/credentials/agent: re-read under a row lock and compare the snapshot


def plan_config_change(
    channel: InputChannel,
    provider: InboundProvider,
    *,
    public_config: Mapping[str, Any] | None,
    replacing_credentials: bool,
    credentials: Mapping[str, SecretStr | str | None],
) -> ConfigPlan:
    """Validate the new settings and decide whether a connection test is required.

    Args:
        channel: The stored channel.
        provider: Its registered provider.
        public_config: The new public config, or ``None`` to keep the stored one.
        replacing_credentials: True when the request carries ``credentials`` (even null or empty, which is refused).
        credentials: The request's credentials (read through ``read_credentials``); ignored unless replacing.

    Raises:
        InputChannelError: ``CREDENTIALS_REQUIRED`` (a credential-bound field changed without new credentials, or
            none stored/provided) or ``INVALID_CONFIG``.
    """
    stored = dict(channel.public_config or {})
    plain = (
        clean_credentials(credentials)
        if replacing_credentials
        else read_credentials(channel.credentials)
    )
    if not plain:
        raise InputChannelError(codes.CREDENTIALS_REQUIRED)
    settings = parse_settings(
        channel.provider_key, stored if public_config is None else public_config, plain
    )
    caps = provider.descriptor.inbound
    assert (
        caps is not None
    )  # the registry guarantees inbound capabilities for input providers
    new_json = settings.public_config_json()

    def changed(names: tuple[str, ...]) -> bool:
        return any(new_json.get(name) != stored.get(name) for name in names)

    bound_changed = changed(caps.credential_bound_fields)
    if bound_changed and not replacing_credentials:
        raise InputChannelError(codes.CREDENTIALS_REQUIRED)
    # Credential-bound fields are always tested too (the contract does not repeat them in connection_test_fields).
    return ConfigPlan(
        settings,
        replacing_credentials or bound_changed or changed(caps.connection_test_fields),
    )


def new_channel(
    app_id: int,
    data: InputChannelCreate,
    provider: InboundProvider,
    settings: InboundSettingsBase,
    created_by: int | None,
) -> InputChannel:
    """A new, unsaved channel WITHOUT credentials (the caller sets them: R4 keeps credential writes in the service)."""
    return InputChannel(
        public_id=str(uuid.uuid4()),
        app_id=app_id,
        agent_id=data.agent_id,
        provider_key=data.provider_key,
        provider_identity=provider.provider_identity(settings),
        name=data.name,
        enabled=data.enabled,
        reply_language=data.reply_language,
        public_config=settings.public_config_json(),
        created_by=created_by,
    )
