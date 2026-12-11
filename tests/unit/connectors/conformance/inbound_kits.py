"""Per-provider test kits for the inbound conformance checks (AD-16).

A kit knows how to build a request a provider accepts (signing, tokens, JWKS and so on live here, never in the
generic checks), how to answer the provider's auxiliary HTTP traffic (token endpoint, key sets) and what the
provider's reply endpoint answers for each ``ReplyOutcome`` (the generic checks never assume that HTTP status is the
truth: Slack answers ``200 {"ok": false}``). Every registered input provider needs one: ``check_kit_available``
fails otherwise, so a new provider cannot skip the suite.

Contract notes for kit authors:
- ``valid_request`` overrides every kit honours: ``wrong_credentials=True`` (authenticated with the wrong secret or
  key), ``blank_credentials=True`` (authenticated with an empty secret) and ``body=<bytes>`` (replace the payload; when
  the authentication scheme covers the body, e.g. an HMAC, the kit re-authenticates over the new body so only the
  body is "wrong").
- ``settings.credentials_json()`` must equal the provider's example credentials, so a provider that normalises
  credentials must ship an already-normalised example.
- Every non-2xx body a kit produces carries ``ERROR_MARKER``; checks assert it never reaches logs or reprs.
"""


import json
from collections.abc import Callable
from typing import Any, ClassVar

import httpx
from connectors.core.inbound import RawInboundRequest
from connectors.core.inbound_types import InboundChannelExample, InboundScope
from connectors.core.settings import InboundSettingsBase

from .kit_base import (
    BODY_MARKER,
    ERROR_MARKER,
    BaseInboundKit,
    InboundKit,
    ReplyOutcome,
)
from .kits.teams_bot import TeamsBotKit

__all__ = [
    "BODY_MARKER", "ERROR_MARKER", "KITS", "BaseInboundKit", "DummyEchoKit", "InboundKit", "ReplyOutcome", "TeamsBotKit",
    "TokenDummyKit",
]


class DummyEchoKit(BaseInboundKit):
    """Kit of the fictitious ``dummy_echo`` provider: a shared-token header and a JSON body."""

    CONVERSATION = "conversation-0123456789"
    SENDER = "sender-0123456789"
    TEXT = "hello from the conformance kit"
    OTHER_TOKEN = "dummy-other-channel-token-9876"  # test-only value, never a real secret
    STATUSES: ClassVar[dict[ReplyOutcome, tuple[int, ...]]] = {
        ReplyOutcome.ACCEPTED: (200, 202, 204),
        ReplyOutcome.REJECTED: (400, 422),
        ReplyOutcome.NOT_FOUND: (404,),
        ReplyOutcome.AUTH_REJECTED: (401, 403),
        ReplyOutcome.RATE_LIMITED: (429,),
        ReplyOutcome.UNAVAILABLE: (503, 500, 502),
    }

    def __init__(self) -> None:
        self.aux_reject_credentials = False

    def valid_request(
        self, provider: Any, settings: InboundSettingsBase, *, scope_hint: InboundScope | None = None, **overrides: Any,
    ) -> RawInboundRequest:
        token = settings.credentials_json()["token"]
        if overrides.pop("wrong_credentials", False):
            token = "wrong-" + token[::-1]
        if overrides.pop("blank_credentials", False):
            token = ""
        body = overrides.pop("body", None)
        if body is None:
            body = json.dumps({
                "id": "event-0123456789", "conversation": self.CONVERSATION, "sender": self.SENDER,
                "text": self.TEXT, "kind": "message",
            }).encode()
        assert not overrides, f"DummyEchoKit does not support overrides {sorted(overrides)}"
        return RawInboundRequest(method="POST", path="/inbound", headers={"x-echo-token": token}, query={}, body=body)

    def marker_body(self, marker: str) -> bytes:
        return json.dumps(
            {"id": marker, "conversation": marker, "sender": marker, "text": marker, "kind": "message"},
        ).encode()

    def aux_handler(self, request: httpx.Request) -> httpx.Response | None:
        if request.url.host != "auth.echo.example.com":
            return None
        if self.aux_reject_credentials:
            return httpx.Response(401, json={"error": ERROR_MARKER})
        return httpx.Response(200, json={"access_token": TokenDummyKit.ACCESS_TOKEN, "expires_in": 3600})

    def reply_response(
        self, request: httpx.Request, outcome: ReplyOutcome, *, retry_after: str | None = None, variant: int = 0,
    ) -> httpx.Response:
        options = self.STATUSES[outcome]
        status = options[variant % len(options)]
        if outcome is ReplyOutcome.ACCEPTED:
            return httpx.Response(status, json={"ok": True})
        headers = {"Retry-After": retry_after} if retry_after is not None else None
        return httpx.Response(status, headers=headers, json={"error": ERROR_MARKER})

    def is_reply_request(self, request: httpx.Request) -> bool:
        return request.method == "POST" and request.url.host == "echo.example.com" and request.url.path.startswith("/replies/")

    def other_channel(self, provider: Any) -> InboundChannelExample:
        return InboundChannelExample({"prefix": "other"}, {"token": self.OTHER_TOKEN})

    def allowed_reply_hosts(self) -> frozenset[str]:
        return frozenset({"echo.example.com"})


class TokenDummyKit(DummyEchoKit):
    """Kit of ``TokenDummyProvider``: replies need an access token fetched from an auxiliary endpoint."""

    ACCESS_TOKEN = "issued-access-token-0123456789"  # test-only value, never a real secret
    aux_rejectable = True

    def allowed_reply_hosts(self) -> frozenset[str]:
        return frozenset({"echo.example.com", "auth.echo.example.com"})

    def extra_secrets(self) -> tuple[str, ...]:
        return (self.ACCESS_TOKEN,)


KITS: dict[str, Callable[[], InboundKit]] = {"dummy_echo": DummyEchoKit, "teams_bot": TeamsBotKit}
