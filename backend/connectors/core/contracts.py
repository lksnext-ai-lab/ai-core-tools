"""Provider-neutral contract for connector providers."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from connectors.core.inbound import (
    InboundMessage,
    RawInboundRequest,
    ReplyReference,
    VerifiedRequest,
)
from connectors.core.inbound_types import (
    AccessDecision,
    ConnectionTestResult,
    InboundChannelExample,
    InboundConfigDescription,
    InboundScope,
    ReplyFormat,
    ReplyResult,
)
from connectors.core.messages import (
    AttachmentStager,
    DestinationExample,
    DestinationView,
    JsonDict,
    JsonValue,
    OutboundRequest,
    PreparedDelivery,
    RunDeliveryContext,
    SendReceipt,
    TestDeliveryContext,
    ValidatedDestination,
)
from connectors.core.settings import DestinationSettingsBase, InboundSettingsBase


class Direction(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class UpdatePolicy(StrEnum):
    REVALIDATE_ALL = "revalidate_all"  # every PATCH revalidates URL+config+credentials and persists the three
    # Only a new webhook_url is validated/persisted. Invariant: a provider with this policy takes no settings --
    # ``parse_settings`` accepts only empty public_config/credentials and rejects any key -- so URL rotation is
    # validated without settings (``validate_destination(url, None, None)``).
    ROTATE_URL_ONLY = "rotate_url_only"


@dataclass(frozen=True)
class OutboundCapabilities:
    receiver_deduplication: bool = False  # provider.receiver_deduplicates(...) is consulted
    spooled_attachments: bool = False  # destination admits spooled/multipart attachments
    attachment_lease_seconds: int | None = None  # extended lease when includes_attachments(...)
    update_policy: UpdatePolicy = UpdatePolicy.ROTATE_URL_ONLY
    url_allows_fragment: bool = False


@dataclass(frozen=True)
class InboundCapabilities:
    max_reply_chars: int
    reply_format: ReplyFormat = ReplyFormat.PLAIN  # what the service hands over; the provider converts dialects
    typing_indicator: bool = False
    typing_refresh_seconds: float | None = None  # only with typing_indicator
    mention_required_in_shared: bool = False  # in GROUP/CHANNEL only messages addressed to the bot are processed
    max_body_bytes: int = 262_144
    credential_bound_fields: tuple[str, ...] = ()  # public_config fields whose change requires new credentials
    # EXTRA public_config fields whose change requires a successful ``test_connection`` before saving (typically the
    # account/tenant the credentials are validated against). Creation, a credentials replacement and a change of any
    # ``credential_bound_fields`` entry are always tested too, so those fields must NOT be repeated here (the
    # registry rejects an overlap).
    connection_test_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProviderDescriptor:
    key: str
    name: str
    supports_links: bool = True
    supports_native_attachments: bool = False
    supports_binary_attachments: bool = False
    content_modes: tuple[str, ...] = ("result", "excerpt", "link_only")
    directions: frozenset[Direction] = frozenset({Direction.OUTBOUND})
    outbound: OutboundCapabilities | None = OutboundCapabilities()
    inbound: InboundCapabilities | None = None


@runtime_checkable
class OutboundProvider(Protocol):
    descriptor: ProviderDescriptor

    def validate_destination(
        self, url: str, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> ValidatedDestination: ...

    def parse_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> DestinationSettingsBase: ...

    def ensure_same_endpoint(self, current_url: str, new_url: str) -> None: ...

    def includes_attachments(self, public_config: Mapping[str, JsonValue] | None) -> bool: ...

    def receiver_deduplicates(self, public_config: Mapping[str, JsonValue] | None) -> bool: ...

    def build_snapshot(self, destination: DestinationView) -> JsonDict: ...

    def snapshot_public_config(self, snapshot: Mapping[str, JsonValue]) -> JsonDict: ...

    def build_run_delivery(self, context: RunDeliveryContext) -> PreparedDelivery: ...

    def build_test_delivery(self, context: TestDeliveryContext, stager: AttachmentStager) -> PreparedDelivery: ...

    async def send(self, request: OutboundRequest) -> SendReceipt: ...

    def example_destination(self) -> DestinationExample: ...


@runtime_checkable
class InboundProvider(Protocol):
    descriptor: ProviderDescriptor

    async def verify(
        self, raw: RawInboundRequest, settings: InboundSettingsBase, scope: InboundScope,
    ) -> VerifiedRequest: ...

    def parse(self, verified: VerifiedRequest, *, scope: InboundScope) -> InboundMessage: ...

    def restore_reply_reference(self, scope: InboundScope, data: Mapping[str, str]) -> ReplyReference: ...

    async def send_reply(
        self, settings: InboundSettingsBase, scope: InboundScope, ref: ReplyReference, text: str,
    ) -> ReplyResult: ...

    async def send_typing(
        self, settings: InboundSettingsBase, scope: InboundScope, ref: ReplyReference,
    ) -> ReplyResult: ...

    def parse_channel_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> InboundSettingsBase: ...

    def check_access(self, settings: InboundSettingsBase, message: InboundMessage) -> AccessDecision: ...

    def provider_identity(self, settings: InboundSettingsBase) -> str | None: ...

    async def test_connection(
        self, settings: InboundSettingsBase, scope: InboundScope | None = None,
    ) -> ConnectionTestResult: ...

    def example_channel(self) -> InboundChannelExample: ...

    def describe_config(self) -> InboundConfigDescription: ...
