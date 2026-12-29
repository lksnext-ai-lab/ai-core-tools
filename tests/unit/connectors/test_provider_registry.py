"""``ProviderRegistry`` construction invariants."""

from dataclasses import replace

import pytest
from connectors import registry as connectors_registry
from connectors.core.contracts import (
    Direction,
    InboundCapabilities,
    OutboundCapabilities,
    ProviderDescriptor,
)
from connectors.core.errors import InboundProviderNotFoundError, ProviderNotFoundError
from connectors.core.registry import ProviderRegistry
from connectors.registry import (
    find_input_provider,
    get_input_capabilities,
    get_output_provider,
    list_input_providers,
    list_output_providers,
)
from pydantic import ValidationError

from .conformance.dummy_provider import DummyEchoProvider


class _Bare:
    def __init__(self, descriptor):
        self.descriptor = descriptor


def test_key_mismatch_is_rejected():
    real = get_output_provider("webhook")
    with pytest.raises(ValueError, match="declares key"):
        ProviderRegistry({"other": real})


def test_outbound_direction_without_capabilities_is_rejected():
    bare = _Bare(ProviderDescriptor(key="x", name="X", outbound=None))
    with pytest.raises(ValueError, match="declared together"):
        ProviderRegistry({"x": bare})


def test_capabilities_without_outbound_direction_is_rejected():
    bare = _Bare(ProviderDescriptor(key="x", name="X", directions=frozenset({Direction.INBOUND}),
                                    outbound=OutboundCapabilities()))
    with pytest.raises(ValueError, match="declared together"):
        ProviderRegistry({"x": bare})


def test_non_conforming_outbound_provider_is_rejected():
    bare = _Bare(ProviderDescriptor(key="x", name="X"))
    with pytest.raises(TypeError, match="OutboundProvider"):
        ProviderRegistry({"x": bare})


def test_lookup_helpers():
    registry = ProviderRegistry({"webhook": get_output_provider("webhook")})
    assert registry.find_outbound(None) is None and registry.find_outbound("nope") is None
    with pytest.raises(ProviderNotFoundError, match="Unsupported output provider: nope"):
        registry.get_outbound("nope")


# --- inbound direction (input channels) -------------------------------------------------------------------------

_INBOUND_ONLY = frozenset({Direction.INBOUND})


def _bare_inbound() -> _Bare:
    return _Bare(ProviderDescriptor(
        key="x", name="X", directions=_INBOUND_ONLY, outbound=None, inbound=InboundCapabilities(max_reply_chars=100),
    ))


def _dummy_with(**overrides) -> DummyEchoProvider:
    class _Dummy(DummyEchoProvider):
        descriptor = replace(
            DummyEchoProvider.descriptor, inbound=replace(DummyEchoProvider.descriptor.inbound, **overrides),
        )

    return _Dummy()


def test_inbound_direction_without_capabilities_is_rejected():
    bare = _Bare(ProviderDescriptor(key="x", name="X", directions=_INBOUND_ONLY, outbound=None))
    with pytest.raises(ValueError, match="INBOUND direction and inbound capabilities"):
        ProviderRegistry({"x": bare})


def test_inbound_capabilities_without_direction_is_rejected():
    bare = _Bare(ProviderDescriptor(
        key="x", name="X", outbound=None, directions=frozenset(), inbound=InboundCapabilities(max_reply_chars=100),
    ))
    with pytest.raises(ValueError, match="INBOUND direction and inbound capabilities"):
        ProviderRegistry({"x": bare})


def test_inbound_provider_not_deriving_from_base_is_rejected():
    with pytest.raises(TypeError, match="BaseInboundProvider"):
        ProviderRegistry({"x": _bare_inbound()})


@pytest.mark.parametrize(("overrides", "match"), [
    ({"max_reply_chars": 0}, "max_reply_chars"),
    ({"max_reply_chars": -1}, "max_reply_chars"),
    ({"max_reply_chars": True}, "max_reply_chars"),
    ({"max_body_bytes": 0}, "max_body_bytes"),
    ({"reply_format": "markdown"}, "reply_format must be a ReplyFormat"),
    ({"typing_indicator": 1}, "typing_indicator must be a boolean"),
    ({"mention_required_in_shared": "yes"}, "mention_required_in_shared must be a boolean"),
    ({"typing_indicator": False, "typing_refresh_seconds": 5.0}, "typing_refresh_seconds requires typing_indicator"),
    ({"typing_indicator": True, "typing_refresh_seconds": 0}, "typing_refresh_seconds must be a finite positive"),
    ({"typing_indicator": True, "typing_refresh_seconds": -1.0}, "typing_refresh_seconds must be a finite positive"),
    ({"typing_indicator": True, "typing_refresh_seconds": True}, "typing_refresh_seconds must be a finite positive"),
    ({"typing_indicator": True, "typing_refresh_seconds": float("inf")},
     "typing_refresh_seconds must be a finite positive"),
    ({"typing_indicator": True, "typing_refresh_seconds": float("nan")},
     "typing_refresh_seconds must be a finite positive"),
    ({"credential_bound_fields": ["bot_app_id"]}, "credential_bound_fields must be a tuple"),
    ({"credential_bound_fields": ("a", "a")}, "credential_bound_fields must be a tuple"),
    ({"credential_bound_fields": ("",)}, "credential_bound_fields must be a tuple"),
    ({"credential_bound_fields": (1,)}, "credential_bound_fields must be a tuple"),
    ({"connection_test_fields": ["bot_app_id"]}, "connection_test_fields must be a tuple"),
    ({"connection_test_fields": ("a", "a")}, "connection_test_fields must be a tuple"),
    ({"connection_test_fields": ("",)}, "connection_test_fields must be a tuple"),
    ({"connection_test_fields": (1,)}, "connection_test_fields must be a tuple"),
    ({"credential_bound_fields": ("a",), "connection_test_fields": ("a", "b")}, "connection_test_fields must not repeat"),
])
def test_invalid_inbound_capabilities_are_rejected(overrides, match):
    overrides = {"typing_indicator": False, **overrides}
    with pytest.raises(ValueError, match=f"Provider 'dummy_echo': {match}"):
        ProviderRegistry({"dummy_echo": _dummy_with(**overrides)})


def test_valid_typing_refresh_is_accepted():
    provider = _dummy_with(typing_indicator=True, typing_refresh_seconds=8.0)
    assert ProviderRegistry({"dummy_echo": provider}).list_inbound() == [provider]


def test_inbound_lookup_helpers():
    dummy = DummyEchoProvider()
    registry = ProviderRegistry({"dummy_echo": dummy, "webhook": get_output_provider("webhook")})
    assert registry.get_inbound("dummy_echo") is dummy
    assert registry.find_inbound("dummy_echo") is dummy
    assert registry.find_inbound(None) is None and registry.find_inbound("x") is None
    for key in ("webhook", "x"):
        with pytest.raises(InboundProviderNotFoundError) as exc_info:
            registry.get_inbound(key)
        assert isinstance(exc_info.value, ValueError)
        assert str(exc_info.value) == f"Unsupported input provider: {key}"
    assert registry.list_inbound() == [dummy]
    assert dummy in registry.list_outbound()  # bidirectional provider stays outbound-visible


def test_real_registry_has_only_the_teams_bot_input_provider_and_unchanged_outputs():
    assert [p.descriptor.key for p in list_input_providers()] == ["teams_bot"]
    assert find_input_provider("webhook") is None
    assert [p.descriptor.key for p in list_output_providers()] == ["teams_workflow", "webhook"]


def test_inbound_capabilities_accessor():
    dummy = DummyEchoProvider()
    registry = ProviderRegistry({"dummy_echo": dummy, "webhook": get_output_provider("webhook")})
    assert registry.inbound_capabilities("dummy_echo") is dummy.descriptor.inbound
    for key in ("webhook", "x"):
        with pytest.raises(InboundProviderNotFoundError, match=f"Unsupported input provider: {key}"):
            registry.inbound_capabilities(key)


def test_real_registry_input_capabilities_unknown_key():
    with pytest.raises(InboundProviderNotFoundError, match="Unsupported input provider: webhook"):
        get_input_capabilities("webhook")


# ---- settings union ---------------------------------------------------------------------------------
def test_input_union_members_match_providers():
    expected = set()
    for provider in connectors_registry.list_input_providers():
        example = provider.example_channel()
        expected.add(
            type(
                provider.parse_channel_settings(
                    example.public_config, example.credentials
                )
            )
        )
    assert {
        connectors_registry.InputChannelSettings
    } == expected  # single member: no discriminator possible


def test_union_adapter_roundtrips_and_rejects_extra_keys_without_echo():
    example = connectors_registry.get_input_provider("teams_bot").example_channel()
    data = {
        "provider_key": "teams_bot",
        "public_config": example.public_config,
        "credentials": example.credentials,
    }
    assert (
        connectors_registry.INPUT_CHANNEL_SETTINGS_ADAPTER.validate_python(data).provider_key
        == "teams_bot"
    )
    marker = "unexpected-value-marker-8c1d"
    for bad in (
        {**data, "extra": marker},
        {**data, "public_config": {**example.public_config, "extra": marker}},
        {**data, "credentials": {**example.credentials, "extra": marker}},
    ):
        with pytest.raises(ValidationError) as exc:
            connectors_registry.INPUT_CHANNEL_SETTINGS_ADAPTER.validate_python(bad)
        text = f"{exc.value!s} {exc.value!r}"
        assert marker not in text and example.credentials["client_secret"] not in text
