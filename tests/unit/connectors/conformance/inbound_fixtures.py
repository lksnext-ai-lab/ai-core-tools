"""Public fixtures shared by the inbound checks and the negative-control doubles."""

from collections.abc import Mapping

from connectors.core.contracts import Direction, InboundProvider, ProviderDescriptor
from connectors.core.inbound import (
    BaseInboundProvider,
    InboundMessage,
    RawInboundRequest,
    VerifiedRequest,
)
from connectors.core.inbound_types import (
    AccessDecision,
    ConnectionTestResult,
    ConnectionTestStatus,
    InboundChannelExample,
    InboundConfigDescription,
    InboundScope,
    ParsedInbound,
    ReplyResult,
)
from connectors.core.messages import JsonDict, JsonValue
from connectors.core.settings import InboundSettingsBase

SCOPE = InboundScope(app_id=1, channel_id=1)
SCOPE_OTHER_CHANNEL = InboundScope(app_id=1, channel_id=2)
SCOPE_OTHER_APP = InboundScope(app_id=2, channel_id=1)


class ForeignSettings(InboundSettingsBase):
    provider_key: str = "conformance_foreign"

    def public_config_json(self) -> JsonDict:
        return {}

    def credentials_json(self) -> dict[str, str]:
        return {}


class ForeignProvider(BaseInboundProvider):
    """Authenticates anything under another key: mints a genuine ``VerifiedRequest`` of a different provider."""

    descriptor = ProviderDescriptor(
        key="conformance_foreign", name="Foreign", directions=frozenset({Direction.INBOUND}), outbound=None,
    )

    def _authenticate(
        self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
    ) -> Mapping[str, JsonValue]:
        return {"who": "foreign"}

    def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
        raise NotImplementedError

    def _validate_reply_data(self, data: Mapping[str, str]) -> None:
        raise NotImplementedError

    async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
        raise NotImplementedError

    def parse_channel_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> InboundSettingsBase:
        raise NotImplementedError

    def check_access(self, settings: InboundSettingsBase, message: InboundMessage) -> AccessDecision:
        raise NotImplementedError

    def provider_identity(self, settings: InboundSettingsBase) -> str | None:
        raise NotImplementedError

    async def test_connection(self, settings: InboundSettingsBase, scope: InboundScope | None = None) -> ConnectionTestResult:
        return ConnectionTestResult(ConnectionTestStatus.UNSUPPORTED)

    def example_channel(self) -> InboundChannelExample:
        raise NotImplementedError

    def describe_config(self) -> InboundConfigDescription:
        raise NotImplementedError


def anonymous_request() -> RawInboundRequest:
    return RawInboundRequest(method="POST", path="/x", headers={}, query={}, body=b"{}")


def example_settings(provider: InboundProvider) -> InboundSettingsBase:
    example = provider.example_channel()
    return provider.parse_channel_settings(example.public_config, example.credentials)
