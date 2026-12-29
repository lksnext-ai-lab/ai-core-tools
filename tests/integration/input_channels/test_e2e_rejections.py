"""End to end: a tenant outside the allow-list (AC-7) and a ``serviceUrl`` that is not Microsoft's (AC-24).

Real webhook, PostgreSQL and DBOS. Every outbound request of the process (the simulated Microsoft side, the Bot
Connector and any other host) is recorded, so "no request" is a statement about the whole network, not about one
fake. Webhook-only versions of both cases (no DBOS) live in ``test_webhook_endpoint.py`` and in the provider unit
tests; the end-to-end additions are the real workflow, the stored outcome and the absence of retries.
"""

from __future__ import annotations

import time

import pytest

from tests.integration.input_channels.dbos_flow_support import (
    wait_terminal,
    wait_workflow_of,
)
from tests.integration.input_channels.e2e_support import PERSONAL, activity, send
from tests.integration.input_channels.runtime_support import row
from tests.support.connectors import teams_bot_fakes as tb
from tests.support.dbos_runtime import wait_until, workflow_rows

pytestmark = pytest.mark.integration

EVIL = "https://evil.example.com/emea/"
STABILITY_WINDOW_S = 2.0  # bounded: long enough for a retry loop (sub-second back-offs) to show itself


@pytest.fixture
def seen(flow, server):
    """Every outbound request of the process from now on (the Bot Connector double and Microsoft's endpoints)."""
    return flow.env.mock_http(server.handle)


def _non_key_requests(requests) -> list[str]:
    """Anything except the GET of Microsoft's public signing keys / metadata (needed to verify any token)."""
    return [
        f"{r.method} {r.url.host}{r.url.path}"
        for r in requests
        if not (r.method == "GET" and r.url.host in {tb.BF_HOST, tb.ENTRA_HOST})
    ]


def test_ac7_a_tenant_outside_the_allow_list_is_403_with_no_state_workflow_agent_or_outbound_request(
    flow, agent, server, seen
):
    payload = activity(flow, "hola", kind=PERSONAL, tenant=tb.OTHER_TENANT_ID)
    response = flow.post(payload)
    assert (response.status_code, response.json()) == (403, {"detail": "Forbidden"})
    assert flow.events() == []
    assert workflow_rows(f"input-channel-event-{flow.channel_id}-") == []
    assert agent.calls == [] and server.requests == []
    assert _non_key_requests(seen) == []  # no token request, no Bot Connector call, no other host
    assert flow.channel().last_error_code == "ACCESS_DENIED"
    # The channel keeps working for its own tenant afterwards (the denial left nothing behind).
    event_id = send(flow, activity(flow, "hola de nuevo", kind=PERSONAL))
    assert wait_terminal(flow, event_id) == "replied"


def test_ac24_a_service_url_outside_microsofts_hosts_fails_the_event_with_no_token_request_and_no_retry(
    flow, agent, server, seen
):
    payload = activity(flow, "hola", kind=PERSONAL, service_url=EVIL)
    event_id = send(flow, payload, token=tb.make_token(service_url=EVIL))
    assert wait_terminal(flow, event_id) == "failed"
    assert wait_workflow_of(flow, event_id) == "SUCCESS"
    ev = row(event_id)
    assert ev.error_code == "REPLY_ENDPOINT_REJECTED"
    assert (ev.pending_text, ev.pending_reply, ev.reply_ref) == (None, None, None)
    # The turn itself ran (waited for, never assumed: the executor is this process, so the call is recorded before
    # the terminal state; the wait only makes the assertion independent of scheduling).
    wait_until(lambda: len(agent.calls) == 1, 10, "the agent call was recorded")
    # No token was requested (it would have been sent to the Entra endpoint) and nothing was sent anywhere.
    assert _non_key_requests(seen) == []
    assert server.token_requests == 0 and server.requests == []
    assert [r for r in seen if r.url.host == "evil.example.com"] == []
    # ``send_part`` counts the attempt before it delivers: the rejected endpoint is exactly one attempt, no retry.
    assert ev.reply_attempts == 1
    assert flow.channel().last_error_code == "REPLY_ENDPOINT_REJECTED"
    # Terminal and stable: after a short bounded window nothing moved (no retry, no request, no new workflow).
    before = (row(event_id).status, row(event_id).reply_attempts, len(agent.calls))
    deadline = time.monotonic() + STABILITY_WINDOW_S
    while time.monotonic() < deadline:
        assert _non_key_requests(seen) == [] and len(agent.calls) == 1
        time.sleep(0.1)
    assert (row(event_id).status, row(event_id).reply_attempts, len(agent.calls)) == before
    assert len(workflow_rows(f"input-channel-event-{flow.channel_id}-")) == 1
