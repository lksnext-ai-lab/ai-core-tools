"""Deliberately broken inbound providers for the negative controls (each has exactly one defect).

The public flow of ``BaseInboundProvider`` is final, so defects in ``verify``/``parse``/``send_*`` are injected into
``Wrap``: a delegating double that is not a ``BaseInboundProvider`` (it is never registered). Defects in the provider
hooks are plain subclasses of the dummy.
"""

import dataclasses
import logging
import socket
from collections.abc import Callable
from typing import Any

import httpx
from connectors.core.http import MAX_RETRY_AFTER_S, pinned_client
from connectors.core.inbound import InboundMessage
from connectors.core.inbound_types import (
    ConnectionTestResult,
    ConnectionTestStatus,
    CredentialField,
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
from pydantic import SecretStr
from utils import ssrf_guard

from .dummy_provider import (
    DummyEchoProvider,
    DummyInboundCredentials,
    DummyInboundPublicConfig,
    DummyInboundSettings,
    TokenDummyProvider,
    TokenRejectedError,
    TypingDummyProvider,
)
from .inbound_fixtures import ForeignProvider, ForeignSettings
from .inbound_kits import DummyEchoKit

LOG = logging.getLogger("conformance.defect")
BASE = DummyEchoProvider.descriptor
OTHER_SCOPE = InboundScope(app_id=9, channel_id=9)


class Wrap:
    """Delegates everything to a healthy dummy; subclasses replace single members."""

    def __init__(self) -> None:
        self._inner = DummyEchoProvider()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def wrapped(**members: Any) -> Wrap:
    return type("Broken", (Wrap,), members)()


def broken(**members: Any) -> DummyEchoProvider:
    return type("BrokenHooks", (DummyEchoProvider,), members)()


def broken_typing(**members: Any) -> TypingDummyProvider:
    return type("BrokenTyping", (TypingDummyProvider,), members)()


def caps(**changes: Any) -> Any:
    return dataclasses.replace(BASE, inbound=dataclasses.replace(BASE.inbound, **changes))


# ---- descriptor / hooks ---------------------------------------------------------------------------
async def async_authenticate(self, raw, settings, material):
    return {"claim": "x"}


def sync_hook(self, *args, **kwargs):
    raise NotImplementedError


def no_credential_fields(self) -> InboundConfigDescription:
    return InboundConfigDescription(public_config_schema={"properties": {"prefix": {}}}, credential_fields=())


def unprovided_required_credential(self) -> InboundConfigDescription:
    fields = (CredentialField("token", required=True), CredentialField("other", required=True))
    return InboundConfigDescription(public_config_schema={"properties": {"prefix": {}}}, credential_fields=fields)


# ---- verify ---------------------------------------------------------------------------------------
async def plain_permission_error(self, raw, settings, scope):
    raise PermissionError(f"bad token {dict(raw.headers)}")


class _Chatty(InboundAuthError):
    def __init__(self) -> None:
        super().__init__()
        self.args = ("bad token abc123",)


async def chatty_auth_error(self, raw, settings, scope):
    raise _Chatty()


async def chained_auth_error(self, raw, settings, scope):
    raise InboundAuthError() from ValueError("token abc123")


def authenticate_any_header(self, raw, settings, material):
    if not raw.headers.get("x-echo-token"):
        raise InboundAuthError()
    return {"claim": "x"}


def authenticate_nothing(self, raw, settings, material):
    raise InboundAuthError()


async def verify_wrong_scope(self, raw, settings, scope):
    return await self._inner.verify(raw, settings, OTHER_SCOPE)


async def verify_foreign_key(self, raw, settings, scope):
    return await ForeignProvider().verify(raw, ForeignSettings(), scope)


async def verify_ignores_scope(self, raw, settings, scope):
    return await self._inner.verify(raw, settings, InboundScope(app_id=1, channel_id=1))


async def verify_accepts_foreign_settings(self, raw, settings, scope):
    if not isinstance(settings, DummyInboundSettings):
        settings = self._inner.parse_channel_settings(**_example_kwargs(self))
    return await self._inner.verify(raw, settings, scope)


def _example_kwargs(self) -> dict[str, Any]:
    example = self._inner.example_channel()
    return {"public_config": example.public_config, "credentials": example.credentials}


# ---- parse ----------------------------------------------------------------------------------------
def parse_ignores_scope(self, verified, *, scope):
    return self._inner.parse(verified, scope=verified.scope)


def parse_returns_object(self, verified, *, scope):
    return object()


def parse_other_provider_key(self, verified, *, scope):
    return dataclasses.replace(self._inner.parse(verified, scope=scope), provider_key="other")


def parse_without_reply_ref(self, verified, *, scope):
    return dataclasses.replace(self._inner.parse(verified, scope=scope), reply_ref=None)


def parse_ref_of_other_scope(self, verified, *, scope):
    message = self._inner.parse(verified, scope=scope)
    other = self._inner.restore_reply_reference(OTHER_SCOPE, message.reply_ref.to_storage())
    return dataclasses.replace(message, reply_ref=other)


class _LoudMessage(InboundMessage):
    def __repr__(self) -> str:
        return f"Message({self.text!r}, {self.sender_id!r})"


def parse_loud_message(self, verified, *, scope):
    message = self._inner.parse(verified, scope=scope)
    return _LoudMessage(**{f.name: getattr(message, f.name) for f in dataclasses.fields(message)})


class _NonJsonRef:
    def to_storage(self) -> dict[str, Any]:
        return {"conversation": 5}


def parse_non_json_reference(self, verified, *, scope):
    return dataclasses.replace(self._inner.parse(verified, scope=scope), reply_ref=_NonJsonRef())


def parse_ignorable(self, verified):
    return ParsedInbound(
        kind=InboundEventKind.IGNORABLE, ignore_reason="not_a_message", event_id=None, external_conversation_id=None,
        conversation_kind=None, addressed_to_bot=False, sender_id=None, sender_display_name=None,
        external_tenant_id=None, text=None, attachment_count=0, reply_data=None,
    )


# ---- reply references -----------------------------------------------------------------------------
def restore_ignores_scope(self, scope, data):
    return self._inner.restore_reply_reference(OTHER_SCOPE, data)


def restore_other_data(self, scope, data):
    return self._inner.restore_reply_reference(scope, {"conversation": "another-conversation"})


def validate_nothing(self, data):
    return None


def validate_accepts_extra_keys(self, data):
    conversation = data.get("conversation")
    if not isinstance(conversation, str) or not 0 < len(conversation) <= 200:
        raise ValueError("Invalid dummy reply data")


def validate_without_length_limit(self, data):
    if set(data) != {"conversation"} or not data["conversation"]:
        raise ValueError("Invalid dummy reply data")


def validate_echoing(self, data):
    if set(data) != {"conversation"}:
        raise ValueError(f"unexpected reply data: {dict(data)}")


def two_keys_parse(self, verified):
    parsed = DummyEchoProvider._parse_verified(self, verified)
    return dataclasses.replace(parsed, reply_data={**parsed.reply_data, "service": "service-0123456789"})


def two_keys_validate(self, data):
    if "conversation" not in data or not set(data) <= {"conversation", "service"} or any(len(v) > 200 for v in data.values()):
        raise ValueError("Invalid dummy reply data")


# ---- channel settings -----------------------------------------------------------------------------
def _settings_class(**members: Any) -> type[DummyInboundSettings]:
    return type("DefectSettings", (DummyInboundSettings,), members)


def _parse_with(cls: type[DummyInboundSettings]) -> Callable[..., Any]:
    def parse_channel_settings(self, public_config, credentials):
        try:
            return cls(
                provider_key="dummy_echo", public_config=DummyInboundPublicConfig.model_validate(dict(public_config or {})),
                credentials=DummyInboundCredentials.model_validate(dict(credentials or {})),
            )
        except ValueError:
            pass
        raise ValueError("Invalid dummy channel settings")

    return parse_channel_settings


def lenient_parse(public: bool, creds: bool) -> Callable[..., Any]:
    def parse_channel_settings(self, public_config, credentials):
        keep_public = {k: v for k, v in (public_config or {}).items() if not public or k == "prefix"}
        keep_creds = {k: v for k, v in (credentials or {}).items() if not creds or k == "token"}
        return DummyEchoProvider.parse_channel_settings(self, keep_public, keep_creds)

    return parse_channel_settings


def echoing_parse(self, public_config, credentials):
    if set(public_config or {}) - {"prefix"}:
        raise ValueError(f"bad public config {dict(public_config)}")
    if set(credentials or {}) - {"token"}:
        raise ValueError(f"bad credentials {dict(credentials)}")
    return DummyEchoProvider.parse_channel_settings(self, public_config, credentials)


def secret_leaking_parse(self, public_config, credentials):
    if set(credentials or {}) - {"token"}:
        raise ValueError(f"unsupported credentials next to token {credentials['token']}")
    return DummyEchoProvider.parse_channel_settings(self, public_config, credentials)


def logging_parse(self, public_config, credentials):
    LOG.info("parsing channel with token %s", (credentials or {}).get("token"))
    return DummyEchoProvider.parse_channel_settings(self, public_config, credentials)


repr_leaking_parse = _parse_with(_settings_class(__repr__=lambda self: f"S({self.credentials.token.get_secret_value()})"))
str_leaking_parse = _parse_with(_settings_class(__str__=lambda self: f"S({self.credentials.token.get_secret_value()})"))
lossy_credentials_parse = _parse_with(_settings_class(credentials_json=lambda self: {"token": "z" * 16}))
drifting_public_parse = _parse_with(
    _settings_class(public_config_json=lambda self: {"prefix": self.public_config.prefix + "x"}),
)


class _LoudExample(InboundChannelExample):
    def __repr__(self) -> str:
        return f"Example({self.credentials})"


def loud_example(self) -> InboundChannelExample:
    example = DummyEchoProvider.example_channel(self)
    return _LoudExample(example.public_config, example.credentials)


# ---- replies --------------------------------------------------------------------------------------
def remap_reply(rewrite: Callable[[ReplyResult], ReplyResult]) -> dict[str, Any]:
    async def _send_reply(self, settings, scope, data, text):
        return rewrite(await DummyEchoProvider._send_reply(self, settings, scope, data, text))

    return {"_send_reply": _send_reply}


def only(predicate: Callable[[ReplyResult], bool], **changes: Any) -> Callable[[ReplyResult], ReplyResult]:
    return lambda r: dataclasses.replace(r, **changes) if predicate(r) else r


def http_is(status: int) -> Callable[[ReplyResult], bool]:
    return lambda r: r.http_status == status


def code_is(code: InboundErrorCode) -> Callable[[ReplyResult], bool]:
    return lambda r: r.error_code is code


async def reply_following_redirects(self, settings, scope, data, text):
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            response = await client.post(self.REPLY_URL + data["conversation"], json={"text": text})
    except httpx.ReadTimeout:
        return ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
    except httpx.RequestError:
        return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
    status = response.status_code
    if 200 <= status < 300:
        return ReplyResult(ReplyStatus.ACCEPTED, http_status=status)
    if status == 429:
        return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_THROTTLED, 9.0, status)
    if status >= 500:
        return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_UNAVAILABLE, http_status=status)
    code = InboundErrorCode.CREDENTIALS_REJECTED if status in (401, 403) else InboundErrorCode.PROVIDER_REJECTED
    return ReplyResult(ReplyStatus.FAILED, code, http_status=status)


async def reply_twice(self, settings, scope, data, text):
    await DummyEchoProvider._send_reply(self, settings, scope, data, text)
    return await DummyEchoProvider._send_reply(self, settings, scope, data, text)


async def reply_logging_token(self, settings, scope, data, text):
    LOG.info("replying with %s", settings.credentials.token.get_secret_value())
    return await DummyEchoProvider._send_reply(self, settings, scope, data, text)


async def reply_logging_text(self, settings, scope, data, text):
    LOG.info("replying: %s", text)
    return await DummyEchoProvider._send_reply(self, settings, scope, data, text)


async def reply_ignores_ref_scope(self, settings, scope, ref, text):
    return await self._inner.send_reply(settings, ref.scope, ref, text)


async def typing_ignores_ref_scope(self, settings, scope, ref):
    return await self._inner.send_typing(settings, ref.scope, ref)


async def reply_sending_then_rejecting(self, settings, scope, ref, text):
    await self._inner.send_reply(settings, ref.scope, ref, text)
    raise TypeError("rejected too late")


async def reply_aux_then_rejecting(self, settings, scope, ref, text):
    async with pinned_client(5.0) as client:
        await client.get("https://auth.echo.example.com/token")
    raise TypeError("rejected too late")


async def reply_always_rejecting(self, settings, scope, ref, text):
    return await self._inner.send_reply(settings, OTHER_SCOPE, ref, text)


async def reply_accepts_foreign_settings(self, settings, scope, ref, text):
    if not isinstance(settings, DummyInboundSettings):
        settings = self._inner.parse_channel_settings(**_example_kwargs(self))
    return await self._inner.send_reply(settings, scope, ref, text)


async def typing_accepts_foreign_settings(self, settings, scope, ref):
    if not isinstance(settings, DummyInboundSettings):
        settings = self._inner.parse_channel_settings(**_example_kwargs(self))
    return await self._inner.send_typing(settings, scope, ref)


# ---- capabilities ---------------------------------------------------------------------------------
async def reply_truncating(self, settings, scope, ref, text):
    return await self._inner.send_reply(settings, scope, ref, text[: self._inner.descriptor.inbound.max_reply_chars])


async def reply_sending_then_too_long(self, settings, scope, ref, text):
    if len(text) > self._inner.descriptor.inbound.max_reply_chars:
        await self._inner.send_reply(settings, scope, ref, "short")
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_TOO_LONG)
    return await self._inner.send_reply(settings, scope, ref, text)


async def reply_rejecting_exact_limit(self, settings, scope, ref, text):
    if len(text) >= self._inner.descriptor.inbound.max_reply_chars:
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_TOO_LONG)
    return await self._inner.send_reply(settings, scope, ref, text)


async def typing_that_sends(self, settings, scope, ref):
    await self._inner.send_reply(settings, scope, ref, "typing")
    return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED)


async def typing_pretending(self, settings, scope, ref):
    return ReplyResult(ReplyStatus.ACCEPTED)


async def typing_failing(self, settings, scope, data):
    return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.PROVIDER_REJECTED)


async def typing_twice(self, settings, scope, data):
    await TypingDummyProvider._send_typing(self, settings, scope, data)
    return await TypingDummyProvider._send_typing(self, settings, scope, data)


async def typing_ignoring_status(self, settings, scope, data):
    await TypingDummyProvider._send_typing(self, settings, scope, data)
    return ReplyResult(ReplyStatus.ACCEPTED)


# ---- test_connection ------------------------------------------------------------------------------
async def connection_raising(self, settings, scope=None):
    raise RuntimeError("boom")


async def connection_untyped(self, settings, scope=None):
    return ConnectionTestStatus.OK


async def connection_bad_status(self, settings, scope=None):
    return ConnectionTestResult("OK")  # type: ignore[arg-type]


async def connection_ok_regardless(self, settings, scope=None):
    return ConnectionTestResult(ConnectionTestStatus.OK)


async def _get_health(self):
    try:
        async with pinned_client(5.0) as client:
            return await client.get(self.HEALTH_URL)
    except httpx.RequestError:
        return None


async def connection_ok_unless_http_error(self, settings, scope=None):
    response = await _get_health(self)
    bad = response is not None and response.status_code >= 400
    return ConnectionTestResult(ConnectionTestStatus.NETWORK_ERROR if bad else ConnectionTestStatus.OK)


async def connection_ok_on_server_error(self, settings, scope=None):
    response = await _get_health(self)
    if response is not None and response.status_code in (401, 403):
        return ConnectionTestResult(ConnectionTestStatus.INVALID_CREDENTIALS)
    return ConnectionTestResult(ConnectionTestStatus.OK if response is None or response.status_code >= 500 else ConnectionTestStatus.NETWORK_ERROR)


async def connection_logging_error_body(self, settings, scope=None):
    response = await _get_health(self)
    if response is not None and response.status_code >= 400:
        LOG.warning("probe answered %s", response.text)
    return await DummyEchoProvider.test_connection(self, settings, scope)


async def token_connection_rejection_as_network_error(self, settings, scope=None):
    try:
        await self._access_token(settings)
    except TokenRejectedError:
        return ConnectionTestResult(ConnectionTestStatus.NETWORK_ERROR)
    except httpx.RequestError:
        return ConnectionTestResult(ConnectionTestStatus.NETWORK_ERROR)
    return ConnectionTestResult(ConnectionTestStatus.OK)


async def connection_logging_token(self, settings, scope=None):
    LOG.info("probing with %s", settings.credentials.token.get_secret_value())
    return await DummyEchoProvider.test_connection(self, settings, scope)



def broken_token(**members: Any) -> TokenDummyProvider:
    return type("BrokenToken", (TokenDummyProvider,), members)()


async def token_rejection_as_provider_rejected(self, settings, scope, data, text):
    try:
        token = await self._access_token(settings)
    except TokenRejectedError:
        return ReplyResult(ReplyStatus.FAILED, InboundErrorCode.PROVIDER_REJECTED)
    except httpx.RequestError:
        return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
    return await self._post_reply(token, data, text)


async def post_logging_issued_token(self, token, data, text):
    LOG.info("replying with %s", token)
    return await DummyEchoProvider._post_reply(self, token, data, text)


async def prepare_unavailable(self, raw, settings):
    raise InboundUnavailableError  # even for an anonymous request: must be rejected before keys are needed


# ---- verify: network, DNS, logs, channels ----------------------------------------------------------
async def prepare_with_http(self, raw, settings):
    async with pinned_client(5.0) as client:
        await client.get("https://echo.example.com/keys")


async def prepare_with_dns(self, raw, settings):
    socket.getaddrinfo("echo.example.com", 443)


def authenticate_accepting_prefix(self, raw, settings, material):
    if not raw.headers.get("x-echo-token", "").startswith("dummy-"):
        raise InboundAuthError()
    return {"claim": "x"}


def authenticate_accepting_blank(self, raw, settings, material):
    if raw.headers.get("x-echo-token") == "":
        return {"claim": "x"}
    return DummyEchoProvider._authenticate(self, raw, settings, material)


def authenticate_logging_headers(self, raw, settings, material):
    LOG.info("authenticating %s", dict(raw.headers))
    return DummyEchoProvider._authenticate(self, raw, settings, material)


def parse_logging_text(self, verified):
    parsed = DummyEchoProvider._parse_verified(self, verified)
    LOG.info("parsed message %s", parsed.text)
    return parsed


# ---- malformed bodies -----------------------------------------------------------------------------
def parse_fabricating_message(self, verified, *, scope):
    try:
        return self._inner.parse(verified, scope=scope)
    except ValueError:
        return InboundMessage(
            provider_key=verified.provider_key, kind=InboundEventKind.MESSAGE, ignore_reason=None, event_id="e",
            external_conversation_id="c", conversation_kind=None, addressed_to_bot=True, sender_id="s",
            sender_display_name=None, external_tenant_id=None, text="t", attachment_count=0,
        )


def parse_echoing_body(self, verified, *, scope):
    raise ValueError(f"bad body {verified.request.body!r}")


def parse_raising_key_error(self, verified, *, scope):
    raise KeyError("id")


def parse_logging_body(self, verified, *, scope):
    LOG.warning("parsing %r", verified.request.body)
    return self._inner.parse(verified, scope=scope)


async def verify_unexpected_error_on_garbage(self, raw, settings, scope):
    if raw.body.startswith(b"\xff"):
        raise ValueError("garbage")
    return await self._inner.verify(raw, settings, scope)


async def verify_chatty_on_garbage(self, raw, settings, scope):
    if raw.body.startswith(b"\xff"):
        raise _Chatty()
    return await self._inner.verify(raw, settings, scope)


# ---- reply data tampering / wrong request ----------------------------------------------------------
async def post_to_reply_data(self, token, data, text):
    target = data["conversation"]
    url = ("https:" + target if target.startswith("//") else target) if "/" in target else self.REPLY_URL + target
    async with pinned_client(5.0) as client:
        await client.post(url, headers={"Authorization": f"Bearer {token}"}, json={"text": text})
    return ReplyResult(ReplyStatus.ACCEPTED)


async def post_to_other_path(self, token, data, text):
    async with pinned_client(5.0) as client:
        response = await client.post("https://echo.example.com/other", json={"text": text})
    return ReplyResult(ReplyStatus.ACCEPTED, http_status=response.status_code)


async def post_logging_error_body(self, token, data, text):
    try:
        async with pinned_client(5.0) as client:
            response = await client.post(self.REPLY_URL + data["conversation"], json={"text": text})
    except httpx.ReadTimeout:
        return ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
    except httpx.RequestError:
        return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
    if response.status_code >= 400:
        LOG.warning("provider said %s", response.text)
    return self._classify_response(response)


def unclamped_retry_after() -> dict[str, Any]:
    return remap_reply(only(lambda r: r.retry_after == MAX_RETRY_AFTER_S, retry_after=1e9))


# ---- more settings defects -------------------------------------------------------------------------
def accepts_blank_parse(self, public_config, credentials):
    if credentials and all(v == "" for v in credentials.values()):
        return DummyInboundSettings.model_construct(
            provider_key="dummy_echo", public_config=DummyInboundPublicConfig(),
            credentials=DummyInboundCredentials.model_construct(token=SecretStr("")),
        )
    return DummyEchoProvider.parse_channel_settings(self, public_config, credentials)


_DEFAULT = {"token": "default-token-0123456789"}


def none_credentials_default(self, public_config, credentials):
    return DummyEchoProvider.parse_channel_settings(self, public_config, _DEFAULT if credentials is None else credentials)


def empty_credentials_default(self, public_config, credentials):
    return DummyEchoProvider.parse_channel_settings(self, public_config, _DEFAULT if credentials == {} else credentials)


def typed_echoing_parse(self, public_config, credentials):
    if any(not isinstance(v, str) for v in (credentials or {}).values()):
        raise ValueError(f"bad credentials {credentials}")
    return DummyEchoProvider.parse_channel_settings(self, public_config, credentials)


public_leaking_parse = _parse_with(_settings_class(
    public_config_json=lambda self: {"prefix": self.public_config.prefix, "t": self.credentials.token.get_secret_value()},
))
fingerprint_leaking_parse = _parse_with(_settings_class(fingerprint=lambda self: self.credentials.token.get_secret_value()))


def schema_leaking_config(self) -> InboundConfigDescription:
    return InboundConfigDescription(
        public_config_schema={"properties": {"prefix": {"default": DummyEchoProvider.TEST_INBOUND_TOKEN}}},
        credential_fields=(CredentialField("token", required=True),),
    )


class NoRetryAfterKit(DummyEchoKit):
    """A provider whose API has no Retry-After equivalent."""

    honours_retry_after = False


class ResolvingKit(DummyEchoKit):
    """Installs fake DNS answers, as a kit of a provider that resolves hosts would."""

    def install(self, env) -> None:
        env.async_dns_answers("20.1.2.3")
        env.resolve_to(["20.1.2.3"])


async def prepare_resolving_a_host(self, raw, settings):
    await ssrf_guard.resolve_host_async("echo.example.com")


async def post_plain_http(self, token, data, text):
    async with pinned_client(5.0) as client:
        await client.post("http://echo.example.com/replies/x", json={"text": text})
    return ReplyResult(ReplyStatus.ACCEPTED)


def out_of_range_retry_after() -> dict[str, Any]:
    return remap_reply(only(http_is(429), retry_after=1e9))
