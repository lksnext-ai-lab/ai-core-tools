"""Step 3 of AD-11: resolve a public id into a usable channel target, or a uniform rejection. Database reads only.

Every reason a webhook address cannot be used (malformed id, unknown, disabled, provider not registered or not an
input provider, agent or App gone or ineligible, unreadable configuration) yields the SAME 404, so the endpoint is
no oracle for which channels exist. An unreadable configuration is the only one recorded (``CONFIG_INVALID``).
"""

from __future__ import annotations

import uuid
from http import HTTPStatus

from connectors.core.inbound_types import InboundScope
from connectors.core.settings import read_credentials
from connectors.registry import find_input_provider
from repositories.input_channel_repository import InputChannelRepository
from services.input_channels import error_codes
from services.input_channels.ingest_types import (
    ChannelTarget,
    IngestResult,
    Rejection,
)
from sqlalchemy.orm import Session
from utils.logger import get_logger

logger = get_logger(__name__)

_NOT_FOUND = Rejection(IngestResult(HTTPStatus.NOT_FOUND, "ignored"))


def canonical_public_id(public_id: str) -> str | None:
    """The id when it is a canonical lowercase UUID (36 chars), else ``None``."""
    if len(public_id) != 36:
        return None
    try:
        return public_id if str(uuid.UUID(public_id)) == public_id else None
    except ValueError:
        return None


def resolve_target(db: Session, public_id: str) -> ChannelTarget | Rejection:
    """Look the channel up and parse its settings; ends the read transaction before returning.

    The read transaction ends (``rollback``) before returning: no lock and no connection is held while the caller
    verifies the request over the network. Nothing of the ORM row is kept in the target.
    """
    canonical = canonical_public_id(public_id)
    if canonical is None:
        return _NOT_FOUND
    try:
        channel = InputChannelRepository.get_by_public_id(
            db, canonical, with_relations=False
        )
        if channel is None or not channel.enabled:
            return _NOT_FOUND
        provider = find_input_provider(channel.provider_key)
        if provider is None or provider.descriptor.inbound is None:
            return _NOT_FOUND
        agent = InputChannelRepository.get_eligible_agent(
            db, channel.app_id, channel.agent_id
        )
        if agent is None:
            return _NOT_FOUND
        channel_id, provider_key = channel.id, channel.provider_key
        try:
            settings = provider.parse_channel_settings(
                channel.public_config, read_credentials(channel.credentials)
            )
            scope = InboundScope(app_id=channel.app_id, channel_id=channel_id)
        except Exception as exc:  # noqa: BLE001 - fail closed; the text could carry configuration
            logger.warning(
                "Input channel configuration is unreadable: %s", type(exc).__name__
            )
            return Rejection(
                IngestResult(HTTPStatus.NOT_FOUND, "rejected_config"),
                channel_id=channel_id,
                provider_key=provider_key,
                error_code=error_codes.CONFIG_INVALID,
            )
        caps = provider.descriptor.inbound
        return ChannelTarget(
            channel_id=channel_id,
            provider_key=provider_key,
            provider=provider,
            caps=caps,
            settings=settings,
            scope=scope,
        )
    finally:
        db.rollback()
