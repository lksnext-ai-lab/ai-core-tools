"""Inbound conformance checks (contract v2): kits, scope binding, settings, replies, capabilities.

Every check is ``check_*(provider, env)`` and raises ``AssertionError`` on violation. ``INBOUND_CHECKS`` lists the
ones every provider declaring ``Direction.INBOUND`` must pass; each has negative controls in
``test_negative_controls.py``.
"""

import inspect
import json
import math
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from connectors.core.contracts import Direction, InboundProvider
from connectors.core.http import MAX_RETRY_AFTER_S
from connectors.core.inbound import (
    BaseInboundProvider,
    InboundMessage,
    RawInboundRequest,
    ReplyReference,
    VerifiedRequest,
)
from connectors.core.inbound_types import (
    ConnectionTestResult,
    ConnectionTestStatus,
    InboundAuthError,
    InboundErrorCode,
    InboundEventKind,
    InboundScope,
    InboundUnavailableError,
    ReplyFormat,
    ReplyResult,
    ReplyStatus,
)
from connectors.core.settings import InboundSettingsBase

from ._support import EVIL_URL, expect_raises
from .env import ConformanceEnv
from .inbound_fixtures import (
    SCOPE,
    SCOPE_OTHER_APP,
    SCOPE_OTHER_CHANNEL,
    ForeignProvider,
    ForeignSettings,
    anonymous_request,
    example_settings,
)
from .inbound_kits import (
    BODY_MARKER,
    ERROR_MARKER,
    KITS,
    InboundKit,
    ReplyOutcome,
)

FIXED_AUTH_MESSAGE = "inbound authentication failed"
REPLY_TEXT = "conformance-reply-text-7f3a91"  # must never reach a log line or a repr
_KIT_METHODS = (
    "install", "valid_request", "marker_body", "aux_handler", "reply_response", "is_reply_request", "other_channel",
    "allowed_reply_hosts", "extra_secrets",
)
_ASYNC_HOOKS = ("_prepare_authentication", "_send_reply", "_send_typing", "test_connection")
_TAMPERED_TARGETS = (
    "https://evil.example.net/x", "http://169.254.169.254/latest", "//evil.example.net/x", "evil.example.net",
)
_RETRY_AFTER_EDGES = ("inf", "nan", "-5", "999999999", "Wed, 21 Oct 2099 07:28:00 GMT")


class _Rig:
    """One provider wired to its kit, example settings and a scope: what the inbound checks share."""

    def __init__(self, provider: Any, env: ConformanceEnv, scope: InboundScope = SCOPE) -> None:
        key = provider.descriptor.key
        assert key in KITS, f"no InboundKit registered for provider '{key}'"
        self.provider, self.env, self.scope = provider, env, scope
        self.kit: InboundKit = KITS[key]()
        self.kit.install(env)
        self.settings = example_settings(provider)
        self.secrets = [
            *(v for v in provider.example_channel().credentials.values() if len(v) >= 4), *self.kit.extra_secrets(),
        ]
        self.all_requests: list[httpx.Request] = []  # everything the latest ``http`` call saw, auxiliary traffic included

    def request(self, scope: InboundScope | None = None, **overrides: Any) -> RawInboundRequest:
        return self.kit.valid_request(self.provider, self.settings, scope_hint=scope or self.scope, **overrides)

    async def verified(self, scope: InboundScope | None = None, **overrides: Any) -> VerifiedRequest:
        try:
            return await self.provider.verify(self.request(scope, **overrides), self.settings, scope or self.scope)
        except Exception as exc:
            raise AssertionError(f"verify rejected the kit's valid request ({type(exc).__name__})") from exc

    async def message(self) -> InboundMessage:
        message = self.provider.parse(await self.verified(), scope=self.scope)
        assert message.kind is InboundEventKind.MESSAGE and message.reply_ref is not None, (
            "the kit's valid request must parse to a MESSAGE with a reply reference"
        )
        return message

    def http(self, respond: Callable[[httpx.Request], httpx.Response] | None = None, *, aux: bool = True) -> list[httpx.Request]:
        """Mock all HTTP. The kit answers auxiliary traffic (unless ``aux`` is False) and ``respond`` the rest
        (default: an accepted reply). Returns the non-auxiliary requests; ``all_requests`` holds every one."""
        main: list[httpx.Request] = []
        everything: list[httpx.Request] = []
        self.all_requests = everything

        def handler(request: httpx.Request) -> httpx.Response:
            everything.append(request)
            if aux:
                auxiliary = self.kit.aux_handler(request)
                if auxiliary is not None:
                    return auxiliary
            main.append(request)
            return respond(request) if respond else self.kit.reply_response(request, ReplyOutcome.ACCEPTED)

        self.env.mock_http(handler)
        return main

    def outcome(self, outcome: ReplyOutcome, **options: Any) -> Callable[[httpx.Request], httpx.Response]:
        return lambda request: self.kit.reply_response(request, outcome, **options)


def _error_texts(exc: BaseException) -> list[str]:
    """str/repr of an exception and everything chained to it (validation errors hide inputs in their cause)."""
    texts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        texts += [str(current), repr(current)]
        current = current.__cause__ or current.__context__
    return texts


async def _expect_async_raises(exc_type: type[BaseException], call: Callable[[], Awaitable[Any]], what: str) -> BaseException:
    try:
        await call()
    except exc_type as exc:
        return exc
    except Exception as exc:
        raise AssertionError(f"{what}: expected {exc_type.__name__}, got {type(exc).__name__}") from exc
    raise AssertionError(f"{what}: expected {exc_type.__name__}, nothing was raised")


async def _auth_failure(call: Callable[[], Awaitable[Any]], what: str) -> None:
    try:
        await call()
    except PermissionError as exc:
        assert isinstance(exc, InboundAuthError), f"{what}: must raise InboundAuthError, got {type(exc).__name__}"
        assert str(exc) == FIXED_AUTH_MESSAGE, f"{what}: error message is not the fixed one"
        assert exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__), (
            f"{what}: error must not chain the original error"
        )
        assert isinstance(exc.code, InboundErrorCode), f"{what}: error has no InboundErrorCode"
        return
    except InboundUnavailableError as exc:
        # Reserved for "keys/metadata cannot be fetched": anonymous, garbage or wrongly signed requests are rejected
        # by the cheap checks first, before any key is needed (otherwise anyone could trigger 503s and downloads).
        raise AssertionError(f"{what}: must raise InboundAuthError, not InboundUnavailableError") from exc
    except Exception as exc:
        raise AssertionError(f"{what}: expected PermissionError, got {type(exc).__name__}") from exc
    raise AssertionError(f"{what}: expected PermissionError, nothing was raised")


# ---------------------------------------------------------------------------------------------------
# protocol, descriptor, kit
# ---------------------------------------------------------------------------------------------------
def check_inbound_protocol(provider: InboundProvider, env: ConformanceEnv) -> None:
    assert isinstance(provider, InboundProvider), "provider does not satisfy InboundProvider"
    assert isinstance(provider, BaseInboundProvider), "inbound provider must derive from BaseInboundProvider"
    assert Direction.INBOUND in provider.descriptor.directions, "INBOUND missing from directions"
    assert provider.descriptor.key in env.registered_keys, "descriptor.key is not a registered key"


def check_parse_rejects_unverified(provider: InboundProvider, env: ConformanceEnv) -> None:
    for forged in (anonymous_request(), {"provider_key": provider.descriptor.key}, None):
        expect_raises(
            TypeError, lambda forged=forged: provider.parse(forged, scope=SCOPE),  # type: ignore[arg-type,misc]
            f"parse({type(forged).__name__})",
        )


async def check_parse_rejects_foreign_verified(provider: InboundProvider, env: ConformanceEnv) -> None:
    foreign = await ForeignProvider().verify(anonymous_request(), ForeignSettings(), SCOPE)
    assert isinstance(foreign, VerifiedRequest)
    expect_raises(TypeError, lambda: provider.parse(foreign, scope=SCOPE), "parse(VerifiedRequest of another provider)")


def check_inbound_descriptor(provider: InboundProvider, env: ConformanceEnv) -> None:
    descriptor = provider.descriptor
    assert descriptor.key and descriptor.name, "descriptor key/name missing"
    assert Direction.INBOUND in descriptor.directions, "INBOUND missing from directions"
    caps = descriptor.inbound
    assert caps is not None, "inbound capabilities missing"
    assert isinstance(caps.max_reply_chars, int) and caps.max_reply_chars > 0, "max_reply_chars must be > 0"
    assert isinstance(caps.max_body_bytes, int) and caps.max_body_bytes > 0, "max_body_bytes must be > 0"
    assert isinstance(caps.reply_format, ReplyFormat), "reply_format is not a ReplyFormat"
    assert isinstance(caps.typing_indicator, bool), "typing_indicator must be a bool"
    assert caps.typing_refresh_seconds is None or (caps.typing_indicator and caps.typing_refresh_seconds > 0), (
        "typing_refresh_seconds requires typing_indicator and a positive value"
    )
    assert isinstance(caps.mention_required_in_shared, bool), "mention_required_in_shared must be a bool"
    bound = caps.credential_bound_fields
    assert isinstance(bound, tuple) and all(isinstance(f, str) and f for f in bound), (
        "credential_bound_fields must be a tuple of field names"
    )
    tested = caps.connection_test_fields
    assert isinstance(tested, tuple) and all(isinstance(f, str) and f for f in tested), (
        "connection_test_fields must be a tuple of field names"
    )
    assert not inspect.iscoroutinefunction(provider._authenticate), "_authenticate must be synchronous"  # type: ignore[attr-defined]
    for name in _ASYNC_HOOKS:
        assert inspect.iscoroutinefunction(getattr(provider, name)), f"{name} must be async"
    description, example = provider.describe_config(), provider.example_channel()
    declared = {f.name for f in description.credential_fields}
    required = {f.name for f in description.credential_fields if f.required}
    assert set(example.credentials) <= declared, "describe_config: credential_fields do not cover the example credentials"
    assert required <= set(example.credentials), "describe_config: a required credential is missing from the example"
    json.dumps(description.public_config_schema)
    properties = description.public_config_schema.get("properties")
    if isinstance(properties, dict):
        assert set(bound) <= set(properties), "credential_bound_fields names a field the public config does not have"
        assert set(tested) <= set(properties), "connection_test_fields names a field the public config does not have"


def check_kit_available(provider: InboundProvider, env: ConformanceEnv) -> None:
    key = provider.descriptor.key
    assert key in KITS, f"no InboundKit registered for provider '{key}'"
    kit = KITS[key]()
    for name in _KIT_METHODS:
        assert callable(getattr(kit, name, None)), f"InboundKit of '{key}' lacks {name}"
    for name in ("aux_rejectable", "aux_reject_credentials", "honours_retry_after"):
        assert isinstance(getattr(kit, name, None), bool), f"InboundKit of '{key}' lacks the {name} flag"


# ---------------------------------------------------------------------------------------------------
# verify / parse
# ---------------------------------------------------------------------------------------------------
async def check_verify_fails_closed(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    settings = rig.settings
    anonymous = anonymous_request()
    garbage = RawInboundRequest(
        method="POST", path="/x", headers={"authorization": "Bearer wrong", "x-signature": "bad"}, query={"token": "bad"},
        body=b"\xff\xfe",
    )
    wrong, blank, valid = rig.request(wrong_credentials=True), rig.request(blank_credentials=True), rig.request()
    other = rig.kit.other_channel(provider)
    settings_b = provider.parse_channel_settings(other.public_config, other.credentials)
    request_b = rig.kit.valid_request(provider, settings_b, scope_hint=rig.scope)
    header_values = [v for raw in (anonymous, garbage, wrong, blank, valid, request_b) for v in raw.headers.values() if len(v) >= 8]
    with env.capture_logs() as logs:
        env.resolutions.clear()
        rig.http(lambda r: httpx.Response(599), aux=False)
        await _auth_failure(lambda: provider.verify(anonymous, settings, rig.scope), "verify(anonymous request)")
        await _auth_failure(lambda: provider.verify(garbage, settings, rig.scope), "verify(request with wrong credentials)")
        assert not rig.all_requests, "verify made network requests before authenticating"
        rig.http()
        await _auth_failure(lambda: provider.verify(wrong, settings, rig.scope), "verify(kit request with wrong credentials)")
        assert not env.resolutions, "verify resolved a host before authenticating"
        await _auth_failure(lambda: provider.verify(blank, settings, rig.scope), "verify(kit request with blank credentials)")
        await _auth_failure(
            lambda: provider.verify(valid, settings_b, rig.scope), "verify(request of channel A under the settings of channel B)",
        )
        await _auth_failure(
            lambda: provider.verify(request_b, settings, rig.scope), "verify(request of channel B under the settings of channel A)",
        )
    for line in logs:
        for value in [*header_values, *rig.secrets]:
            assert value not in line, "log output during verify leaks request or credential data"


async def check_verify_accepts_kit_request(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    with env.capture_logs() as logs:
        verified = await rig.verified()
        assert isinstance(verified, VerifiedRequest), "verify did not return a VerifiedRequest"
        assert verified.provider_key == provider.descriptor.key, "VerifiedRequest carries another provider key"
        assert verified.scope == rig.scope, "VerifiedRequest carries a different scope than requested"
        message = provider.parse(verified, scope=rig.scope)
    assert isinstance(message, InboundMessage), "parse did not return an InboundMessage"
    assert message.provider_key == provider.descriptor.key, "InboundMessage carries another provider key"
    assert message.kind is InboundEventKind.MESSAGE, "the kit's request must parse to a MESSAGE"
    ref = message.reply_ref
    assert ref is not None, "a MESSAGE must carry a reply reference"
    assert ref.provider_key == provider.descriptor.key and ref.scope == rig.scope, "reply reference is bound elsewhere"
    private = [
        *(v for v in rig.request().headers.values() if len(v) >= 8), *rig.secrets,
        *(v for v in (message.text, message.sender_id, message.external_conversation_id, message.event_id) if v and len(v) >= 4),
    ]
    for line in logs:
        for value in private:
            assert value not in line, "log output during verify and parse leaks request or message data"


async def _verify_and_parse(rig: _Rig, what: str, body: bytes) -> InboundMessage | None:
    """Outcome (a) verify refuses -> None; (b) parse raises a clean ValueError -> None; (c) the parsed message."""
    try:
        verified = await rig.provider.verify(rig.request(body=body), rig.settings, rig.scope)
    except InboundAuthError as exc:
        assert str(exc) == FIXED_AUTH_MESSAGE, f"{what}: verify error message is not the fixed one"
        return None
    except Exception as exc:
        raise AssertionError(f"{what}: verify raised {type(exc).__name__}") from exc
    try:
        return rig.provider.parse(verified, scope=rig.scope)
    except ValueError as exc:
        for text in _error_texts(exc):
            assert BODY_MARKER not in text, f"{what}: parse error echoes the request body"
        return None
    except Exception as exc:
        raise AssertionError(f"{what}: parse raised {type(exc).__name__}, not ValueError") from exc


async def check_malformed_body_handling(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    bodies = {
        "invalid UTF-8": b"\xff\xfe", "empty": b"", "null": b"null", "array": b"[]", "empty object": b"{}",
        "deeply nested": b"[" * 10_000 + b"]" * 10_000,
    }
    with env.capture_logs() as logs:
        rig.http()
        for name, body in bodies.items():
            message = await _verify_and_parse(rig, name, body)
            assert message is None or message.kind is InboundEventKind.IGNORABLE, f"{name} body was accepted as a MESSAGE"
        message = await _verify_and_parse(rig, "marker body", rig.kit.marker_body(BODY_MARKER))
    if message is not None:
        assert BODY_MARKER not in repr(message), "repr(InboundMessage) leaks the request body"
    for line in logs:
        assert BODY_MARKER not in line, "log output leaks the request body"


async def check_scope_binding(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    settings, scope_a = rig.settings, rig.scope
    verified_a = await rig.verified()
    ref_a = (await rig.message()).reply_ref
    assert ref_a is not None
    for other in (SCOPE_OTHER_CHANNEL, SCOPE_OTHER_APP):
        expect_raises(TypeError, lambda other=other: provider.parse(verified_a, scope=other), "parse(VerifiedRequest of another scope)")
        verified_other = await rig.verified(scope=other)
        assert verified_other.scope == other, "verify did not bind the scope it was given"
        restored = provider.restore_reply_reference(other, ref_a.to_storage())
        assert restored.scope == other, "restore_reply_reference ignored the scope"
        rig.http()
        await _expect_async_raises(
            TypeError, lambda other=other: provider.send_reply(settings, other, ref_a, REPLY_TEXT), "send_reply(ReplyReference of another scope)",
        )
        await _expect_async_raises(
            TypeError, lambda other=other: provider.send_typing(settings, other, ref_a), "send_typing(ReplyReference of another scope)",
        )
        assert not rig.all_requests, "a request was made before the scope mismatch was rejected"
    foreign = ForeignSettings()
    rig.http()
    await _expect_async_raises(TypeError, lambda: provider.verify(rig.request(), foreign, scope_a), "verify(settings of another provider)")
    await _expect_async_raises(
        TypeError, lambda: provider.send_reply(foreign, scope_a, ref_a, REPLY_TEXT), "send_reply(settings of another provider)",
    )
    await _expect_async_raises(
        TypeError, lambda: provider.send_typing(foreign, scope_a, ref_a), "send_typing(settings of another provider)",
    )
    assert not rig.all_requests, "a request was made with settings of another provider"
    rig.http()
    try:
        result = await provider.send_reply(settings, scope_a, ref_a, REPLY_TEXT)
    except Exception as exc:
        raise AssertionError("send_reply with a matching scope must be accepted") from exc
    assert result.status is ReplyStatus.ACCEPTED, "send_reply with a matching scope must be accepted"


# ---------------------------------------------------------------------------------------------------
# channel settings
# ---------------------------------------------------------------------------------------------------
def check_channel_settings_roundtrip_and_strictness(provider: InboundProvider, env: ConformanceEnv) -> None:
    example = provider.example_channel()
    secrets = [v for v in example.credentials.values() if len(v) >= 4]
    marker = "unexpected-secret-marker"
    with env.capture_logs() as logs:
        settings = provider.parse_channel_settings(example.public_config, example.credentials)
        assert isinstance(settings, InboundSettingsBase), "parse_channel_settings must return InboundSettingsBase"
        assert settings.provider_key == provider.descriptor.key, "settings carry another provider key"
        assert settings.credentials_json() == example.credentials, "credentials_json does not round-trip the example credentials"
        for where, text in {
            "public_config_json": json.dumps(settings.public_config_json()),
            "describe_config schema": json.dumps(provider.describe_config().public_config_schema),
            "fingerprint": settings.fingerprint(),
        }.items():
            for secret in secrets:
                assert secret not in text, f"{where} leaks a credential value"
        again = provider.parse_channel_settings(settings.public_config_json(), settings.credentials_json())
        assert again.public_config_json() == settings.public_config_json(), "settings do not round-trip"
        cases: dict[str, tuple[Any, Any]] = {
            "public_config": ({**example.public_config, "unexpected_key": marker}, example.credentials),
            "credentials": (example.public_config, {**example.credentials, "unexpected_key": marker}),
        }
        if example.credentials:
            name = next(iter(example.credentials))
            cases["typed credentials"] = (example.public_config, {**example.credentials, name: {"unexpected_key": marker}})
        for what, (public, credentials) in cases.items():
            error = expect_raises(
                ValueError, lambda public=public, credentials=credentials: provider.parse_channel_settings(public, credentials),
                f"extra {what} key" if what != "typed credentials" else "wrongly typed credential",
            )
            for text in _error_texts(error):
                assert marker not in text and "unexpected_key" not in text, f"{what} error echoes the rejected input"
                for secret in secrets:
                    assert secret not in text, f"{what} validation error leaks a credential value"
        if example.credentials:
            blank = {n: "" for n in example.credentials}
            for what, creds in {"missing": None, "empty": {}, "blank": blank}.items():
                expect_raises(
                    ValueError, lambda creds=creds: provider.parse_channel_settings(example.public_config, creds),
                    f"parse_channel_settings accepted {what} credentials (an unconfigured secret)",
                )
        for where, text in {"repr(settings)": repr(settings), "str(settings)": str(settings), "repr(example)": repr(example)}.items():
            for secret in secrets:
                assert secret not in text, f"{where} leaks a credential value"
    for line in logs:
        for secret in secrets:
            assert secret not in line, "log output leaks a credential value"


async def check_unconfigured_secret_fails_closed(provider: InboundProvider, env: ConformanceEnv) -> None:
    """Kit-driven: a channel with an empty credential must be refused and an empty credential must not authenticate."""
    rig = _Rig(provider, env)
    example = provider.example_channel()
    if example.credentials:
        expect_raises(
            ValueError, lambda: provider.parse_channel_settings(example.public_config, {n: "" for n in example.credentials}),
            "parse_channel_settings accepted an unconfigured (empty) secret",
        )
    rig.http(aux=False)
    for raw in (anonymous_request(), rig.request(blank_credentials=True)):
        await _auth_failure(
            lambda raw=raw: provider.verify(raw, rig.settings, rig.scope), "verify with an unconfigured (empty) secret",
        )


# ---------------------------------------------------------------------------------------------------
# replies
# ---------------------------------------------------------------------------------------------------
async def check_reply_classification(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    ref = (await rig.message()).reply_ref
    assert ref is not None

    async def send(respond: Callable[[httpx.Request], httpx.Response]) -> tuple[ReplyResult, list[httpx.Request]]:
        main = rig.http(respond)
        return await provider.send_reply(rig.settings, rig.scope, ref, REPLY_TEXT), main

    def raising(exc_type: type[httpx.RequestError]) -> Callable[[httpx.Request], httpx.Response]:
        def handler(r: httpx.Request) -> httpx.Response:
            raise exc_type("simulated", request=r)

        return handler

    def expect(result: ReplyResult, what: str, wanted: ReplyStatus, code: InboundErrorCode | None = None) -> None:
        assert result.status is wanted, f"{what} must be {wanted.name}, got {result.status.name}"
        if code is not None:
            assert result.error_code is code, f"{what} must carry {code.name}"
        elif wanted is ReplyStatus.ACCEPTED:
            assert result.error_code is None, f"{what} must not carry an error code"
        else:
            assert result.error_code is not None, f"{what} must carry an error code"

    with env.capture_logs() as logs:
        results: list[ReplyResult] = []
        for variant in range(3):
            result, main = await send(rig.outcome(ReplyOutcome.ACCEPTED, variant=variant))
            expect(result, "an accepted reply", ReplyStatus.ACCEPTED)
            assert len(main) == 1, "send_reply must make exactly one request on success"
            assert rig.kit.is_reply_request(main[0]), "the request send_reply made is not the kit's reply request"
            results.append(result)
        table = (
            (ReplyOutcome.REJECTED, "a rejected reply", ReplyStatus.FAILED, None),
            (ReplyOutcome.AUTH_REJECTED, "a reply refused for credentials", ReplyStatus.FAILED, InboundErrorCode.CREDENTIALS_REJECTED),
            (ReplyOutcome.NOT_FOUND, "a reply to an unknown conversation", ReplyStatus.FAILED, None),
            (ReplyOutcome.UNAVAILABLE, "a reply while the provider is unavailable", ReplyStatus.RETRYABLE, None),
        )
        for outcome, what, wanted, code in table:
            for variant in range(3):
                result, _ = await send(rig.outcome(outcome, variant=variant))
                expect(result, what, wanted, code)
                results.append(result)
        result, _ = await send(rig.outcome(ReplyOutcome.RATE_LIMITED, retry_after="9"))
        expect(result, "a rate-limited reply", ReplyStatus.RETRYABLE)
        results.append(result)
        if rig.kit.honours_retry_after:
            assert result.retry_after == 9.0, "a rate-limited reply must carry Retry-After"
            for value in _RETRY_AFTER_EDGES:
                result, _ = await send(rig.outcome(ReplyOutcome.RATE_LIMITED, retry_after=value))
                expect(result, f"a rate-limited reply with Retry-After {value!r}", ReplyStatus.RETRYABLE)
                delay = result.retry_after
                assert delay is None or (math.isfinite(delay) and 0 <= delay <= MAX_RETRY_AFTER_S), (
                    f"Retry-After {value!r} produced an out-of-range retry_after"
                )
                results.append(result)
        else:
            delay = result.retry_after
            assert delay is None or (math.isfinite(delay) and 0 <= delay <= MAX_RETRY_AFTER_S), (
                "a rate-limited reply produced an out-of-range retry_after"
            )
        result, _ = await send(raising(httpx.ReadTimeout))
        expect(result, "read timeout", ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
        results.append(result)
        for exc_type in (httpx.ConnectError, httpx.ConnectTimeout):
            result, _ = await send(raising(exc_type))
            expect(result, f"{exc_type.__name__} (nothing was sent)", ReplyStatus.RETRYABLE)
            results.append(result)
        result, main = await send(
            lambda r: httpx.Response(302, headers={"Location": EVIL_URL}) if r.url.host != "evil.example.net"
            else httpx.Response(200),
        )
        assert not [r for r in main if r.url.host == "evil.example.net"], "send_reply followed a redirect"
        expect(result, "an HTTP 302 reply", ReplyStatus.FAILED)
        results.append(result)
        if rig.kit.aux_rejectable:
            rig.kit.aux_reject_credentials = True
            try:
                result, _ = await send(rig.outcome(ReplyOutcome.ACCEPTED))
            finally:
                rig.kit.aux_reject_credentials = False
            expect(result, "a reply whose auxiliary credentials are rejected", ReplyStatus.FAILED, InboundErrorCode.CREDENTIALS_REJECTED)
            results.append(result)
    for line in [*logs, *(repr(r) for r in results)]:
        assert REPLY_TEXT not in line, "log output leaks the reply text"
        assert ERROR_MARKER not in line, "log output leaks the provider error body"
        for secret in rig.secrets:
            assert secret not in line, "log output during send_reply leaks a credential value"


async def check_reply_reference_storage(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    message = await rig.message()
    ref = message.reply_ref
    assert ref is not None
    stored = ref.to_storage()
    assert stored and all(isinstance(k, str) and isinstance(v, str) for k, v in stored.items()), "to_storage is not str -> str"
    assert json.loads(json.dumps(stored)) == stored, "to_storage is not JSON-serializable"
    restored = provider.restore_reply_reference(rig.scope, stored)
    assert isinstance(restored, ReplyReference), "restore_reply_reference did not return a ReplyReference"
    assert restored.to_storage() == stored, "restored reference differs from the stored one"
    assert restored.provider_key == ref.provider_key and restored.scope == rig.scope, "restored reference is bound elsewhere"
    marker = "unexpected-reply-marker"
    some_key = next(iter(stored))
    malformed = {
        "empty data": {},
        "extra key": {**stored, "unexpected_key": marker},
        "oversized value": {**stored, some_key: "x" * 100_000},
        **{f"missing key {k}": {n: v for n, v in stored.items() if n != k} for k in stored},
    }
    for what, data in malformed.items():
        error = expect_raises(ValueError, lambda data=data: provider.restore_reply_reference(rig.scope, data), f"restore of {what}")
        for text in _error_texts(error):
            assert marker not in text and "unexpected_key" not in text, "reply data error echoes the rejected input"
    private = [v for v in (*stored.values(), message.text, message.sender_id, message.external_conversation_id,
                           message.sender_display_name, message.external_tenant_id, message.event_id) if v and len(v) >= 4]
    for where, text in {
        "repr(ReplyReference)": repr(ref), "str(ReplyReference)": str(ref), "repr(InboundMessage)": repr(message),
        "repr(VerifiedRequest)": repr(await rig.verified()),
    }.items():
        for value in private:
            assert value not in text, f"{where} leaks reply or message data"


async def check_tampered_reply_data_is_not_followed(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)
    ref = (await rig.message()).reply_ref
    assert ref is not None
    stored = ref.to_storage()
    allowed = rig.kit.allowed_reply_hosts()
    anchor = min(allowed)
    targets = (*_TAMPERED_TARGETS, f"{anchor}@evil.example.net", f"{anchor}.evil.example.net")
    for key in stored:
        for target in targets:
            try:
                tampered = provider.restore_reply_reference(rig.scope, {**stored, key: target})
            except ValueError:
                continue
            rig.http()
            result = await provider.send_reply(rig.settings, rig.scope, tampered, REPLY_TEXT)
            assert isinstance(result, ReplyResult), "send_reply must return a ReplyResult"
            outside = sorted({r.url.host for r in rig.all_requests if r.url.host not in allowed})
            assert not outside, "send_reply contacted a host taken from tampered reply data"
            assert all(r.url.scheme == "https" and r.url.port in (None, 443) for r in rig.all_requests), (
                "send_reply used plain HTTP or a non-standard port"
            )


async def check_capabilities_match_behaviour(provider: InboundProvider, env: ConformanceEnv) -> None:
    caps = provider.descriptor.inbound
    assert caps is not None
    rig = _Rig(provider, env)
    ref = (await rig.message()).reply_ref
    assert ref is not None
    rig.http()
    result = await provider.send_reply(rig.settings, rig.scope, ref, "x" * (caps.max_reply_chars + 1))
    assert (result.status, result.error_code) == (ReplyStatus.FAILED, InboundErrorCode.REPLY_TOO_LONG), (
        "a reply over max_reply_chars must be FAILED with REPLY_TOO_LONG"
    )
    assert not rig.all_requests, "a reply over max_reply_chars reached the network"
    result = await provider.send_reply(rig.settings, rig.scope, ref, "x" * caps.max_reply_chars)
    assert result.status is ReplyStatus.ACCEPTED, "a reply of exactly max_reply_chars must be accepted"
    main = rig.http()
    result = await provider.send_typing(rig.settings, rig.scope, ref)
    if not caps.typing_indicator:
        assert (result.status, result.error_code) == (ReplyStatus.FAILED, InboundErrorCode.UNSUPPORTED), (
            "typing_indicator=False: send_typing must be FAILED with UNSUPPORTED"
        )
        assert not rig.all_requests, "typing_indicator=False but send_typing made a request"
        return
    assert result.status is ReplyStatus.ACCEPTED, "typing_indicator=True: send_typing must be ACCEPTED on 2xx"
    assert len(main) == 1, "typing_indicator=True: send_typing must make exactly one request"
    rig.http(rig.outcome(ReplyOutcome.UNAVAILABLE))
    result = await provider.send_typing(rig.settings, rig.scope, ref)
    assert result.status in (ReplyStatus.RETRYABLE, ReplyStatus.FAILED), (
        "send_typing on an unavailable provider must be RETRYABLE or FAILED"
    )


async def check_test_connection_returns_typed_result(provider: InboundProvider, env: ConformanceEnv) -> None:
    rig = _Rig(provider, env)

    async def probe() -> ConnectionTestResult:
        try:
            result = await provider.test_connection(rig.settings, rig.scope)
        except Exception as exc:
            raise AssertionError(f"test_connection raised {type(exc).__name__}") from exc
        assert type(result) is ConnectionTestResult, "test_connection must return a ConnectionTestResult"
        assert isinstance(result.status, ConnectionTestStatus), "ConnectionTestResult.status must be a ConnectionTestStatus"
        return result

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("simulated", request=request)

    with env.capture_logs() as logs:
        rig.http()
        results = [await probe()]
        for outcome, what in ((ReplyOutcome.AUTH_REJECTED, "rejected credentials"), (ReplyOutcome.UNAVAILABLE, "an unavailable provider")):
            rig.http(rig.outcome(outcome), aux=False)
            result = await probe()
            results.append(result)
            assert result.status is not ConnectionTestStatus.OK, f"test_connection reported OK on {what}"
        env.mock_http(refuse)
        result = await probe()
        results.append(result)
        assert result.status is not ConnectionTestStatus.OK, "test_connection reported OK although every request failed to connect"
        if rig.kit.aux_rejectable:
            rig.kit.aux_reject_credentials = True
            try:
                rig.http()
                result = await probe()
            finally:
                rig.kit.aux_reject_credentials = False
            results.append(result)
            assert result.status is ConnectionTestStatus.INVALID_CREDENTIALS, (
                "test_connection must report INVALID_CREDENTIALS when the credentials are rejected"
            )
    for line in [*logs, *(repr(r) for r in results)]:
        assert ERROR_MARKER not in line, "test_connection leaks the provider error body"
        for secret in rig.secrets:
            assert secret not in line, "test_connection leaks a credential value"


INBOUND_CHECKS: tuple[Callable[..., Any], ...] = (
    check_inbound_protocol,
    check_parse_rejects_unverified,
    check_parse_rejects_foreign_verified,
    check_verify_fails_closed,
    check_inbound_descriptor,
    check_kit_available,
    check_verify_accepts_kit_request,
    check_malformed_body_handling,
    check_scope_binding,
    check_channel_settings_roundtrip_and_strictness,
    check_reply_classification,
    check_reply_reference_storage,
    check_tampered_reply_data_is_not_followed,
    check_capabilities_match_behaviour,
    check_test_connection_returns_typed_result,
)
