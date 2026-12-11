"""Generic provider registry mechanism (the key -> instance map lives in ``connectors.registry``)."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Protocol, cast

from connectors.core.contracts import (
    Direction,
    InboundCapabilities,
    InboundProvider,
    OutboundCapabilities,
    OutboundProvider,
    ProviderDescriptor,
)
from connectors.core.errors import InboundProviderNotFoundError, ProviderNotFoundError
from connectors.core.inbound import BaseInboundProvider
from connectors.core.inbound_types import ReplyFormat


class _Described(Protocol):
    descriptor: ProviderDescriptor


def _validate_inbound(key: str, provider: _Described) -> None:
    """Check inbound direction/capability coherence, provider conformance and capability sanity."""
    descriptor = provider.descriptor
    capabilities = descriptor.inbound
    declares_inbound = Direction.INBOUND in descriptor.directions
    if declares_inbound != (capabilities is not None):
        raise ValueError(f"Provider '{key}': INBOUND direction and inbound capabilities must be declared together")
    if capabilities is None:
        return
    if not isinstance(provider, BaseInboundProvider):
        raise TypeError(f"Provider '{key}' declares inbound capabilities but does not derive from BaseInboundProvider")
    if not isinstance(provider, InboundProvider):  # guards against drift between the base class and the Protocol
        raise TypeError(f"Provider '{key}' declares inbound capabilities but does not implement InboundProvider")
    _validate_inbound_capabilities(key, capabilities)


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _validate_inbound_capabilities(key: str, capabilities: InboundCapabilities) -> None:
    if not _is_positive_int(capabilities.max_reply_chars):
        raise ValueError(f"Provider '{key}': max_reply_chars must be a positive integer")
    if not _is_positive_int(capabilities.max_body_bytes):
        raise ValueError(f"Provider '{key}': max_body_bytes must be a positive integer")
    if not isinstance(capabilities.reply_format, ReplyFormat):
        raise ValueError(f"Provider '{key}': reply_format must be a ReplyFormat")  # noqa: TRY004 - invalid declaration, uniformly ValueError
    for name in ("typing_indicator", "mention_required_in_shared"):
        if not isinstance(getattr(capabilities, name), bool):
            raise ValueError(f"Provider '{key}': {name} must be a boolean")  # noqa: TRY004
    refresh = capabilities.typing_refresh_seconds
    if refresh is not None:
        if not capabilities.typing_indicator:
            raise ValueError(f"Provider '{key}': typing_refresh_seconds requires typing_indicator")
        if (
            isinstance(refresh, bool) or not isinstance(refresh, int | float)
            or not math.isfinite(refresh) or refresh <= 0
        ):
            raise ValueError(f"Provider '{key}': typing_refresh_seconds must be a finite positive number")
    for name in ("credential_bound_fields", "connection_test_fields"):
        fields = getattr(capabilities, name)
        if (
            not isinstance(fields, tuple)
            or not all(isinstance(f, str) and f for f in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError(f"Provider '{key}': {name} must be a tuple of unique non-empty strings")
    if set(capabilities.credential_bound_fields) & set(capabilities.connection_test_fields):
        raise ValueError(
            f"Provider '{key}': connection_test_fields must not repeat credential_bound_fields (those are always tested)"
        )


class ProviderRegistry:
    def __init__(self, providers: Mapping[str, _Described]):
        for key, provider in providers.items():
            descriptor = provider.descriptor
            if descriptor.key != key:
                raise ValueError(f"Provider registered as '{key}' declares key '{descriptor.key}'")
            declares_outbound = Direction.OUTBOUND in descriptor.directions
            if declares_outbound != (descriptor.outbound is not None):
                raise ValueError(
                    f"Provider '{key}': OUTBOUND direction and outbound capabilities must be declared together",
                )
            if descriptor.outbound is not None and not isinstance(provider, OutboundProvider):
                raise TypeError(f"Provider '{key}' declares outbound capabilities but does not implement OutboundProvider")
            _validate_inbound(key, provider)
        self._providers: dict[str, _Described] = dict(providers)

    def get_outbound(self, key: str) -> OutboundProvider:
        provider = self.find_outbound(key)
        if provider is None:
            raise ProviderNotFoundError(key)
        return provider

    def find_outbound(self, key: str | None) -> OutboundProvider | None:
        if key is None:
            return None
        provider = self._providers.get(key)
        if provider is None or provider.descriptor.outbound is None:
            return None
        return cast(OutboundProvider, provider)  # conformance is checked in __init__

    def list_outbound(self) -> list[OutboundProvider]:
        return [p for p in (self.find_outbound(key) for key in self._providers) if p is not None]

    def get_inbound(self, key: str) -> InboundProvider:
        provider = self.find_inbound(key)
        if provider is None:
            raise InboundProviderNotFoundError(key)
        return provider

    def find_inbound(self, key: str | None) -> InboundProvider | None:
        if key is None:
            return None
        provider = self._providers.get(key)
        if provider is None or provider.descriptor.inbound is None:
            return None
        return cast(InboundProvider, provider)  # conformance is checked in __init__

    def inbound_capabilities(self, key: str) -> InboundCapabilities:
        """Return the (non-optional) inbound capabilities; raises ``InboundProviderNotFoundError``."""
        capabilities = self.get_inbound(key).descriptor.inbound
        if capabilities is None:  # unreachable: find_inbound only returns providers that declare them
            raise InboundProviderNotFoundError(key)
        return capabilities

    def list_inbound(self) -> list[InboundProvider]:
        return [p for p in (self.find_inbound(key) for key in self._providers) if p is not None]

    def list(self, direction: Direction | None = None) -> list[_Described]:
        return [
            p for p in self._providers.values()
            if direction is None or direction in p.descriptor.directions
        ]

    def keys(self) -> frozenset[str]:
        return frozenset(self._providers)

    def outbound_keys_where(self, predicate: Callable[[OutboundCapabilities], bool]) -> tuple[str, ...]:
        return tuple(
            key for key, p in self._providers.items()
            if p.descriptor.outbound is not None and predicate(p.descriptor.outbound)
        )
