"""Conformance kit of ``teams_bot``: Bot Framework bearer tokens (RS256), a JSON activity, Bot Connector replies.

Microsoft's side (key endpoints and the token endpoint) is served by ``MicrosoftFake``; ``install`` resets the
provider's caches (``reset_caches``) and points DNS at a public address for the allowlisted hosts.
"""

import json
from typing import Any, ClassVar

import httpx
from connectors.core.inbound import RawInboundRequest
from connectors.core.inbound_types import InboundChannelExample, InboundScope
from connectors.core.settings import InboundSettingsBase

from tests.support.connectors import teams_bot_fakes as tb

from ..env import ConformanceEnv
from ..kit_base import ERROR_MARKER, BaseInboundKit, ReplyOutcome


class TeamsBotKit(BaseInboundKit):
    aux_rejectable = True
    STATUSES: ClassVar[dict[ReplyOutcome, tuple[int, ...]]] = {
        ReplyOutcome.ACCEPTED: (200, 201, 202),
        ReplyOutcome.REJECTED: (400, 422),
        ReplyOutcome.NOT_FOUND: (404,),
        ReplyOutcome.AUTH_REJECTED: (401, 403),
        ReplyOutcome.RATE_LIMITED: (429,),
        ReplyOutcome.UNAVAILABLE: (503, 500, 502),
    }

    def __init__(self) -> None:
        self.fake = tb.MicrosoftFake(error_marker=ERROR_MARKER)
        self._provider: Any = None

    @property  # type: ignore[override]
    def aux_reject_credentials(self) -> bool:
        return self.fake.reject_credentials

    @aux_reject_credentials.setter
    def aux_reject_credentials(self, value: bool) -> None:
        self.fake.reject_credentials = value
        if self._provider is not None:
            # A cached token (or cached failure) would hide the change: the next send must ask Entra again.
            self._provider.reset_caches()

    def install(self, env: ConformanceEnv) -> None:
        provider = env.registry.get_inbound("teams_bot")
        self._provider = provider
        provider.reset_caches()
        env.async_dns_answers(tb.PUBLIC_IP)
        original = env.mock_http

        def mock_http(handler: Any) -> list[httpx.Request]:
            # httpcore announces the start of the write before a response or a read error; the generic checks' fake
            # handlers do not, so a ReadTimeout would look like "never sent". Emit that event for replies, except
            # when the handler fails to connect (nothing could have been sent).
            async def traced(request: httpx.Request) -> httpx.Response:
                trace = request.extensions.get("trace")
                announce = (
                    trace is not None and request.url.host == "smba.trafficmanager.net"
                )
                try:
                    response = handler(request)
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    raise
                except Exception:
                    if announce:
                        await trace("http11.send_request_headers.started", {})
                    raise
                if announce:
                    await trace("http11.send_request_headers.started", {})
                return response

            return original(traced)

        env.monkeypatch.setattr(env, "mock_http", mock_http)
        # Some checks verify without mocking HTTP themselves: Microsoft's key endpoints must still answer.
        env.mock_http(lambda request: self.fake.handle(request) or httpx.Response(599))

    def valid_request(
        self,
        provider: Any,
        settings: InboundSettingsBase,
        *,
        scope_hint: InboundScope | None = None,
        **overrides: Any,
    ) -> RawInboundRequest:
        config = settings.public_config  # type: ignore[attr-defined]
        wrong = overrides.pop("wrong_credentials", False)
        blank = overrides.pop("blank_credentials", False)
        body = overrides.pop("body", None)
        assert not overrides, (
            f"TeamsBotKit does not support overrides {sorted(overrides)}"
        )
        if body is None:
            body = json.dumps(tb.activity(tenant=config.allowed_tenant_ids[0])).encode()
        service_url = tb.SERVICE_URL
        try:
            declared = json.loads(body).get("serviceUrl")
            service_url = declared if isinstance(declared, str) else service_url
        except (ValueError, AttributeError, RecursionError):
            pass
        token = tb.make_token(
            audience=config.bot_app_id,
            service_url=service_url,
            key_name="wrong" if wrong else None,
        )
        header = "Bearer " if blank else f"Bearer {token}"
        return RawInboundRequest(
            method="POST",
            path="/teams",
            headers={"Authorization": header},
            query={},
            body=body,
        )

    def marker_body(self, marker: str) -> bytes:
        return json.dumps(
            {
                "type": "message",
                "id": marker,
                "channelId": "msteams",
                "serviceUrl": marker,
                "text": marker,
                "from": {"id": marker, "name": marker},
                "recipient": {"id": marker, "name": marker},
                "conversation": {
                    "id": marker,
                    "conversationType": "personal",
                    "tenantId": marker,
                },
            }
        ).encode()

    def aux_handler(self, request: httpx.Request) -> httpx.Response | None:
        return self.fake.handle(request)

    def reply_response(
        self,
        request: httpx.Request,
        outcome: ReplyOutcome,
        *,
        retry_after: str | None = None,
        variant: int = 0,
    ) -> httpx.Response:
        options = self.STATUSES[outcome]
        status = options[variant % len(options)]
        if outcome is ReplyOutcome.ACCEPTED:
            return httpx.Response(status, json={"id": "reply-1"})
        headers = {"Retry-After": retry_after} if retry_after is not None else None
        return httpx.Response(status, headers=headers, json={"error": ERROR_MARKER})

    def is_reply_request(self, request: httpx.Request) -> bool:
        return (
            request.method == "POST"
            and request.url.host == "smba.trafficmanager.net"
            and "/activities" in request.url.path
        )

    def other_channel(self, provider: Any) -> InboundChannelExample:
        public = {
            "app_type": "single_tenant",
            "bot_app_id": tb.OTHER_APP_ID,
            "bot_tenant_id": tb.OTHER_TENANT_ID,
            "allowed_tenant_ids": [tb.OTHER_TENANT_ID],
        }
        return InboundChannelExample(public, {"client_secret": tb.OTHER_SECRET})

    def allowed_reply_hosts(self) -> frozenset[str]:
        return frozenset({"smba.trafficmanager.net", tb.ENTRA_HOST})

    def extra_secrets(self) -> tuple[str, ...]:
        return (tb.ACCESS_TOKEN,)
