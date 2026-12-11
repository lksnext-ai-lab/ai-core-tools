"""Value types of the webhook ingestion (AD-11): the result handed to the router and the resolved channel target."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from http import HTTPStatus

from connectors.core.contracts import InboundCapabilities, InboundProvider
from connectors.core.inbound import RawInboundRequest
from connectors.core.inbound_types import InboundScope
from connectors.core.settings import InboundSettingsBase


@dataclass(frozen=True)
class IngestResult:
    """What the router answers: only a status (the bodies are uniform and fixed), the log ``outcome`` and, for a
    429, the ``Retry-After`` seconds."""

    http_status: HTTPStatus
    outcome: str
    retry_after: int | None = None


@dataclass(frozen=True)
class Rejection:
    """The channel could not be used. ``channel_id``/``error_code`` are set when the channel exists and the
    failure is worth a (rate-limited) status write; the HTTP answer stays the uniform one regardless."""

    result: IngestResult
    channel_id: int | None = None
    provider_key: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class ChannelTarget:
    """A usable channel: no ORM row, only its id, provider and typed settings."""

    channel_id: int
    provider_key: str
    provider: InboundProvider
    caps: InboundCapabilities
    settings: InboundSettingsBase
    scope: InboundScope


class MalformedRequestError(ValueError):
    """The request cannot be turned into a ``RawInboundRequest`` (ambiguous headers). The message is fixed."""

    def __init__(self) -> None:
        super().__init__("malformed inbound request")


def build_raw_request(
    *,
    method: str,
    path: str,
    headers: Iterable[tuple[str, str]],
    query: dict[str, str],
    body: bytes,
) -> RawInboundRequest:
    """Build the provider-facing request. Repeated headers are merged (RFC 9110) except ``Authorization``.

    The router uses this so it never imports ``connectors``.

    Raises:
        MalformedRequestError: ``Authorization`` appears more than once (the proof would be ambiguous: a proxy
            could read a different copy than the one verified) or names differ only in case.
    """
    merged: dict[str, str] = {}
    for name, value in headers:
        key = name.lower()
        if key in merged:
            if key == "authorization":
                raise MalformedRequestError
            merged[key] = f"{merged[key]}, {value}"
        else:
            merged[key] = value
    try:
        return RawInboundRequest(
            method=method, path=path, headers=merged, query=query, body=body
        )
    except (TypeError, ValueError):
        raise MalformedRequestError from None
