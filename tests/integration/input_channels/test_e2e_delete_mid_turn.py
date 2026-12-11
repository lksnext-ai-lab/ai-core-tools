"""End to end: deleting a channel in the middle of a turn (AC-32).

The channel is deleted through the real internal API (``DELETE /internal/apps/{app}/input-channels/{id}``, the
route an administrator uses) while one turn is blocked inside the simulated agent and a second event of the same
conversation waits in the DBOS partition behind it. When the agent is released: the answer is never sent, nothing is
retried, the event that was queued for the deleted channel never runs the agent, and both workflows end without
error. The service-level variants (``purge_channel`` called directly) are in ``test_dbos_flow.py`` and
``test_dbos_recovery.py``; this one adds the HTTP delete as the trigger.
"""

from __future__ import annotations

import pytest
from db.database import SessionLocal
from models.input_channel import InputChannel
from models.input_channel_runtime import InputChannelEvent
from services.conversation_service import ConversationService
from services.input_channels import orphan_cleanup, purge

from tests.integration.input_channels.dbos_flow_support import Gate, event_workflow_id
from tests.integration.input_channels.e2e_support import (
    GROUP,
    activity,
    owner_headers_of,
    remove_collaborators,
    send,
)
from tests.integration.input_channels.runtime_support import row
from tests.support.dbos_runtime import (
    wait_for_workflow,
    wait_until,
    workflow_rows,
    workflow_status_of,
)

pytestmark = pytest.mark.integration

CONVERSATION = "19:delete-mid-turn@thread.v2"
RECOVERY_ATTEMPTS = 1


@pytest.fixture
def owner(flow):
    headers = owner_headers_of(flow)
    yield headers
    remove_collaborators(flow.ids["app"])


@pytest.fixture
def cleanups(monkeypatch):
    """Checkpoint and file removal are recorded instead of executed (no checkpointer pool outside the lifespan)."""
    done: dict[str, list] = {"purge_threads": [], "orphan_threads": [], "files": []}

    async def delete_thread_history(agent_id, session_id):
        done["orphan_threads"].append((agent_id, session_id))  # only the turn's orphan path calls this one

    monkeypatch.setattr(
        orphan_cleanup.ConversationService,
        "delete_thread_history",
        staticmethod(delete_thread_history),
    )
    monkeypatch.setattr(
        ConversationService,
        "delete_thread_histories_in_background",
        staticmethod(lambda threads: done["purge_threads"].extend(threads)),
    )
    monkeypatch.setattr(
        purge.FileManagementService,
        "delete_conversation_storage",
        lambda self, agent_id, user_context, conv_id: done["files"].append(conv_id),
    )
    return done


def _event_exists(event_id: int) -> bool:
    s = SessionLocal()
    try:
        return s.get(InputChannelEvent, event_id) is not None
    finally:
        s.close()


def test_deleting_the_channel_mid_turn_sends_nothing_retries_nothing_and_never_runs_the_queued_event(
    flow, agent, server, owner, cleanups
):
    gate = Gate()
    agent.gate = gate
    first = send(flow, activity(flow, "turn in flight", kind=GROUP, conversation=CONVERSATION))
    assert gate.entered.wait(30)
    queued = send(flow, activity(flow, "queued behind it", kind=GROUP, conversation=CONVERSATION))
    first_wid, queued_wid = event_workflow_id(flow, first), event_workflow_id(flow, queued)
    wait_until(
        lambda: workflow_status_of(queued_wid) == "ENQUEUED",
        30,
        "the second workflow waiting in its partition",
    )
    assert row(queued).status == "queued" and row(queued).pending_text is not None
    server.requests.clear()  # the typing indicator of the first turn is not a reply

    response = flow.client.delete(
        f"/internal/apps/{flow.ids['app']}/input-channels/{flow.channel_id}",
        headers=owner,
    )
    assert response.status_code == 204
    s = SessionLocal()
    try:
        assert s.get(InputChannel, flow.channel_id) is None
    finally:
        s.close()
    assert not _event_exists(first) and not _event_exists(queued)

    # The purge itself cleaned the conversation's checkpoint and files; the orphan path has not run yet.
    after_delete = {key: list(value) for key, value in cleanups.items()}
    assert len(after_delete["purge_threads"]) == 1 and len(after_delete["files"]) == 1
    assert after_delete["orphan_threads"] == []

    gate.release.set()  # the agent returns; its answer has nowhere to go
    assert wait_for_workflow(first_wid, 60) == "SUCCESS"
    assert wait_for_workflow(queued_wid, 60) == "SUCCESS"  # dequeued, found nothing, stopped without error

    assert [c["message"] for c in agent.calls] == ["[sender: Ana Pérez]\nturn in flight"]
    assert server.replies == []  # no answer was sent for either event
    assert [r for r in server.requests if r.body.get("type") == "message"] == []
    # Nothing is retried: both workflows are final, each ran once, and no other workflow appeared.
    workflows = workflow_rows(f"input-channel-event-{flow.channel_id}-")
    assert {w["workflow_uuid"] for w in workflows} == {first_wid, queued_wid}
    # DBOS counts the single start of each workflow as one attempt: no recovery, no retry.
    assert [(w["status"], w["recovery_attempts"]) for w in workflows] == [("SUCCESS", RECOVERY_ATTEMPTS)] * 2
    assert len(agent.calls) == 1 and not _event_exists(first) and not _event_exists(queued)
    # The turn in flight found its channel gone and removed its own checkpoint (a distinct, later entry).
    wait_until(lambda: cleanups["orphan_threads"], 30, "the orphan path cleaned up")
    assert cleanups["orphan_threads"] == [(flow.ids["agent"], cleanups["purge_threads"][0][1])]
    assert cleanups["purge_threads"] == after_delete["purge_threads"]  # the purge did not run again
