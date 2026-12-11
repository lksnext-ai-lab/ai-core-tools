"""Value types of the inbound contract: scope, events, errors, reply results and the neutral message."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import final

from connectors.core.messages import JsonDict


@final
@dataclass(frozen=True)
class InboundScope:
    """The (App, channel) pair a request is verified and processed for."""

    app_id: int
    channel_id: int

    def __init_subclass__(cls, **kwargs: object) -> None:
        raise TypeError("InboundScope cannot be subclassed")

    def __post_init__(self) -> None:
        for value in (self.app_id, self.channel_id):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("InboundScope ids must be positive integers")


class InboundEventKind(StrEnum):
    MESSAGE = "message"
    IGNORABLE = "ignorable"


class ConversationKind(StrEnum):
    PERSONAL = "personal"
    GROUP = "group"
    CHANNEL = "channel"


class ReplyFormat(StrEnum):
    """Format of the reply text the service hands to the provider.

    Converting it to the provider's own dialect (e.g. Slack mrkdwn) is the job of the provider's ``_send_reply``.
    """

    MARKDOWN = "markdown"
    PLAIN = "plain"


class ReplyStatus(StrEnum):
    ACCEPTED = "accepted"
    RETRYABLE = "retryable"
    FAILED = "failed"
    UNKNOWN = "unknown"  # may have been delivered: never retried


class InboundErrorCode(StrEnum):
    """Stable codes: stored in the database and translated by the frontend."""

    AUTH_REJECTED = "AUTH_REJECTED"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    TOKEN_NOT_YET_VALID = "TOKEN_NOT_YET_VALID"
    ACCESS_DENIED = "ACCESS_DENIED"
    CREDENTIALS_REJECTED = "CREDENTIALS_REJECTED"
    TOKEN_UNAVAILABLE = "TOKEN_UNAVAILABLE"
    REPLY_ENDPOINT_REJECTED = "REPLY_ENDPOINT_REJECTED"
    CONVERSATION_NOT_FOUND = "CONVERSATION_NOT_FOUND"
    PROVIDER_REJECTED = "PROVIDER_REJECTED"
    PROVIDER_THROTTLED = "PROVIDER_THROTTLED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    TIMEOUT_AFTER_SEND = "TIMEOUT_AFTER_SEND"
    NETWORK_ERROR = "NETWORK_ERROR"
    REPLY_TOO_LONG = "REPLY_TOO_LONG"
    UNSUPPORTED = "UNSUPPORTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class InboundAuthError(PermissionError):
    """Authentication failed. The message is fixed so nothing about the request can leak through it."""

    def __init__(self, code: InboundErrorCode = InboundErrorCode.AUTH_REJECTED) -> None:
        super().__init__("inbound authentication failed")
        self.code = code if isinstance(code, InboundErrorCode) else InboundErrorCode.AUTH_REJECTED


class InboundUnavailableError(Exception):
    """Verification could not be decided because something it depends on (e.g. signing keys that cannot be
    downloaded right now) is temporarily unavailable. Distinct from ``InboundAuthError``: the request may be
    genuine, so the caller should ask the platform to retry (503) instead of rejecting it. The message is fixed."""

    def __init__(self) -> None:
        super().__init__("inbound verification temporarily unavailable")


@dataclass(frozen=True)
class ReplyResult:
    status: ReplyStatus
    error_code: InboundErrorCode | None = None
    retry_after: float | None = None
    http_status: int | None = None

    def __post_init__(self) -> None:
        number = (int, float)
        valid = (
            isinstance(self.status, ReplyStatus)
            and (self.error_code is None or isinstance(self.error_code, InboundErrorCode))
            and (self.retry_after is None or (
                isinstance(self.retry_after, number) and not isinstance(self.retry_after, bool) and self.retry_after >= 0
            ))
            and (self.http_status is None or (
                isinstance(self.http_status, int) and not isinstance(self.http_status, bool)
            ))
        )
        if not valid:
            raise ValueError("ReplyResult has invalid fields")


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    error_code: InboundErrorCode | None = None


class ConnectionTestStatus(StrEnum):
    OK = "OK"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    ACCOUNT_NOT_FOUND = "ACCOUNT_NOT_FOUND"
    NETWORK_ERROR = "NETWORK_ERROR"
    UNSUPPORTED = "UNSUPPORTED"


@dataclass(frozen=True)
class ConnectionTestResult:
    status: ConnectionTestStatus


@dataclass(frozen=True)
class CredentialField:
    name: str
    required: bool


@dataclass(frozen=True)
class InboundConfigDescription:
    public_config_schema: JsonDict
    credential_fields: tuple[CredentialField, ...]


@dataclass(frozen=True)
class InboundChannelExample:
    public_config: JsonDict
    credentials: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class ParsedInbound:
    """What a provider extracts from a verified request; the core adds ``provider_key`` and the reply reference.

    ``MESSAGE`` needs the event id, conversation id and kind, sender id, reply data and text; ``IGNORABLE`` needs a reason.
    """

    kind: InboundEventKind
    ignore_reason: str | None
    event_id: str | None = field(repr=False)
    external_conversation_id: str | None = field(repr=False)
    conversation_kind: ConversationKind | None
    addressed_to_bot: bool
    sender_id: str | None = field(repr=False)
    sender_display_name: str | None = field(repr=False)  # unsanitized, attacker-controlled personal data
    external_tenant_id: str | None = field(repr=False)
    text: str | None = field(repr=False)
    attachment_count: int
    reply_data: Mapping[str, str] | None = field(repr=False)

    def __post_init__(self) -> None:
        # Fixed messages: never echo values (they come from an authenticated but untrusted sender).
        if not isinstance(self.kind, InboundEventKind):
            raise ValueError("ParsedInbound kind is invalid")  # noqa: TRY004 - validation, not typing
        if type(self.addressed_to_bot) is not bool:
            raise ValueError("ParsedInbound addressed_to_bot must be a bool")
        if self.reply_data is not None and not (
            isinstance(self.reply_data, Mapping)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in self.reply_data.items())
        ):
            raise ValueError("ParsedInbound reply_data must map strings to strings")
        if isinstance(self.attachment_count, bool) or not isinstance(self.attachment_count, int) or self.attachment_count < 0:
            raise ValueError("ParsedInbound attachment_count must be a non-negative integer")
        if self.kind is InboundEventKind.IGNORABLE:
            if not isinstance(self.ignore_reason, str) or not self.ignore_reason:
                raise ValueError("ParsedInbound ignorable events require an ignore reason")
            return
        complete = (
            isinstance(self.event_id, str) and bool(self.event_id)
            and isinstance(self.external_conversation_id, str) and bool(self.external_conversation_id)
            and isinstance(self.conversation_kind, ConversationKind)
            and isinstance(self.sender_id, str) and bool(self.sender_id)
            and self.reply_data is not None
            and isinstance(self.text, str)  # may be empty (e.g. attachment-only message)
        )
        if not complete:
            raise ValueError(
                "ParsedInbound message events require event id, conversation id and kind, sender id, reply data and text",
            )
