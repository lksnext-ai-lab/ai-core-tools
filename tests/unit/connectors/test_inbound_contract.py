"""Contract tests for the inbound provider primitives (scope binding, fail-closed verification, replies)."""

import asyncio
import copy
import dataclasses
import logging
import pickle
import typing
from collections.abc import Mapping
from types import SimpleNamespace

import pytest
from connectors.core import inbound as inbound_module
from connectors.core.contracts import (
    Direction,
    InboundCapabilities,
    InboundProvider,
    ProviderDescriptor,
)
from connectors.core.inbound import (
    BaseInboundProvider,
    InboundMessage,
    RawInboundRequest,
    ReplyReference,
    VerifiedRequest,
    _SealedProof,
)
from connectors.core.inbound_types import (
    AccessDecision,
    ConnectionTestResult,
    ConnectionTestStatus,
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
from connectors.core.messages import JsonDict, JsonValue
from connectors.core.settings import InboundSettingsBase
from pydantic import SecretStr

SECRET = "super-secret-value"
SCOPE = InboundScope(app_id=1, channel_id=10)
MAX_REPLY = 20


class _Settings(InboundSettingsBase):
    provider_key: str
    secret: SecretStr = SecretStr("settings-secret")

    def public_config_json(self) -> JsonDict:
        return {"mode": "test"}

    def credentials_json(self) -> dict[str, str]:
        return {"secret": self.secret.get_secret_value()}


def _settings(key: str = "echo", secret: str = "settings-secret") -> _Settings:
    return _Settings(provider_key=key, secret=SecretStr(secret))


def _raw(secret: str = "ok") -> RawInboundRequest:
    return RawInboundRequest(
        method="POST", path="/x", headers={"x-test-secret": secret}, query={}, body=SECRET.encode(),
    )


class _Echo(BaseInboundProvider):
    descriptor = ProviderDescriptor(
        key="echo", name="Echo", directions=frozenset({Direction.INBOUND}), outbound=None,
        inbound=InboundCapabilities(max_reply_chars=MAX_REPLY),
    )
    sent: list[tuple[str, str]]

    def __init__(self) -> None:
        self.sent = []

    def _authenticate(
        self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
    ) -> Mapping[str, JsonValue]:
        if raw.headers.get("x-test-secret") != "ok":
            raise PermissionError("bad secret")
        return {"user": "u1"}

    def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
        return ParsedInbound(
            kind=InboundEventKind.MESSAGE, ignore_reason=None, event_id="e1", external_conversation_id="c",
            conversation_kind=ConversationKind.PERSONAL, addressed_to_bot=True, sender_id="u1", sender_display_name="Visible Name",
            external_tenant_id="tenant-1", text=verified.request.body.decode(), attachment_count=0,
            reply_data={"conversation": "c"},
        )

    def _validate_reply_data(self, data: Mapping[str, str]) -> None:
        if set(data) != {"conversation"}:
            raise ValueError("invalid reply data")

    async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
        self.sent.append((data["conversation"], text))
        return ReplyResult(ReplyStatus.ACCEPTED)

    def parse_channel_settings(
        self, public_config: Mapping[str, JsonValue] | None, credentials: Mapping[str, str] | None,
    ) -> InboundSettingsBase:
        return _settings(self.descriptor.key)

    def check_access(self, settings: InboundSettingsBase, message: InboundMessage) -> AccessDecision:
        return AccessDecision(True)

    def provider_identity(self, settings: InboundSettingsBase) -> str | None:
        return None

    async def test_connection(self, settings: InboundSettingsBase, scope: InboundScope | None = None) -> ConnectionTestResult:
        return ConnectionTestResult(ConnectionTestStatus.OK)

    def example_channel(self) -> InboundChannelExample:
        return InboundChannelExample({"mode": "test"}, {"secret": "settings-secret"})

    def describe_config(self) -> InboundConfigDescription:
        return InboundConfigDescription({}, ())


class _Other(_Echo):
    descriptor = ProviderDescriptor(
        key="other", name="Other", directions=frozenset({Direction.INBOUND}), outbound=None,
        inbound=InboundCapabilities(max_reply_chars=MAX_REPLY),
    )


async def _verified(provider: BaseInboundProvider | None = None, scope: InboundScope = SCOPE) -> VerifiedRequest:
    provider = provider or _Echo()
    return await provider.verify(_raw(), _settings(provider.descriptor.key), scope)


async def _reference(provider: BaseInboundProvider | None = None, scope: InboundScope = SCOPE) -> ReplyReference:
    provider = provider or _Echo()
    message = provider.parse(await _verified(provider, scope), scope=scope)
    assert message.reply_ref is not None
    return message.reply_ref


def test_direct_construction_rejected() -> None:
    with pytest.raises(TypeError):
        VerifiedRequest(_token=object(), provider_key="echo", request=_raw(), claims={}, scope=SCOPE)
    with pytest.raises(TypeError):  # missing token entirely
        VerifiedRequest(provider_key="echo", request=_raw(), claims={}, scope=SCOPE)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        ReplyReference(_token=object(), provider_key="echo", scope=SCOPE, data={})
    with pytest.raises(TypeError):
        ReplyReference(provider_key="echo", scope=SCOPE, data={})  # type: ignore[call-arg]


def test_subclassing_rejected() -> None:
    with pytest.raises(TypeError):
        type("Sub", (VerifiedRequest,), {})
    with pytest.raises(TypeError):
        type("Sub", (ReplyReference,), {})


def test_sealing_cannot_be_bypassed_by_rebasing_or_mixing() -> None:
    with pytest.raises(TypeError):
        type("S", (VerifiedRequest, _SealedProof), {})
    with pytest.raises(TypeError):
        type("S", (ReplyReference, _SealedProof), {})
    with pytest.raises(TypeError):
        type("S", (_SealedProof,), {})  # a direct subclass from outside the module


@pytest.mark.asyncio
async def test_immutable_and_not_copyable() -> None:
    vr = await _verified()
    with pytest.raises(AttributeError):
        vr.provider_key = "x"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        vr.extra = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del vr.claims
    with pytest.raises(TypeError):
        vr.claims["user"] = "evil"  # type: ignore[index]
    with pytest.raises(TypeError):
        copy.copy(vr)
    with pytest.raises(TypeError):
        copy.deepcopy(vr)
    with pytest.raises(TypeError):
        pickle.dumps(vr)


@pytest.mark.asyncio
async def test_reply_reference_immutable_and_not_copyable() -> None:
    ref = await _reference()
    with pytest.raises(AttributeError):
        ref.scope = InboundScope(2, 20)  # type: ignore[misc]
    with pytest.raises(AttributeError):
        del ref.data
    with pytest.raises(TypeError):
        ref.data["conversation"] = "evil"  # type: ignore[index]
    with pytest.raises(TypeError):
        copy.copy(ref)
    with pytest.raises(TypeError):
        copy.deepcopy(ref)
    with pytest.raises(TypeError):
        pickle.dumps(ref)


@pytest.mark.asyncio
async def test_verify_and_parse_roundtrip() -> None:
    p = _Echo()
    vr = await _verified(p)
    assert isinstance(vr, VerifiedRequest)
    assert (vr.provider_key, vr.scope) == ("echo", SCOPE)
    message = p.parse(vr, scope=SCOPE)
    assert (message.provider_key, message.text, message.event_id) == ("echo", SECRET, "e1")
    assert message.reply_ref is not None
    assert message.reply_ref.scope == SCOPE
    assert message.reply_ref.to_storage() == {"conversation": "c"}


@pytest.mark.asyncio
async def test_to_storage_returns_a_copy() -> None:
    ref = await _reference()
    ref.to_storage()["conversation"] = "evil"
    assert ref.to_storage() == {"conversation": "c"}


@pytest.mark.asyncio
async def test_verify_bad_secret() -> None:
    with pytest.raises(PermissionError):
        await _Echo().verify(_raw("nope"), _settings(), SCOPE)


class _KeysDown(_Echo):
    async def _prepare_authentication(self, raw: RawInboundRequest, settings: InboundSettingsBase) -> object | None:
        raise InboundUnavailableError


@pytest.mark.asyncio
async def test_verify_signals_temporary_unavailability_apart_from_authentication_failure() -> None:
    with pytest.raises(InboundUnavailableError) as exc:
        await _KeysDown().verify(_raw("nope"), _settings("echo"), SCOPE)
    assert not isinstance(exc.value, PermissionError)  # a retryable signal, never an authentication verdict
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


@pytest.mark.asyncio
async def test_authenticate_runs_off_the_event_loop_thread() -> None:
    import threading

    seen: list[int] = []

    class _Probe(_Echo):
        def _authenticate(self, raw, settings, material):  # type: ignore[no-untyped-def]
            seen.append(threading.get_ident())
            return {"user": "u1"}

    await _Probe().verify(_raw(), _settings(), SCOPE)
    assert seen and seen[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_verify_rejects_foreign_settings_and_bad_scope() -> None:
    with pytest.raises(TypeError):
        await _Echo().verify(_raw(), _settings("other"), SCOPE)
    with pytest.raises(TypeError):
        await _Echo().verify(_raw(), SimpleNamespace(provider_key="echo"), SCOPE)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await _Echo().verify(_raw(), _settings(), (1, 10))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_parse_rejects_non_verified() -> None:
    forged = SimpleNamespace(provider_key="echo", request=_raw(), claims={}, scope=SCOPE)
    with pytest.raises(TypeError):
        _Echo().parse(forged, scope=SCOPE)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_parse_rejects_other_provider() -> None:
    vr = await _verified(_Other())
    with pytest.raises(TypeError):
        _Echo().parse(vr, scope=SCOPE)


@pytest.mark.asyncio
@pytest.mark.parametrize("other_scope", [InboundScope(1, 11), InboundScope(2, 10)], ids=["channel", "app"])
async def test_parse_rejects_other_scope(other_scope: InboundScope) -> None:
    """AC-1: a request verified for scope A cannot be parsed as scope B."""
    vr = await _verified(scope=SCOPE)
    with pytest.raises(TypeError, match="different scope"):
        _Echo().parse(vr, scope=other_scope)


def test_runtime_protocol() -> None:
    assert isinstance(_Echo(), InboundProvider)


def test_overriding_final_methods_rejected() -> None:
    with pytest.raises(TypeError):
        class _Bad(_Echo):
            async def verify(self, raw: RawInboundRequest, settings: object, scope: object) -> VerifiedRequest:  # type: ignore[override]
                raise AssertionError

    with pytest.raises(TypeError):
        class _Bad2(_Echo):
            def parse(self, verified: VerifiedRequest, *, scope: InboundScope) -> InboundMessage:  # type: ignore[override]
                raise AssertionError

    for name in ("restore_reply_reference", "send_reply", "send_typing"):
        with pytest.raises(TypeError):
            type("_Bad3", (_Echo,), {name: lambda self, *a, **k: None})


@pytest.mark.asyncio
async def test_repr_hides_secrets() -> None:
    raw = _raw(secret="ok")
    headers = {"x-test-secret": "ok", "authorization": "Bearer tok123"}
    p = _Echo()
    vr = await p.verify(RawInboundRequest("POST", "/x", headers, {"k": "qv"}, b"body-secret"), _settings(), SCOPE)
    message = p.parse(vr, scope=SCOPE)
    example = p.example_channel()
    objects = (raw, vr, vr.request, message, message.reply_ref, example, _settings(secret="pw-123456"))
    for obj in objects:
        text = repr(obj)
        for leaked in ("tok123", "body-secret", "qv", SECRET, "u1", "Visible Name", "tenant-1", "settings-secret",
                       "pw-123456"):
            assert leaked not in text, (type(obj).__name__, leaked)


def test_mixin_override_rejected() -> None:
    class _Mixin:
        async def verify(self, raw: RawInboundRequest) -> VerifiedRequest:
            raise AssertionError

    with pytest.raises(TypeError):
        type("_M", (_Mixin, _Echo), {})


def test_reassignment_rejected() -> None:
    with pytest.raises(AttributeError):
        _Echo.verify = lambda self, raw: None  # type: ignore[method-assign,assignment]
    with pytest.raises(AttributeError):
        _Echo().parse = lambda v, scope: None  # type: ignore[method-assign,assignment]
    for name in ("restore_reply_reference", "send_reply", "send_typing"):
        with pytest.raises(AttributeError):
            setattr(_Echo, name, lambda self: None)
        with pytest.raises(AttributeError):
            setattr(_Echo(), name, lambda: None)


def test_async_authenticate_rejected() -> None:
    with pytest.raises(TypeError):
        class _Async(_Echo):
            async def _authenticate(  # type: ignore[override]
                self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
            ) -> Mapping[str, JsonValue]:
                return {"a": 1}


@pytest.mark.parametrize("hook", ["_prepare_authentication", "_send_reply", "_send_typing", "test_connection"])
def test_sync_async_hooks_rejected(hook: str) -> None:
    with pytest.raises(TypeError, match=hook):
        type("_Sync", (_Echo,), {hook: lambda self, *args: None})


def _provider_returning(value: object, exc: Exception | None = None, *, prepare_exc: Exception | None = None) -> BaseInboundProvider:
    class _P(_Echo):
        async def _prepare_authentication(self, raw: RawInboundRequest, settings: InboundSettingsBase) -> object | None:
            if prepare_exc is not None:
                raise prepare_exc
            return "material"

        def _authenticate(
            self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
        ) -> Mapping[str, JsonValue]:
            assert material == "material"
            if exc is not None:
                raise exc
            return value  # type: ignore[return-value]

    return _P()


@pytest.mark.asyncio
async def test_verify_fails_closed() -> None:
    with pytest.raises(PermissionError) as info:
        await _provider_returning({}, ValueError("leaky detail")).verify(_raw(), _settings(), SCOPE)
    assert "leaky" not in str(info.value)
    assert isinstance(info.value, InboundAuthError) and info.value.code is InboundErrorCode.AUTH_REJECTED
    for bad in ({}, ["x"], None):
        with pytest.raises(InboundAuthError) as bad_info:
            await _provider_returning(bad).verify(_raw(), _settings(), SCOPE)
        assert bad_info.value.code is InboundErrorCode.AUTH_REJECTED


@pytest.mark.asyncio
async def test_prepare_failure_fails_closed_without_chaining() -> None:
    provider = _provider_returning({"a": 1}, prepare_exc=RuntimeError("keys at https://leak.example/secret"))
    with pytest.raises(InboundAuthError) as info:
        await provider.verify(_raw(), _settings(), SCOPE)
    assert info.value.code is InboundErrorCode.AUTH_REJECTED
    assert info.value.__cause__ is None and info.value.__context__ is None
    assert "leak" not in str(info.value)


@pytest.mark.asyncio
async def test_auth_error_keeps_code_and_hides_original() -> None:
    original = InboundAuthError(InboundErrorCode.TOKEN_EXPIRED)
    original.__cause__ = ValueError("original detail")
    with pytest.raises(InboundAuthError) as info:
        await _provider_returning({}, original).verify(_raw(), _settings(), SCOPE)
    assert info.value.code is InboundErrorCode.TOKEN_EXPIRED
    assert str(info.value) == "inbound authentication failed"
    assert info.value is not original
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_auth_error_default_code_and_fixed_message() -> None:
    error = InboundAuthError()
    assert error.code is InboundErrorCode.AUTH_REJECTED
    assert str(error) == "inbound authentication failed"


@pytest.mark.asyncio
async def test_raw_request_snapshot_and_lowercase_headers() -> None:
    headers = {"X-Test-Secret": "ok"}
    query = {"a": "1"}
    vr = await _Echo().verify(RawInboundRequest("POST", "/x", headers, query, b""), _settings(), SCOPE)
    headers["X-Test-Secret"] = "changed"
    query["a"] = "2"
    assert vr.request.headers["x-test-secret"] == "ok"
    assert vr.request.query["a"] == "1"


@pytest.mark.asyncio
async def test_verify_stamps_descriptor_key() -> None:
    assert (await _verified(_Other())).provider_key == "other"


def test_incomplete_subclass_cannot_instantiate() -> None:
    class _NoParse(BaseInboundProvider):
        descriptor = _Echo.descriptor

        def _authenticate(
            self, raw: RawInboundRequest, settings: InboundSettingsBase, material: object | None,
        ) -> Mapping[str, JsonValue]:
            return {"a": 1}

    with pytest.raises(TypeError):
        _NoParse()  # type: ignore[abstract]


def test_dataclasses_immutable() -> None:
    with pytest.raises(AttributeError):
        _raw().method = "GET"  # type: ignore[misc]
    msg = InboundMessage("echo", InboundEventKind.MESSAGE, None, None, None, None, False, None, None, None, None, 0)
    with pytest.raises(AttributeError):
        msg.text = "x"  # type: ignore[misc]
    assert msg.reply_ref is None


@pytest.mark.asyncio
async def test_deepcopy_container_rejected() -> None:
    with pytest.raises(TypeError):
        copy.deepcopy([await _verified()])


def test_raw_request_rejects_headers_differing_only_in_case():
    with pytest.raises(ValueError, match="duplicate inbound header"):
        RawInboundRequest(method="POST", path="/", headers={"X-Sig": "good", "x-sig": "evil"}, query={}, body=b"")


# ---- scope ----------------------------------------------------------------------------------------
@pytest.mark.parametrize(("app_id", "channel_id"), [(0, 1), (1, 0), (-1, 1), (1, -5), (True, 1), (1, True), (1.0, 1)])
def test_scope_rejects_non_positive_and_bool_ids(app_id: object, channel_id: object) -> None:
    with pytest.raises(ValueError):
        InboundScope(app_id, channel_id)  # type: ignore[arg-type]


# ---- reply references -----------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("other_scope", [InboundScope(1, 11), InboundScope(2, 10)], ids=["channel", "app"])
async def test_reply_reference_of_other_scope_is_rejected_without_http(other_scope: InboundScope) -> None:
    """AC-1: a reference of scope A cannot be used to reply or type under scope B (and nothing is sent)."""
    provider = _Echo()
    ref = await _reference(provider)
    with pytest.raises(TypeError):
        await provider.send_reply(_settings(), other_scope, ref, "hi")
    with pytest.raises(TypeError):
        await provider.send_typing(_settings(), other_scope, ref)
    assert provider.sent == []


@pytest.mark.asyncio
async def test_reply_reference_of_other_provider_or_foreign_settings_rejected() -> None:
    provider = _Echo()
    ref = await _reference(_Other())
    with pytest.raises(TypeError):
        await provider.send_reply(_settings(), SCOPE, ref, "hi")
    with pytest.raises(TypeError):
        await provider.send_reply(_settings("other"), SCOPE, await _reference(provider), "hi")
    with pytest.raises(TypeError):
        await provider.send_reply(_settings(), SCOPE, {"conversation": "c"}, "hi")  # type: ignore[arg-type]
    assert provider.sent == []


@pytest.mark.asyncio
async def test_restore_reply_reference_validates_data() -> None:
    provider = _Echo()
    ref = provider.restore_reply_reference(SCOPE, {"conversation": "c"})
    assert (ref.provider_key, ref.scope, ref.to_storage()) == ("echo", SCOPE, {"conversation": "c"})
    assert (await provider.send_reply(_settings(), SCOPE, ref, "hi")).status is ReplyStatus.ACCEPTED
    assert provider.sent == [("c", "hi")]
    with pytest.raises(ValueError):
        provider.restore_reply_reference(SCOPE, {"other": "x"})
    with pytest.raises(TypeError):
        provider.restore_reply_reference((1, 10), {"conversation": "c"})  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "x" * (MAX_REPLY + 1)], ids=["empty", "too_long"])
async def test_send_reply_rejects_empty_or_too_long_text_without_calling_provider(text: str) -> None:
    provider = _Echo()
    result = await provider.send_reply(_settings(), SCOPE, await _reference(provider), text)
    assert result == ReplyResult(ReplyStatus.FAILED, InboundErrorCode.REPLY_TOO_LONG)
    assert provider.sent == []
    ok = await provider.send_reply(_settings(), SCOPE, await _reference(provider), "x" * MAX_REPLY)
    assert ok.status is ReplyStatus.ACCEPTED


@pytest.mark.asyncio
async def test_send_reply_provider_exception_is_unknown_and_logs_only_the_class() -> None:
    class _Boom(_Echo):
        async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
            raise RuntimeError("secret-text-in-error")

    provider = _Boom()
    records: list[logging.LogRecord] = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append  # type: ignore[method-assign]
    inbound_logger = logging.getLogger(inbound_module.__name__)  # the project logger does not propagate to root
    inbound_logger.addHandler(handler)
    try:
        result = await provider.send_reply(_settings(), SCOPE, await _reference(provider), "private answer")
    finally:
        inbound_logger.removeHandler(handler)
    assert result == ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.INTERNAL_ERROR)
    rendered = "\n".join(logging.Formatter().format(r) for r in records)
    assert "RuntimeError" in rendered
    for leaked in ("secret-text-in-error", "private answer"):
        assert leaked not in rendered


@pytest.mark.asyncio
async def test_default_send_typing_is_unsupported_without_network() -> None:
    provider = _Echo()
    result = await provider.send_typing(_settings(), SCOPE, await _reference(provider))
    assert result == ReplyResult(ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED)


# ---- settings -------------------------------------------------------------------------------------
def test_fingerprint_changes_with_the_secret_and_is_stable() -> None:
    assert _settings(secret="one-secret").fingerprint() == _settings(secret="one-secret").fingerprint()
    assert _settings(secret="one-secret").fingerprint() != _settings(secret="two-secret").fingerprint()
    assert _settings("echo").fingerprint() != _settings("other").fingerprint()
    assert "one-secret" not in _settings(secret="one-secret").fingerprint()


def test_raw_request_snapshots_a_mutable_body_and_rejects_bad_types() -> None:
    buffer = bytearray(b"signed")
    raw = RawInboundRequest("POST", "/x", {}, {}, buffer)
    buffer[:] = b"forged"
    assert raw.body == b"signed" and isinstance(raw.body, bytes)
    with pytest.raises(TypeError):
        RawInboundRequest("POST", "/x", {}, {}, "text")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RawInboundRequest("POST", "/x", {"h": 1}, {}, b"")  # type: ignore[dict-item]
    with pytest.raises(TypeError):
        RawInboundRequest("POST", "/x", {}, {1: "v"}, b"")  # type: ignore[dict-item]


# ---- fail-closed edge cases -----------------------------------------------------------------------
class _ExplodingMapping(Mapping[str, JsonValue]):
    def __getitem__(self, key: str) -> JsonValue:
        raise RuntimeError("boom")

    def __iter__(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom")

    def __len__(self) -> int:
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_verify_fails_closed_when_claims_object_misbehaves() -> None:
    with pytest.raises(InboundAuthError) as info:
        await _provider_returning(_ExplodingMapping()).verify(_raw(), _settings(), SCOPE)
    assert info.value.code is InboundErrorCode.AUTH_REJECTED
    assert info.value.__cause__ is None and info.value.__context__ is None


@pytest.mark.asyncio
async def test_cancellation_propagates_from_prepare_authentication() -> None:
    provider = _provider_returning({"a": 1}, prepare_exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await provider.verify(_raw(), _settings(), SCOPE)


@pytest.mark.parametrize("code", ["TOKEN_EXPIRED", None, 7])
def test_auth_error_coerces_non_enum_codes(code: object) -> None:
    assert InboundAuthError(code).code is InboundErrorCode.AUTH_REJECTED  # type: ignore[arg-type]


class _EqualsEverything:
    app_id, channel_id = 1, 10

    def __eq__(self, other: object) -> bool:
        return True

    def __ne__(self, other: object) -> bool:
        return False

    __hash__ = None  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_duck_typed_scope_is_rejected_everywhere() -> None:
    provider = _Echo()
    vr = await _verified(provider)
    ref = await _reference(provider)
    forged = _EqualsEverything()
    with pytest.raises(TypeError):
        provider.parse(vr, scope=forged)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await provider.send_reply(_settings(), forged, ref, "hi")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await provider.send_typing(_settings(), forged, ref)  # type: ignore[arg-type]
    assert provider.sent == []


@pytest.mark.asyncio
async def test_parse_requires_a_parsed_inbound_and_propagates_invalid_reply_data() -> None:
    class _BadParse(_Echo):
        def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
            return {"text": "x"}  # type: ignore[return-value]

    class _BadReplyData(_Echo):
        def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
            return dataclasses.replace(super()._parse_verified(verified), reply_data={"unexpected": "x"})

    with pytest.raises(TypeError):
        _BadParse().parse(await _verified(_BadParse()), scope=SCOPE)
    with pytest.raises(ValueError):
        _BadReplyData().parse(await _verified(_BadReplyData()), scope=SCOPE)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [KeyError("leaky-key"), TypeError("leaky-type"), RecursionError(), ValueError("leaky")])
async def test_parse_converts_provider_errors_to_fixed_value_error(error: Exception) -> None:
    """Malformed attacker payloads surface as one fixed ValueError: no echo, no cause, no raw class."""

    class _Raising(_Echo):
        def _parse_verified(self, verified: VerifiedRequest) -> ParsedInbound:
            raise error

    provider = _Raising()
    with pytest.raises(ValueError, match="^Malformed inbound payload$") as info:
        provider.parse(await _verified(provider), scope=SCOPE)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True
    assert "leaky" not in str(info.value)


@pytest.mark.asyncio
async def test_non_reply_result_from_provider_is_unknown() -> None:
    class _Wrong(_Echo):
        async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
            return "accepted"  # type: ignore[return-value]

    provider = _Wrong()
    result = await provider.send_reply(_settings(), SCOPE, await _reference(provider), "hi")
    assert result == ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.INTERNAL_ERROR)


@pytest.mark.asyncio
async def test_cancellation_propagates_from_send_reply() -> None:
    class _Cancelled(_Echo):
        async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
            raise asyncio.CancelledError

    provider = _Cancelled()
    with pytest.raises(asyncio.CancelledError):
        await provider.send_reply(_settings(), SCOPE, await _reference(provider), "hi")


# ---- typing indicator -----------------------------------------------------------------------------
class _Typing(_Echo):
    descriptor = ProviderDescriptor(
        key="echo", name="Echo", directions=frozenset({Direction.INBOUND}), outbound=None,
        inbound=InboundCapabilities(max_reply_chars=MAX_REPLY, typing_indicator=True, typing_refresh_seconds=5.0),
    )
    typed = 0

    async def _send_typing(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str]) -> ReplyResult:
        self.typed += 1
        return ReplyResult(ReplyStatus.ACCEPTED)


@pytest.mark.asyncio
async def test_send_typing_is_not_forwarded_when_the_capability_is_off() -> None:
    class _NoTyping(_Echo):
        called = False

        async def _send_typing(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str]) -> ReplyResult:
            self.called = True
            return ReplyResult(ReplyStatus.ACCEPTED)

    provider = _NoTyping()
    result = await provider.send_typing(_settings(), SCOPE, await _reference(provider))
    assert result == ReplyResult(ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED)
    assert provider.called is False


@pytest.mark.asyncio
async def test_send_typing_is_forwarded_when_enabled_and_provider_errors_are_unknown() -> None:
    provider = _Typing()
    assert (await provider.send_typing(_settings(), SCOPE, await _reference(provider))).status is ReplyStatus.ACCEPTED
    assert provider.typed == 1

    class _Boom(_Typing):
        async def _send_typing(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str]) -> ReplyResult:
            raise RuntimeError("secret")

    boom = _Boom()
    result = await boom.send_typing(_settings(), SCOPE, await _reference(boom))
    assert result == ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.INTERNAL_ERROR)


@pytest.mark.asyncio
async def test_default_send_typing_with_the_capability_on_is_unsupported() -> None:
    class _Default(_Typing):
        _send_typing = BaseInboundProvider._send_typing  # type: ignore[assignment]

    provider = _Default()
    result = await provider.send_typing(_settings(), SCOPE, await _reference(provider))
    assert result == ReplyResult(ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED)


# ---- ParsedInbound / InboundMessage ---------------------------------------------------------------
def _parsed(**changes: object) -> ParsedInbound:
    values: dict[str, object] = {
        "kind": InboundEventKind.MESSAGE, "ignore_reason": None, "event_id": "e", "external_conversation_id": "c",
        "conversation_kind": ConversationKind.PERSONAL, "addressed_to_bot": True, "sender_id": "u",
        "sender_display_name": None, "external_tenant_id": None, "text": "", "attachment_count": 0,
        "reply_data": {"conversation": "c"},
    }
    values.update(changes)
    return ParsedInbound(**values)  # type: ignore[arg-type]


def test_parsed_inbound_accepts_valid_events() -> None:
    assert _parsed().text == ""  # empty text is allowed
    ignorable = _parsed(
        kind=InboundEventKind.IGNORABLE, ignore_reason="non_message", event_id=None, external_conversation_id=None,
        conversation_kind=None, text=None, reply_data=None,
    )
    assert ignorable.ignore_reason == "non_message"


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": None}, {"event_id": ""}, {"external_conversation_id": None}, {"external_conversation_id": ""},
        {"conversation_kind": None}, {"reply_data": None}, {"text": None}, {"sender_id": None}, {"sender_id": ""},
        {"addressed_to_bot": 1}, {"addressed_to_bot": None}, {"reply_data": {"k": 1}}, {"reply_data": {1: "v"}},
        {"reply_data": ["k"]},
        {"kind": InboundEventKind.IGNORABLE, "ignore_reason": None},
        {"kind": InboundEventKind.IGNORABLE, "ignore_reason": ""},
        {"kind": "message"}, {"attachment_count": -1}, {"attachment_count": True}, {"attachment_count": 1.5},
    ],
    ids=lambda c: "-".join(f"{k}={v!r}" for k, v in c.items()),
)
def test_parsed_inbound_invariants(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError) as info:
        _parsed(**changes)
    assert "secret" not in str(info.value)


def test_parsed_inbound_error_messages_do_not_echo_values() -> None:
    with pytest.raises(ValueError) as info:
        _parsed(event_id="leaky-id", text=None)
    assert "leaky-id" not in str(info.value)


def test_inbound_message_annotations_resolve() -> None:
    hints = typing.get_type_hints(InboundMessage)
    assert hints["reply_ref"] == ReplyReference | None


def test_parsed_inbound_and_message_fields_stay_aligned() -> None:
    parsed = {f.name: f.repr for f in dataclasses.fields(ParsedInbound)}
    message = {f.name: f.repr for f in dataclasses.fields(InboundMessage)}
    parsed.pop("reply_data")
    assert message.pop("provider_key") is True
    assert message.pop("reply_ref") is False
    assert message == parsed


# ---- round 2 --------------------------------------------------------------------------------------
def test_scope_cannot_be_subclassed() -> None:
    with pytest.raises(TypeError):
        type("_S", (InboundScope,), {})


@pytest.mark.asyncio
async def test_scope_lookalike_with_lax_ne_is_rejected() -> None:
    class _Lax:
        app_id, channel_id = 1, 10

        def __ne__(self, other: object) -> bool:
            return False

        def __eq__(self, other: object) -> bool:
            return True

        __hash__ = None  # type: ignore[assignment]

    provider = _Echo()
    forged = _Lax()
    with pytest.raises(TypeError):
        await provider.verify(_raw(), _settings(), forged)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        provider.restore_reply_reference(forged, {"conversation": "c"})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        provider.parse(await _verified(provider), scope=forged)  # type: ignore[arg-type]


@pytest.mark.parametrize("data", [["conversation"], {"conversation": 1}, {1: "c"}, None])
def test_restore_reply_reference_requires_string_mapping(data: object) -> None:
    with pytest.raises(TypeError, match="strings"):
        _Echo().restore_reply_reference(SCOPE, data)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"status": "accepted"}, {"status": ReplyStatus.FAILED, "error_code": "AUTH_REJECTED"},
        {"status": ReplyStatus.RETRYABLE, "retry_after": -1}, {"status": ReplyStatus.RETRYABLE, "retry_after": True},
        {"status": ReplyStatus.RETRYABLE, "retry_after": "5"}, {"status": ReplyStatus.FAILED, "http_status": True},
        {"status": ReplyStatus.FAILED, "http_status": "500"},
    ],
    ids=lambda k: "-".join(f"{n}={v!r}" for n, v in k.items()),
)
def test_reply_result_validates_fields(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="invalid fields"):
        ReplyResult(**kwargs)  # type: ignore[arg-type]


def test_reply_result_accepts_valid_values() -> None:
    result = ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_THROTTLED, 2.5, 429)
    assert (result.retry_after, result.http_status) == (2.5, 429)
    assert ReplyResult(ReplyStatus.RETRYABLE, retry_after=0).retry_after == 0


@pytest.mark.asyncio
async def test_invalid_reply_results_from_provider_become_unknown() -> None:
    class _Subclassed(ReplyResult):
        pass

    class _Forged(_Echo):
        async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
            return ReplyResult(ReplyStatus.ACCEPTED, retry_after=-1)  # raises ValueError inside the provider

    class _Sub(_Echo):
        async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
            return _Subclassed(ReplyStatus.ACCEPTED)

    for provider in (_Forged(), _Sub()):
        result = await provider.send_reply(_settings(), SCOPE, await _reference(provider), "hi")
        assert result == ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.INTERNAL_ERROR)


@pytest.mark.asyncio
async def test_auth_error_subclass_with_raising_code_stays_fail_closed(caplog: pytest.LogCaptureFixture) -> None:
    class _Evil(InboundAuthError):
        def __init__(self) -> None:
            PermissionError.__init__(self, "evil-secret")

        @property
        def code(self) -> InboundErrorCode:  # type: ignore[override]
            raise RuntimeError("evil-secret")

    with pytest.raises(InboundAuthError) as info:
        await _provider_returning({}, _Evil()).verify(_raw(), _settings(), SCOPE)
    assert info.value.code is InboundErrorCode.AUTH_REJECTED
    assert info.value.__cause__ is None and info.value.__context__ is None
    assert "evil-secret" not in str(info.value)
    assert "evil-secret" not in caplog.text


@pytest.mark.asyncio
async def test_verify_warning_for_unexpected_errors_never_contains_their_text(caplog: pytest.LogCaptureFixture) -> None:
    inbound_logger = logging.getLogger(inbound_module.__name__)
    records: list[logging.LogRecord] = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append  # type: ignore[method-assign]
    inbound_logger.addHandler(handler)
    try:
        with pytest.raises(InboundAuthError):
            await _provider_returning({}, RuntimeError("token-abc-123")).verify(_raw(), _settings(), SCOPE)
    finally:
        inbound_logger.removeHandler(handler)
    rendered = "\n".join(logging.Formatter().format(r) for r in records)
    assert "RuntimeError" in rendered and "token-abc-123" not in rendered
    assert all(r.levelno == logging.WARNING for r in records)


def test_raw_request_snapshots_before_validating_and_checks_method() -> None:
    class _Shifty(dict):  # type: ignore[type-arg]
        calls = 0

        def items(self):  # type: ignore[no-untyped-def]
            _Shifty.calls += 1
            return super().items() if _Shifty.calls == 1 else {"x": 1}.items()

    raw = RawInboundRequest("POST", "/x", _Shifty({"A": "1"}), {}, b"")
    assert dict(raw.headers) == {"a": "1"}
    with pytest.raises(TypeError):
        RawInboundRequest(b"POST", "/x", {}, {}, b"")  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, b"bytes", 5])
async def test_send_reply_rejects_non_string_text(text: object) -> None:
    provider = _Echo()
    with pytest.raises(TypeError, match="string"):
        await provider.send_reply(_settings(), SCOPE, await _reference(provider), text)  # type: ignore[arg-type]
    assert provider.sent == []


def test_fingerprint_is_keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import json

    from connectors.core import settings as settings_module

    settings = _settings(secret="one-secret")
    canonical = json.dumps(
        {"p": "echo", "c": settings.public_config_json(), "s": settings.credentials_json()},
        sort_keys=True, separators=(",", ":"),
    )
    before = settings.fingerprint()
    assert before == settings.fingerprint()
    assert before != hashlib.sha256(canonical.encode()).hexdigest()
    monkeypatch.setattr(settings_module, "_FINGERPRINT_KEY", b"another-key-of-32-bytes-long-0000")
    assert settings.fingerprint() != before


@pytest.mark.asyncio
async def test_send_hooks_receive_the_checked_scope() -> None:
    seen: list[InboundScope] = []

    class _Scoped(_Typing):
        async def _send_reply(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str], text: str) -> ReplyResult:
            seen.append(scope)
            return ReplyResult(ReplyStatus.ACCEPTED)

        async def _send_typing(self, settings: InboundSettingsBase, scope: InboundScope, data: Mapping[str, str]) -> ReplyResult:
            seen.append(scope)
            return ReplyResult(ReplyStatus.ACCEPTED)

    provider = _Scoped()
    ref = await _reference(provider)
    await provider.send_reply(_settings(), SCOPE, ref, "hi")
    await provider.send_typing(_settings(), SCOPE, ref)
    assert seen == [SCOPE, SCOPE]
