"""AC-11: a new provider built only on ``connectors.core`` is picked up and passes the whole suite."""

import ast
import hmac
import json
import pathlib
from collections.abc import Mapping
from typing import ClassVar, Literal

import connectors
import httpx
import pytest
from connectors import registry
from connectors.core.contracts import Direction, InboundCapabilities, ProviderDescriptor
from connectors.core.http import parse_retry_after, pinned_client
from connectors.core.inbound import BaseInboundProvider, RawInboundRequest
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
    ParsedInbound,
    ReplyResult,
    ReplyStatus,
)
from connectors.core.settings import InboundSettingsBase
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from . import dummy_provider
from . import inbound_defects as d
from .checks import (
    DIRECTION_CHECKS,
    INBOUND_CHECKS,
    check_kit_available,
    check_unconfigured_secret_fails_closed,
    example_settings,
    run_check,
)
from .dummy_provider import DummyEchoProvider, TokenDummyProvider, TypingDummyProvider
from .env import make_env
from .inbound_kits import (
    ERROR_MARKER,
    KITS,
    BaseInboundKit,
    DummyEchoKit,
    ReplyOutcome,
    TokenDummyKit,
)

CASES = [(d, check) for d, checks in DIRECTION_CHECKS.items() for check in checks]


def test_dummy_is_not_registered_globally():
    assert "dummy_echo" not in registry.registered_keys()


def test_dummy_appears_in_both_directions_through_provider_registry(monkeypatch):
    dummy = DummyEchoProvider()
    make_env(monkeypatch, dummy)
    assert dummy in registry.list_output_providers()
    assert dummy in registry.list_providers(Direction.INBOUND)
    assert registry.get_output_provider("dummy_echo") is dummy
    assert "dummy_echo" in registry.registered_keys()
    assert {"teams_workflow", "webhook"} <= registry.registered_keys()  # shipped providers stay registered


def test_dummy_imports_only_core_and_the_ssrf_guard():
    tree = ast.parse(pathlib.Path(dummy_provider.__file__).read_text())
    imported = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and not node.level}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    backend = pathlib.Path(connectors.__file__).resolve().parents[1]
    first_party = {p.stem for p in backend.iterdir() if (p.is_dir() and not p.name.startswith(("_", "."))) or p.suffix == ".py"}
    ours = {name for name in imported if name.split(".")[0] in first_party}
    assert ours
    assert {name for name in ours if not name.startswith("connectors.core")} == {"utils.ssrf_guard"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("direction", "check"), CASES, ids=lambda v: v.__name__ if callable(v) else v.value)
async def test_dummy_conformance(direction, check, monkeypatch):
    dummy = DummyEchoProvider()
    assert direction in dummy.descriptor.directions
    await run_check(check, dummy, make_env(monkeypatch, dummy))


@pytest.mark.asyncio
async def test_dummy_inbound_round_trip():
    from connectors.core.inbound import RawInboundRequest
    from connectors.core.inbound_types import InboundScope

    dummy = DummyEchoProvider()
    scope = InboundScope(app_id=1, channel_id=2)
    settings = example_settings(dummy)
    body = b'{"id": "e1", "conversation": "c1", "sender": "u1", "text": "hello", "kind": "message"}'
    raw = RawInboundRequest(
        method="POST", path="/x", headers={"x-echo-token": DummyEchoProvider.TEST_INBOUND_TOKEN}, query={}, body=body,
    )
    message = dummy.parse(await dummy.verify(raw, settings, scope), scope=scope)
    assert (message.provider_key, message.sender_id, message.text) == ("dummy_echo", "u1", "hello")
    assert message.reply_ref is not None and message.reply_ref.to_storage() == {"conversation": "c1"}


@pytest.mark.asyncio
async def test_dummy_with_empty_secret_fails_closed(monkeypatch):
    dummy = DummyEchoProvider()
    await check_unconfigured_secret_fails_closed(dummy, make_env(monkeypatch, dummy))


@pytest.mark.asyncio
@pytest.mark.parametrize("check", INBOUND_CHECKS, ids=lambda c: c.__name__)
async def test_typing_variant_passes_every_inbound_check(check, monkeypatch):
    """The ``typing_indicator=True`` branches of the capability check are exercised by a provider that has them."""
    typing = TypingDummyProvider()
    assert typing.descriptor.inbound.typing_indicator is True
    await run_check(check, typing, make_env(monkeypatch, typing))


@pytest.mark.asyncio
@pytest.mark.parametrize("check", INBOUND_CHECKS, ids=lambda c: c.__name__)
async def test_token_variant_passes_every_inbound_check(check, monkeypatch):
    """Auxiliary token traffic: replies and the connection test authenticate through a token endpoint."""
    monkeypatch.setitem(KITS, "dummy_echo", TokenDummyKit)
    token_dummy = TokenDummyProvider()
    await run_check(check, token_dummy, make_env(monkeypatch, token_dummy))


@pytest.mark.asyncio
@pytest.mark.parametrize("kit", [d.NoRetryAfterKit, d.ResolvingKit], ids=lambda k: k.__name__)
@pytest.mark.parametrize("check", INBOUND_CHECKS, ids=lambda c: c.__name__)
async def test_kit_variants_pass_every_inbound_check(check, kit, monkeypatch):
    monkeypatch.setitem(KITS, "dummy_echo", kit)
    dummy = DummyEchoProvider()
    await run_check(check, dummy, make_env(monkeypatch, dummy))


@pytest.mark.asyncio
async def test_incomplete_kit_is_rejected(monkeypatch):
    class IncompleteKit:
        def install(self, env):
            return None

    monkeypatch.setitem(KITS, "dummy_echo", IncompleteKit)
    dummy = DummyEchoProvider()
    with pytest.raises(AssertionError, match="lacks valid_request"):
        await run_check(check_kit_available, dummy, make_env(monkeypatch, dummy))


# ---- AC-5: an inbound-only provider built only on connectors.core passes every inbound check -----------------
_MODEL_CONFIG = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class _MinimalConfig(BaseModel):
    model_config = _MODEL_CONFIG


class _MinimalCredentials(BaseModel):
    model_config = _MODEL_CONFIG

    api_key: SecretStr = Field(min_length=1)


class MinimalSettings(InboundSettingsBase):
    provider_key: Literal["minimal_inbound"] = "minimal_inbound"
    public_config: _MinimalConfig
    credentials: _MinimalCredentials

    def public_config_json(self):
        return {}

    def credentials_json(self):
        return {"api_key": self.credentials.api_key.get_secret_value()}


class MinimalInboundProvider(BaseInboundProvider):
    """Smallest legal inbound-only provider: no outbound side, no typing indicator, no auxiliary traffic."""

    descriptor = ProviderDescriptor(
        key="minimal_inbound", name="Minimal inbound", directions=frozenset({Direction.INBOUND}), outbound=None,
        inbound=InboundCapabilities(max_reply_chars=500),
    )
    API_KEY = "minimal-api-key-0123456789"

    def _authenticate(self, raw, settings, material):
        expected = settings.credentials.api_key.get_secret_value().encode()
        if not expected or not hmac.compare_digest(raw.headers.get("x-key", "").encode(), expected):
            raise InboundAuthError()
        return {"source": "minimal"}

    def _parse_verified(self, verified):
        body = json.loads(verified.request.body)
        return ParsedInbound(
            kind=InboundEventKind.MESSAGE, ignore_reason=None, event_id=body["id"], external_conversation_id=body["chat"],
            conversation_kind=ConversationKind.PERSONAL, addressed_to_bot=True, sender_id=body["from"],
            sender_display_name=None, external_tenant_id=None, text=body["text"], attachment_count=0,
            reply_data={"chat": body["chat"]},
        )

    def _validate_reply_data(self, data: Mapping[str, str]) -> None:
        if set(data) != {"chat"} or not 0 < len(data["chat"]) <= 100:
            raise ValueError("Invalid reply data")

    async def _send_reply(self, settings, data, text) -> ReplyResult:
        headers = {"X-Key": settings.credentials.api_key.get_secret_value()}
        try:
            async with pinned_client(10.0) as client:
                response = await client.post("https://minimal.example.com/reply/" + data["chat"], headers=headers, json={"t": text})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.NETWORK_ERROR)
        except httpx.RequestError:
            return ReplyResult(ReplyStatus.UNKNOWN, InboundErrorCode.TIMEOUT_AFTER_SEND)
        code = response.status_code
        if 200 <= code < 300:
            return ReplyResult(ReplyStatus.ACCEPTED, http_status=code)
        if code == 429:
            retry = parse_retry_after(response.headers.get("Retry-After"))
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_THROTTLED, retry, code)
        if code >= 500:
            return ReplyResult(ReplyStatus.RETRYABLE, InboundErrorCode.PROVIDER_UNAVAILABLE, http_status=code)
        rejected = InboundErrorCode.CREDENTIALS_REJECTED if code in (401, 403) else InboundErrorCode.PROVIDER_REJECTED
        return ReplyResult(ReplyStatus.FAILED, rejected, http_status=code)

    def parse_channel_settings(self, public_config, credentials):
        try:
            return MinimalSettings(
                public_config=_MinimalConfig.model_validate(dict(public_config or {})),
                credentials=_MinimalCredentials.model_validate(dict(credentials or {})),
            )
        except ValueError:
            pass
        raise ValueError("Invalid channel settings")

    def check_access(self, settings, message):
        return AccessDecision(True)

    def provider_identity(self, settings):
        return None

    async def test_connection(self, settings) -> ConnectionTestResult:
        return ConnectionTestResult(ConnectionTestStatus.UNSUPPORTED)

    def example_channel(self):
        return InboundChannelExample({}, {"api_key": self.API_KEY})

    def describe_config(self):
        return InboundConfigDescription({"type": "object", "properties": {}}, (CredentialField("api_key", True),))


class MinimalKit(BaseInboundKit):
    STATUSES: ClassVar[dict] = {
        ReplyOutcome.ACCEPTED: 200, ReplyOutcome.REJECTED: 400, ReplyOutcome.NOT_FOUND: 404,
        ReplyOutcome.AUTH_REJECTED: 401, ReplyOutcome.RATE_LIMITED: 429, ReplyOutcome.UNAVAILABLE: 503,
    }

    def valid_request(self, provider, settings, *, scope_hint=None, **overrides):
        key = settings.credentials_json()["api_key"]
        if overrides.pop("wrong_credentials", False):
            key = "nope-" + key
        if overrides.pop("blank_credentials", False):
            key = ""
        body = overrides.pop("body", None)
        if body is None:
            body = self.marker_body_for("evt-0123456789", "chat-0123456789", "user-0123456789", "hello minimal")
        return RawInboundRequest("POST", "/in", {"x-key": key}, {}, body)

    @staticmethod
    def marker_body_for(event: str, chat: str, sender: str, text: str) -> bytes:
        return json.dumps({"id": event, "chat": chat, "from": sender, "text": text}).encode()

    def marker_body(self, marker: str) -> bytes:
        return self.marker_body_for(marker, marker, marker, marker)

    def reply_response(self, request, outcome, *, retry_after=None, variant=0):
        headers = {"Retry-After": retry_after} if retry_after is not None else None
        if outcome is ReplyOutcome.ACCEPTED:
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(self.STATUSES[outcome], headers=headers, json={"error": ERROR_MARKER})

    def is_reply_request(self, request) -> bool:
        return request.url.host == "minimal.example.com" and request.url.path.startswith("/reply/")

    def other_channel(self, provider):
        return InboundChannelExample({}, {"api_key": "minimal-other-key-9876543210"})

    def allowed_reply_hosts(self):
        return frozenset({"minimal.example.com"})


@pytest.mark.asyncio
@pytest.mark.parametrize("check", INBOUND_CHECKS, ids=lambda c: c.__name__)
async def test_inbound_only_provider_passes_every_inbound_check(check, monkeypatch):
    monkeypatch.setitem(KITS, "minimal_inbound", MinimalKit)
    provider = MinimalInboundProvider()
    env = make_env(monkeypatch, provider)
    assert provider.descriptor.directions == {Direction.INBOUND}
    assert provider in registry.list_providers(Direction.INBOUND)
    assert provider not in registry.list_output_providers()
    await run_check(check, provider, env)


def test_inbound_only_provider_without_kit_is_caught(monkeypatch):
    assert "minimal_inbound" not in KITS
    with pytest.raises(AssertionError, match="no InboundKit registered for provider 'minimal_inbound'"):
        check_kit_available(MinimalInboundProvider(), make_env(monkeypatch, MinimalInboundProvider()))


def test_dummy_kit_is_the_registered_one():
    assert KITS["dummy_echo"] is DummyEchoKit
