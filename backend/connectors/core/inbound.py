"""Inbound contract: raw requests, proofs (verified request, reply reference) and the provider base class.

A ``VerifiedRequest`` can only be minted by ``BaseInboundProvider.verify`` (module-private token), so ``parse`` can
trust that the authentication check ran. A ``ReplyReference`` is minted by ``parse`` or ``restore_reply_reference``: it
proves provider-validated reply data bound to one provider and scope (not that a verified event exists), so providers
must re-validate the reply target on every send.
"""

import asyncio
import inspect
from abc import ABCMeta, abstractmethod
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn, final

from utils.logger import get_logger

from connectors.core.inbound_types import (
    AccessDecision,
    ConnectionTestResult,
    ConversationKind,
    InboundAuthError,
    InboundChannelExample,
    InboundConfigDescription,
    InboundErrorCode,
    InboundEventKind,
    InboundScope,
    InboundUnavailableError,
    ParsedInbound,
    ReplyResult,
    ReplyStatus,
)
from connectors.core.messages import JsonValue
from connectors.core.settings import InboundSettingsBase

if TYPE_CHECKING:
    from connectors.core.contracts import InboundCapabilities, ProviderDescriptor

logger = get_logger(__name__)

_VERIFY_TOKEN = object()  # private sentinel: only this module passes it


@dataclass(frozen=True)
class RawInboundRequest:
    method: str
    path: str = field(repr=False)  # secrets may live in the path
    headers: Mapping[str, str] = field(repr=False)  # may carry signatures / bearer tokens
    query: Mapping[str, str] = field(repr=False)  # may carry tokens
    body: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.method, str):
            raise TypeError("inbound method must be a string")
        if not isinstance(self.body, (bytes, bytearray, memoryview)):
            raise TypeError("inbound body must be bytes-like")
        # Snapshot first so later mutation of the caller's dicts or buffer cannot change what was verified.
        raw_headers, query = dict(self.headers), dict(self.query)
        for mapping in (raw_headers, query):
            if not all(isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()):
                raise TypeError("inbound header and query names and values must be strings")
        object.__setattr__(self, "body", bytes(self.body))
        headers = {k.lower(): v for k, v in raw_headers.items()}
        if len(headers) != len(raw_headers):
            # Ambiguous: a proxy/router might read a different copy than the one verified.
            raise ValueError("duplicate inbound header names differing only in case")
        object.__setattr__(self, "headers", MappingProxyType(headers))
        object.__setattr__(self, "query", MappingProxyType(query))


class _SealedProof:
    """Base of the proofs: immutable, not subclassable, not copyable or picklable.

    The private token guards against accidental construction, not deliberate in-process forgery.
    """

    __slots__ = ()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # Only the proof classes defined in this module may exist (no mixing in, no re-basing).
        if cls.__module__ != __name__ or cls.__bases__ != (_SealedProof,):
            raise TypeError(f"{cls.__name__} cannot be subclassed")
        super().__init_subclass__(**kwargs)

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError(f"{type(self).__name__} is immutable")

    # Both pickle hooks and both copy hooks are blocked: each protocol consults a different one.
    def __reduce__(self) -> NoReturn:
        raise TypeError(f"{type(self).__name__} cannot be pickled")

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError(f"{type(self).__name__} cannot be pickled")

    def __copy__(self) -> NoReturn:
        raise TypeError(f"{type(self).__name__} cannot be copied")

    def __deepcopy__(self, memo: object) -> NoReturn:
        raise TypeError(f"{type(self).__name__} cannot be copied")


@final
class VerifiedRequest(_SealedProof):
    """Proof that a ``RawInboundRequest`` passed ``BaseInboundProvider.verify`` for one scope.

    ``claims`` is frozen only at the top level (nested values stay mutable). Claims are identity only (issuer,
    audience, key id...): they must never carry message content (text, sender, payload), which is parsed from
    ``request.body`` by ``_parse_verified``.
    """

    __slots__ = ("claims", "provider_key", "request", "scope")

    provider_key: str
    request: RawInboundRequest
    claims: Mapping[str, JsonValue]
    scope: InboundScope

    def __init__(
        self, *, _token: object, provider_key: str, request: RawInboundRequest, claims: Mapping[str, JsonValue],
        scope: InboundScope,
    ) -> None:
        if _token is not _VERIFY_TOKEN:
            raise TypeError("VerifiedRequest can only be created by BaseInboundProvider.verify")
        object.__setattr__(self, "provider_key", provider_key)
        object.__setattr__(self, "request", request)
        object.__setattr__(self, "claims", MappingProxyType(dict(claims)))
        object.__setattr__(self, "scope", scope)

    def __repr__(self) -> str:
        return f"VerifiedRequest(provider_key={self.provider_key!r}, scope={self.scope!r}, claims=<{len(self.claims)} claims>)"


@final
class ReplyReference(_SealedProof):
    """Where to answer one inbound event: bound to a provider and a scope, opaque outside the provider."""

    __slots__ = ("data", "provider_key", "scope")

    provider_key: str
    scope: InboundScope
    data: Mapping[str, str]

    def __init__(self, *, _token: object, provider_key: str, scope: InboundScope, data: Mapping[str, str]) -> None:
        if _token is not _VERIFY_TOKEN:
            raise TypeError("ReplyReference can only be created by BaseInboundProvider")
        object.__setattr__(self, "provider_key", provider_key)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "data", MappingProxyType(dict(data)))

    def to_storage(self) -> dict[str, str]:
        """Copy of the provider data, to persist with the event."""
        return dict(self.data)

    def __repr__(self) -> str:
        return f"ReplyReference(provider_key={self.provider_key!r}, scope={self.scope!r})"


@dataclass(frozen=True)
class InboundMessage:
    provider_key: str
    kind: InboundEventKind
    ignore_reason: str | None
    event_id: str | None = field(repr=False)
    external_conversation_id: str | None = field(repr=False)
    conversation_kind: ConversationKind | None
    addressed_to_bot: bool
    sender_id: str | None = field(repr=False)
    sender_display_name: str | None = field(repr=False)
    external_tenant_id: str | None = field(repr=False)
    text: str | None = field(repr=False)
    attachment_count: int
    reply_ref: ReplyReference | None = field(default=None, repr=False)


_GUARDED = ("verify", "parse", "restore_reply_reference", "send_reply", "send_typing")
_MUST_BE_ASYNC = ("_prepare_authentication", "_send_reply", "_send_typing", "test_connection")


class _InboundMeta(ABCMeta):
    def __setattr__(cls, name: str, value: object) -> None:
        if name in _GUARDED:
            raise AttributeError(f"{name} cannot be reassigned")
        super().__setattr__(name, value)


class BaseInboundProvider(metaclass=_InboundMeta):
    """Base class: the public flow is final; providers implement the ``_``-prefixed hooks and the config methods.

    ``_authenticate`` must be synchronous (all I/O goes in ``_prepare_authentication``), compare secrets in constant
    time (``hmac.compare_digest``), return at least one identifying claim and fail with ``InboundAuthError``.
    """

    descriptor: "ProviderDescriptor"

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in _GUARDED:
            if getattr(cls, name) is not getattr(BaseInboundProvider, name):
                raise TypeError(f"{cls.__name__} must not override {name}")
        for name in _MUST_BE_ASYNC:
            if not inspect.iscoroutinefunction(getattr(cls, name)):
                raise TypeError(f"{cls.__name__}.{name} must be async")
        if inspect.iscoroutinefunction(cls._authenticate):
            raise TypeError(f"{cls.__name__}._authenticate must be synchronous")

    def __setattr__(self, name: str, value: object) -> None:
        if name in _GUARDED:
            raise AttributeError(f"{name} cannot be reassigned")
        super().__setattr__(name, value)

    # ---- provider hooks -------------------------------------------------------------------------
    async def _prepare_authentication(self, raw: RawInboundRequest, settings: InboundSettingsBase) -> object | None:
        """Fetch whatever ``_authenticate`` needs (e.g. signing keys); the only place verification may do I/O.

        Raise ``InboundUnavailableError`` only when those keys cannot be fetched right now (never for bad
        credentials, nor before the cheap checks reject anonymous or garbage requests): the webhook answers 503.
        """
        return None

    @abstractmethod
    def _authenticate(
        self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
    ) -> Mapping[str, JsonValue]:
        """Authenticate ``raw`` synchronously and return identifying claims (identity only, never message content); raise ``InboundAuthError`` on failure."""

    @abstractmethod
    def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
        """Turn an already verified request into the provider-neutral fields.

        Any exception raised here (malformed payload) becomes ``ValueError("Malformed inbound payload")``
        in ``parse``; return an ``IGNORABLE`` ``ParsedInbound`` for well-formed events that need no turn.
        """

    @abstractmethod
    def _validate_reply_data(self, data: Mapping[str, str]) -> None:
        """Raise ``ValueError`` (without echoing ``data``) when ``data`` is not valid reply data."""

    @abstractmethod
    async def _send_reply(
        self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str,
    ) -> ReplyResult:
        """Send ``text`` as the answer described by ``data`` (``text`` is already length-checked).

        ``scope`` is the channel the reference was issued for (already checked): key per-channel state on it.
        """

    async def _send_typing(
        self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str],
    ) -> ReplyResult:
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED)

    # ---- public provider API --------------------------------------------------------------------
    @abstractmethod
    def parse_channel_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> InboundSettingsBase:
        """Validate stored channel settings; raise ``ValueError`` without echoing the input."""

    @abstractmethod
    def check_access(self, settings: InboundSettingsBase, message: InboundMessage) -> AccessDecision: ...

    @abstractmethod
    def provider_identity(self, settings: InboundSettingsBase) -> str | None:
        """Identity that must be unique across all channels of this provider, if any."""

    @abstractmethod
    async def test_connection(
        self, settings: InboundSettingsBase, scope: InboundScope | None = None,
    ) -> ConnectionTestResult:
        """Probe the credentials; ``scope`` is ``None`` while the channel does not exist yet."""

    @abstractmethod
    def example_channel(self) -> InboundChannelExample: ...

    @abstractmethod
    def describe_config(self) -> InboundConfigDescription: ...

    # ---- final flow -----------------------------------------------------------------------------
    @final
    async def verify(
        self, raw: RawInboundRequest, settings: InboundSettingsBase, scope: InboundScope,
    ) -> VerifiedRequest:
        self._check_settings(settings)
        if type(scope) is not InboundScope:
            raise TypeError("verify requires an InboundScope")
        # Fail closed. Errors are raised outside the handlers so the original is neither chained nor kept as
        # context (its text may carry request data); only the class name of unexpected errors is logged.
        code, unavailable = InboundErrorCode.AUTH_REJECTED, False  # unavailable: keys down, not a verdict
        try:
            material = await self._prepare_authentication(raw, settings)
            claims = await asyncio.to_thread(self._authenticate, raw, settings, material)  # sync CPU: off-loop
            if isinstance(claims, Mapping) and claims:
                return VerifiedRequest(
                    _token=_VERIFY_TOKEN, provider_key=self.descriptor.key, request=raw, claims=claims, scope=scope,
                )
        except InboundUnavailableError:
            unavailable = True
        except InboundAuthError as exc:
            # Defensive read: ``code`` could raise or return junk.
            stored = exc.__dict__.get("code")
            code = stored if isinstance(stored, InboundErrorCode) else InboundErrorCode.AUTH_REJECTED
        except PermissionError:
            pass  # a plain authentication failure
        except Exception as exc:  # noqa: BLE001 - never leak provider error details
            logger.warning("Inbound verification failed: %s", type(exc).__name__)
        if unavailable:
            raise InboundUnavailableError from None  # fixed message, no chaining
        raise InboundAuthError(code) from None

    @final
    def parse(self, verified: VerifiedRequest, *, scope: InboundScope) -> InboundMessage:
        if not isinstance(verified, VerifiedRequest):
            raise TypeError("parse requires a VerifiedRequest issued by verify")
        if verified.provider_key != self.descriptor.key:
            raise TypeError("VerifiedRequest was issued by a different provider")
        if type(scope) is not InboundScope or verified.scope != scope:
            raise TypeError("VerifiedRequest was issued for a different scope")
        try:
            parsed = self._parse_verified(verified)
        except Exception as exc:  # noqa: BLE001 - attacker-shaped payloads must not leak details or raw errors
            logger.warning("Inbound payload rejected: %s", type(exc).__name__)
            raise ValueError("Malformed inbound payload") from None
        if not isinstance(parsed, ParsedInbound):
            raise TypeError("_parse_verified must return a ParsedInbound")
        reply_ref = None if parsed.reply_data is None else self.restore_reply_reference(verified.scope, parsed.reply_data)
        return InboundMessage(
            provider_key=verified.provider_key, kind=parsed.kind, ignore_reason=parsed.ignore_reason,
            event_id=parsed.event_id, external_conversation_id=parsed.external_conversation_id,
            conversation_kind=parsed.conversation_kind, addressed_to_bot=parsed.addressed_to_bot,
            sender_id=parsed.sender_id, sender_display_name=parsed.sender_display_name,
            external_tenant_id=parsed.external_tenant_id, text=parsed.text,
            attachment_count=parsed.attachment_count, reply_ref=reply_ref,
        )

    @final
    def restore_reply_reference(self, scope: InboundScope, data: Mapping[str, str]) -> ReplyReference:
        """Mint a reference for ``data`` after provider validation, bound to this provider and ``scope``.

        The caller must load ``data`` from an event of ``scope`` (e.g. the stored row of that channel).
        """
        if type(scope) is not InboundScope:
            raise TypeError("restore_reply_reference requires an InboundScope")
        if not isinstance(data, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise TypeError("reply data must map strings to strings")
        self._validate_reply_data(data)
        return ReplyReference(_token=_VERIFY_TOKEN, provider_key=self.descriptor.key, scope=scope, data=data)

    @final
    async def send_reply(
        self, settings: InboundSettingsBase, scope: InboundScope, ref: ReplyReference, text: str,
    ) -> ReplyResult:
        self._check_reply_target(settings, scope, ref)
        if not isinstance(text, str):
            raise TypeError("reply text must be a string")
        if not text or len(text) > self._inbound_capabilities().max_reply_chars:
            return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_TOO_LONG)
        return await self._call_provider(self._send_reply(settings, scope, ref.data, text))

    @final
    async def send_typing(self, settings: InboundSettingsBase, scope: InboundScope, ref: ReplyReference) -> ReplyResult:
        self._check_reply_target(settings, scope, ref)
        if not self._inbound_capabilities().typing_indicator:
            return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED)
        return await self._call_provider(self._send_typing(settings, scope, ref.data))

    # ---- internals ------------------------------------------------------------------------------
    def _inbound_capabilities(self) -> "InboundCapabilities":
        if self.descriptor.inbound is None:
            raise TypeError("provider declares no inbound capabilities")
        return self.descriptor.inbound

    def _check_settings(self, settings: object) -> None:
        if not isinstance(settings, InboundSettingsBase) or settings.provider_key != self.descriptor.key:
            raise TypeError("settings do not belong to this provider")

    def _check_reply_target(self, settings: object, scope: object, ref: object) -> None:
        self._check_settings(settings)
        if not isinstance(ref, ReplyReference):
            raise TypeError("a ReplyReference is required")
        if type(scope) is not InboundScope or ref.provider_key != self.descriptor.key or ref.scope != scope:
            raise TypeError("ReplyReference was issued for a different provider or scope")

    @staticmethod
    async def _call_provider(call: Awaitable[ReplyResult]) -> ReplyResult:
        unknown = ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.INTERNAL_ERROR)  # it may have been sent: no retry
        try:
            result = await call
            if type(result) is not ReplyResult:
                raise TypeError(type(result).__name__)
            return replace(result)  # re-validates the fields
        except Exception as exc:  # noqa: BLE001
            logger.warning("Inbound provider call failed: %s", type(exc).__name__)
            return unknown


__all__ = ["BaseInboundProvider", "InboundMessage", "RawInboundRequest", "ReplyReference", "VerifiedRequest"]
