"""A graceful shutdown mid-turn loses nothing (step_019 fix round 1).

DBOS is launched INSIDE the running event loop, as the lifespan does, so the async workflows run on that loop and
``DBOS.destroy()`` does not cancel them. The lifespan's order is reproduced: cancel the channel workflows, then
``shutdown_dbos()``. The event must stay non-terminal and its workflow ``PENDING``; relaunching DBOS recovers it and
the turn completes.
"""

from __future__ import annotations

import asyncio

import pytest
from scheduling import periodic_agent_task
from services.input_channels import conversation_guard, turn_flow, workflow_port

from tests.integration.input_channels.dbos_flow_support import (
    Gate,
    close_gates,
    event_workflow_id,
    post_text,
)
from tests.integration.input_channels.runtime_support import row
from tests.integration.input_channels.webhook_support import REAL_IS_AVAILABLE, TEXT
from tests.support.dbos_runtime import (
    launch_dbos_in_loop,
    purge_workflows,
    workflow_status_of,
)

pytestmark = pytest.mark.integration


async def _until(predicate, timeout_s: float = 30.0) -> None:
    for _ in range(int(timeout_s / 0.1)):
        if predicate():
            return
        await asyncio.sleep(0.1)
    raise TimeoutError("condition not reached")


async def test_a_shutdown_mid_turn_leaves_the_event_recoverable_and_a_relaunch_finishes_it(
    hook, agent, server, monkeypatch
):
    monkeypatch.setattr(workflow_port, "is_available", REAL_IS_AVAILABLE)
    workflow_port.set_event_enqueuer(None)
    gate = Gate()
    agent.gate = gate
    try:
        await launch_dbos_in_loop(monkeypatch)
        event_id = await asyncio.to_thread(post_text, hook, TEXT)
        await _until(gate.entered.is_set)
        assert row(event_id).status == "running"
        wid = event_workflow_id(hook, event_id)

        # The lifespan's shutdown order.
        assert await turn_flow.cancel_running_workflows(timeout=10.0) == 0
        periodic_agent_task.shutdown_dbos()
        conversation_guard.dispose_guard_engine(final=True)
        gate.release.set()  # the agent returns after the cancellation; nothing may be recorded for it

        ev = row(event_id)
        assert (
            ev.status == "running" and ev.pending_text == TEXT
        )  # not failed, payload kept
        assert workflow_status_of(wid) == "PENDING"
        assert server.replies == []

        # A restart: the guard engine is reopened and DBOS recovers the pending workflow.
        conversation_guard.reopen_guard_engine()
        agent.gate = None
        await launch_dbos_in_loop(monkeypatch)
        await _until(lambda: row(event_id).status == "replied", 60)
        assert server.replies == ["agent answer"]
    finally:
        close_gates()
        periodic_agent_task.shutdown_dbos()
        conversation_guard.reopen_guard_engine()
        purge_workflows()
