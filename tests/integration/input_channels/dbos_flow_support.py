"""Helpers of the DBOS flow tests (step_019): a real DBOS runtime, the webhook, a blockable simulated agent."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from main import app as fastapi_app
from services.input_channels import workflow_port
from services.input_channels.workflow_port import workflow_id_for

from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.turn_support import post_event
from tests.integration.input_channels.webhook_support import (
    CONVERSATION,
    REAL_IS_AVAILABLE,
    TEXT,
)
from tests.support.connectors import teams_bot_fakes as tb
from tests.support.dbos_runtime import wait_for_workflow, wait_until

NAME = "Zelda Quokka Visible"
LEAKS = (
    TEXT,
    NAME,
    tb.SERVICE_URL,
    "smba.trafficmanager.net",
    CONVERSATION,
    "29:sender-0123456789",
    "aad-object-0123456789",
    tb.TENANT_ID,
    tb.SECRET,
)
TERMINAL = ("replied", "failed", "unknown", "discarded", "cancelled")


_GATES: list[Gate] = []


class Gate:
    """Blocks the simulated agent (which runs on DBOS's own event loop) until ``release`` is set, thread-safely.

    The wait is a loop of short timeouts checking ``closed``, which the ``flow`` fixture sets in its teardown, so a
    failing test never leaves a workflow blocked on an agent."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self.entered_count = 0
        self.closed = False
        _GATES.append(self)

    def _wait(self) -> None:
        while not (self.release.is_set() or self.closed):
            time.sleep(0.1)

    async def __call__(self) -> None:
        self.entered_count += 1
        self.entered.set()
        await asyncio.to_thread(self._wait)


def close_gates() -> None:
    for gate in _GATES:
        gate.closed = True
    _GATES.clear()


@pytest.fixture
def flow(hook, agent, server, dbos_runtime, monkeypatch):
    """The webhook of ``hook`` wired to the REAL DBOS enqueuer and availability (DBOS launched by ``dbos_runtime``)."""
    monkeypatch.setattr(workflow_port, "is_available", REAL_IS_AVAILABLE)
    workflow_port.set_event_enqueuer(None)
    yield hook
    close_gates()


def event_workflow_id(hook, event_id: int) -> str:
    return workflow_id_for(hook.channel_id, row(event_id).event_key_hash)


def wait_terminal(hook, event_id: int, timeout_s: float = 40.0) -> str:
    wait_until(
        lambda: row(event_id).status in TERMINAL,
        timeout_s,
        f"event {event_id} terminal",
    )
    return row(event_id).status


def wait_workflow_of(hook, event_id: int, timeout_s: float = 40.0) -> str:
    return wait_for_workflow(event_workflow_id(hook, event_id), timeout_s)


def register_only(hook, text: str) -> int:
    """Ingest a message with the enqueuer double: the event is registered and queued, no workflow is started."""
    workflow_port.set_event_enqueuer(hook.enqueuer)
    try:
        return post_text(hook, text)
    finally:
        workflow_port.set_event_enqueuer(None)


def post_text(
    hook, text: str, conversation_type: str | None = None, **over: Any
) -> int:
    payload = hook.message(text=text, **over)
    if conversation_type:
        payload["conversation"]["conversationType"] = conversation_type
    return post_event(hook, payload)


def post_from_own_client(payload: dict, token: str, public_id: str) -> int:
    """POST from the calling thread with its own client (its own event loop and database sessions)."""
    client = TestClient(fastapi_app)
    for _ in range(3):
        resp = client.post(
            f"/public/v1/channels/{public_id}/events",
            content=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        if resp.status_code != 503:  # a lock timeout is retryable: the platform retries
            return resp.status_code
        time.sleep(0.2)
    return resp.status_code


def serialized_text_of(value: Any) -> str:
    """Everything searchable in one DBOS column value: the text, its JSON, and the base64-decoded content."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str):
        raw = value.encode()
    else:
        raw = json.dumps(value, default=str).encode()
    parts = [raw.decode("latin-1")]
    try:
        parts.append(base64.b64decode(raw, validate=True).decode("latin-1"))
    except (binascii.Error, ValueError):
        pass
    return "\n".join(parts)


def leaks_in(
    rows: list[dict[str, Any]], needles: tuple[str, ...] = LEAKS
) -> list[tuple[str, str]]:
    found = []
    for record in rows:
        for column, value in record.items():
            blob = serialized_text_of(value)
            found.extend((column, needle) for needle in needles if needle in blob)
    return found
