"""Fictitious bidirectional provider proving a new connector needs only ``connectors.core`` (AC-11).

It is never registered globally: tests register it with ``monkeypatch`` only.
"""

import dataclasses
import hmac
import json
from collections.abc import Mapping
from typing import Literal, cast
from urllib.parse import quote, urlparse

import httpx
from connectors.core.contracts import (
    Direction,
    InboundCapabilities,
    OutboundCapabilities,
    ProviderDescriptor,
    UpdatePolicy,
)
from connectors.core.errors import DeliveryError
from connectors.core.http import ensure_public_host, parse_retry_after, pinned_client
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
    ConversationKind,
    CredentialField,
    InboundAuthError,
    InboundChannelExample,
    InboundConfigDescription,
    InboundErrorCode,
    InboundEventKind,
    InboundScope,
    ParsedInbound,
    ReplyResult,
    ReplyStatus,
)
from connectors.core.messages import (
    AttachmentStager,
    BodyEncoding,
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
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool
from utils.ssrf_guard import FetchUnresolvableError, SsrfBlockedError

_MODEL_CONFIG = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
PUBLIC_KEYS = frozenset({"prefix", "receiver_deduplicates"})


class DummyPublicConfig(BaseModel):
    model_config = _MODEL_CONFIG

    prefix: str = "echo"
    receiver_deduplicates: StrictBool = False


class DummyCredentials(BaseModel):
    model_config = _MODEL_CONFIG

    api_key: SecretStr


class DummySettings(DestinationSettingsBase):
    provider_key: Literal["dummy_echo"] = "dummy_echo"
    public_config: DummyPublicConfig
    credentials: DummyCredentials

    def public_config_json(self) -> JsonDict:
        return dict(self.public_config.model_dump())

    def credentials_json(self) -> dict[str, str]:
        return {"api_key": self.credentials.api_key.get_secret_value()}


class DummyInboundPublicConfig(BaseModel):
    model_config = _MODEL_CONFIG

    prefix: str = "echo"


class DummyInboundCredentials(BaseModel):
    model_config = _MODEL_CONFIG

    token: SecretStr = Field(min_length=16)


class DummyInboundSettings(InboundSettingsBase):
    provider_key: Literal["dummy_echo"] = "dummy_echo"
    public_config: DummyInboundPublicConfig
    credentials: DummyInboundCredentials

    def public_config_json(self) -> JsonDict:
        return dict(self.public_config.model_dump())

    def credentials_json(self) -> dict[str, str]:
        return {"token": self.credentials.token.get_secret_value()}


class DummyEchoProvider(BaseInboundProvider):
    descriptor = ProviderDescriptor(
        key="dummy_echo",
        name="Dummy echo",
        directions=frozenset({Direction.INBOUND, Direction.OUTBOUND}),
        outbound=OutboundCapabilities(receiver_deduplication=True, update_policy=UpdatePolicy.REVALIDATE_ALL),
        inbound=InboundCapabilities(max_reply_chars=2000, typing_indicator=False),
    )
    TEST_INBOUND_TOKEN = "dummy-inbound-token"  # test-only value, never a real secret
    REPLY_URL = "https://echo.example.com/replies/"
    HEALTH_URL = "https://echo.example.com/health"

    # ---- outbound -------------------------------------------------------------------------------
    @staticmethod
    def _check_url(value: str) -> str:
        raw = (value or "").strip()
        parsed = urlparse(raw)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError("Dummy URL must be an HTTPS URL without user info or a fragment")
        if parsed.port not in (None, 443):
            raise ValueError("Dummy URL must use port 443")
        return raw

    def validate_destination(
        self, url: str, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> ValidatedDestination:
        url = self._check_url(url)
        ensure_public_host(urlparse(url).hostname or "", "Dummy")
        settings = self.parse_settings(public_config, credentials)
        return ValidatedDestination(url, settings.public_config_json(), settings.credentials_json())

    def parse_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> DestinationSettingsBase:
        return self._parse(public_config, credentials)

    @staticmethod
    def _parse(
        public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> DummySettings:
        try:
            return DummySettings(
                provider_key="dummy_echo",
                public_config=DummyPublicConfig.model_validate(dict(public_config or {})),
                credentials=DummyCredentials.model_validate(dict(credentials or {})),
            )
        except ValueError:
            pass
        raise ValueError("Invalid dummy destination settings")

    def ensure_same_endpoint(self, current_url: str, new_url: str) -> None:
        if urlparse(current_url)[:3] != urlparse(new_url)[:3]:
            raise ValueError("Changing a dummy endpoint requires creating a new destination")

    def includes_attachments(self, public_config: Mapping[str, JsonValue] | None) -> bool:
        return False

    def receiver_deduplicates(self, public_config: Mapping[str, JsonValue] | None) -> bool:
        return (public_config or {}).get("receiver_deduplicates") is True

    def build_snapshot(self, destination: DestinationView) -> JsonDict:
        return {
            **dict(destination.public_config or {}),
            "provider_key": destination.provider_key, "name": destination.name,
            "content_mode": destination.content_mode,
        }

    def snapshot_public_config(self, snapshot: Mapping[str, JsonValue]) -> JsonDict:
        return {key: value for key, value in snapshot.items() if key in PUBLIC_KEYS}

    def build_run_delivery(self, context: RunDeliveryContext) -> PreparedDelivery:
        payload: JsonDict = {
            "event_id": f"run-{context.message.run_id}", "event_type": "task.run.finished",
            "text": context.message.output_text,
        }
        return PreparedDelivery(payload, f"run-{context.message.run_id}", BodyEncoding.JSON)

    def build_test_delivery(self, context: TestDeliveryContext, stager: AttachmentStager) -> PreparedDelivery:
        payload: JsonDict = {"event_id": "test", "event_type": "destination.test", "text": context.destination.name}
        return PreparedDelivery(payload, "test", BodyEncoding.JSON)

    async def send(self, request: OutboundRequest) -> SendReceipt:
        try:
            self._check_url(request.url)
            settings = self._parse(dict(request.public_config), dict(request.credentials))
        except ValueError as exc:
            raise DeliveryError(str(exc), kind="permanent") from exc
        dedup = settings.public_config.receiver_deduplicates
        headers = {
            "Content-Type": request.content_type,
            "Authorization": f"Bearer {settings.credentials.api_key.get_secret_value()}",
        }
        if request.event_id:
            headers["Idempotency-Key"] = request.event_id
        try:
            async with pinned_client(20.0) as client:
                response = await client.post(request.url, headers=headers, content=request.body or b"")
        except FetchUnresolvableError as exc:
            raise DeliveryError("Dummy host could not be resolved", kind="retryable") from exc
        except SsrfBlockedError as exc:
            raise DeliveryError("Dummy URL cannot target a private or reserved network", kind="permanent") from exc
        except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
            raise DeliveryError("Could not connect to dummy receiver", kind="retryable") from exc
        except httpx.RequestError as exc:  # includes read timeouts: delivery may have happened
            raise DeliveryError(
                "Dummy request failed; acceptance may be unknown", kind="retryable" if dedup else "unknown",
            ) from exc
        status = response.status_code
        if 200 <= status < 300:
            return {"http_status": status}
        if status == 429:
            raise DeliveryError(
                "Dummy receiver throttled the request", kind="retryable", http_status=429,
                retry_after=parse_retry_after(response.headers.get("Retry-After")),
            )
        if status >= 500 or status == 408:
            raise DeliveryError(
                f"Dummy receiver returned HTTP {status}", kind="retryable" if dedup else "unknown", http_status=status,
            )
        raise DeliveryError(f"Dummy receiver rejected the request (HTTP {status})", kind="permanent", http_status=status)

    def example_destination(self) -> DestinationExample:
        config: JsonDict = {"prefix": "echo", "receiver_deduplicates": False}
        return DestinationExample(
            "https://echo.example.com/hook/abc?sig=dummy-sig-0123456789", config, {"api_key": "dummy-api-key-0123456789"},
            {**config, "receiver_deduplicates": True},
        )

    # ---- inbound --------------------------------------------------------------------------------
    @staticmethod
    def _inbound_settings(settings: InboundSettingsBase) -> DummyInboundSettings:
        if not isinstance(settings, DummyInboundSettings):
            raise TypeError("settings do not belong to this provider")
        return settings

    def _authenticate(
        self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
    ) -> Mapping[str, JsonValue]:
        expected = self._inbound_settings(settings).credentials.token.get_secret_value()
        supplied = raw.headers.get("x-echo-token", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise InboundAuthError()
        return {"channel": "dummy_echo"}

    def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
        body = json.loads(verified.request.body)
        conversation = str(body["conversation"])
        is_message = body.get("kind") == "message"
        return ParsedInbound(
            kind=InboundEventKind.MESSAGE if is_message else InboundEventKind.IGNORABLE,
            ignore_reason=None if is_message else "non_message",
            event_id=str(body["id"]), external_conversation_id=conversation,
            conversation_kind=ConversationKind.PERSONAL, addressed_to_bot=True,
            sender_id=str(body["sender"]), sender_display_name=None, external_tenant_id=None,
            text=str(body["text"]), attachment_count=0, reply_data={"conversation": conversation},
        )

    def _validate_reply_data(self, data: Mapping[str, str]) -> None:
        conversation = data.get("conversation")
        if set(data) != {"conversation"} or not isinstance(conversation, str) or not 0 < len(conversation) <= 200:
            raise ValueError("Invalid dummy reply data")

    async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
        return await self._post_reply(self._inbound_settings(settings).credentials.token.get_secret_value(), data, text)

    async def _post_reply(self, token: str, data: Mapping[str, str], text: str) -> ReplyResult:
        url = self.REPLY_URL + quote(data["conversation"], safe="")
        try:
            async with pinned_client(20.0) as client:
                response = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json={"text": text})
        except SsrfBlockedError:
            return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_ENDPOINT_REJECTED)
        except (FetchUnresolvableError, httpx.ConnectTimeout, httpx.ConnectError):
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
        except httpx.RequestError:  # includes read timeouts: the reply may have been delivered
            return ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
        return self._classify_response(response)

    def _classify_response(self, response: httpx.Response) -> ReplyResult:
        status = response.status_code
        if 200 <= status < 300:
            return ReplyResult(ReplyStatus.ACCEPTED, http_status=status)
        if status == 429:
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_THROTTLED, self._retry_after(response), status)
        if status >= 500:
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_UNAVAILABLE, http_status=status)
        if status in (401, 403):
            return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.CREDENTIALS_REJECTED, http_status=status)
        if status == 404:
            return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.CONVERSATION_NOT_FOUND, http_status=status)
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.PROVIDER_REJECTED, http_status=status)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        """``parse_retry_after`` already returns None for invalid values and clamps to ``MAX_RETRY_AFTER_S``."""
        return parse_retry_after(response.headers.get("Retry-After"))

    def parse_channel_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> DummyInboundSettings:
        try:
            return DummyInboundSettings(
                provider_key="dummy_echo",
                public_config=DummyInboundPublicConfig.model_validate(dict(public_config or {})),
                credentials=DummyInboundCredentials.model_validate(dict(credentials or {})),
            )
        except ValueError:
            pass
        raise ValueError("Invalid dummy channel settings")

    def check_access(self, settings: InboundSettingsBase, message: InboundMessage) -> AccessDecision:
        return AccessDecision(True)

    def provider_identity(self, settings: InboundSettingsBase) -> str | None:
        return None

    async def test_connection(self, settings: InboundSettingsBase, scope: InboundScope | None = None) -> ConnectionTestResult:
        token = self._inbound_settings(settings).credentials.token.get_secret_value()
        try:
            async with pinned_client(10.0) as client:
                response = await client.get(self.HEALTH_URL, headers={"Authorization": f"Bearer {token}"})
        except httpx.RequestError:
            return ConnectionTestResult(ConnectionTestStatus.NETWORK_ERROR)
        if 200 <= response.status_code < 300:
            return ConnectionTestResult(ConnectionTestStatus.OK)
        if response.status_code in (401, 403):
            return ConnectionTestResult(ConnectionTestStatus.INVALID_CREDENTIALS)
        return ConnectionTestResult(ConnectionTestStatus.NETWORK_ERROR)

    def example_channel(self) -> InboundChannelExample:
        return InboundChannelExample({"prefix": "echo"}, {"token": self.TEST_INBOUND_TOKEN})

    def describe_config(self) -> InboundConfigDescription:
        return InboundConfigDescription(
            public_config_schema=cast(JsonDict, DummyInboundPublicConfig.model_json_schema()),
            credential_fields=(CredentialField("token", required=True),),
        )


class TypingDummyProvider(DummyEchoProvider):
    """The dummy with the typing indicator on: exercises the ``typing_indicator=True`` branch of the checks."""

    descriptor = dataclasses.replace(
        DummyEchoProvider.descriptor,
        inbound=InboundCapabilities(max_reply_chars=2000, typing_indicator=True, typing_refresh_seconds=5.0),
    )

    async def _send_typing(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str]) -> ReplyResult:
        token = self._inbound_settings(settings).credentials.token.get_secret_value()
        url = self.REPLY_URL + quote(data["conversation"], safe="") + "/typing"
        try:
            async with pinned_client(20.0) as client:
                response = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json={"type": "typing"})
        except httpx.RequestError:
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
        if 200 <= response.status_code < 300:
            return ReplyResult(ReplyStatus.ACCEPTED, http_status=response.status_code)
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.PROVIDER_REJECTED, http_status=response.status_code)


class TokenRejectedError(Exception):
    pass


class TokenDummyProvider(DummyEchoProvider):
    """The dummy with an auxiliary token endpoint: replies and the connection test authenticate through it."""

    TOKEN_URL = "https://auth.echo.example.com/token"

    async def _access_token(self, settings: InboundSettingsBase) -> str:
        api_key = self._inbound_settings(settings).credentials.token.get_secret_value()
        async with pinned_client(10.0) as client:
            response = await client.post(self.TOKEN_URL, data={"key": api_key})
        if 200 <= response.status_code < 300:
            return str(response.json()["access_token"])
        if response.status_code in (400, 401, 403):
            raise TokenRejectedError
        raise httpx.ConnectError("token endpoint unavailable")

    async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
        try:
            token = await self._access_token(settings)
        except TokenRejectedError:
            return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.CREDENTIALS_REJECTED)
        except httpx.RequestError:
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
        return await self._post_reply(token, data, text)

    async def test_connection(self, settings: InboundSettingsBase, scope: InboundScope | None = None) -> ConnectionTestResult:
        try:
            await self._access_token(settings)
        except TokenRejectedError:
            return ConnectionTestResult(ConnectionTestStatus.INVALID_CREDENTIALS)
        except httpx.RequestError:
            return ConnectionTestResult(ConnectionTestStatus.NETWORK_ERROR)
        return ConnectionTestResult(ConnectionTestStatus.OK)
