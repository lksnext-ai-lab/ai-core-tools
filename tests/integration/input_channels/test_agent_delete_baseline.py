"""Baseline: deleting an agent removes its user and scheduled-task conversations and their threads."""

from models.conversation import Conversation, ConversationSource
from models.scheduled_task import ScheduledTask
from services import conversation_service as conversation_module
from services.agent_service import AgentService
from services.conversation_service import ConversationService

from tests.factories import AgentFactory, configure_factories


def test_delete_agent_removes_conversations_and_requests_thread_cleanup(
    db, fake_app, fake_user, fake_ai_service, monkeypatch, tmp_path
):
    configure_factories(db)
    # File storage cleanup (delete_agent_storage) writes under TMP_BASE_FOLDER: keep it off the real data dir.
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    agent = AgentFactory(app=fake_app, ai_service=fake_ai_service, name="to-delete")
    agent_id = agent.agent_id
    task = ScheduledTask(
        name="t", agent_id=agent_id, app_id=fake_app.app_id, created_by=fake_user.user_id,
        orchestrator_schedule_name="sched-agent-delete-baseline", cron_expression="*/5 * * * *",
        input={"message": "hi"},
    )
    db.add(task)
    db.flush()
    user_conv = ConversationService.create_conversation(db, agent_id, {"user_id": fake_user.user_id})
    task_conv = ConversationService.create_conversation(
        db, agent_id, {"user_id": f"scheduled_task_{task.id}"},
        source=ConversationSource.SCHEDULED_TASK, scheduled_task_id=task.id,
    )
    expected = {(agent_id, user_conv.session_id), (agent_id, task_conv.session_id)}
    ids = [user_conv.conversation_id, task_conv.conversation_id]

    received = []
    monkeypatch.setattr(
        conversation_module.ConversationService, "delete_thread_histories_in_background",
        staticmethod(lambda threads: received.extend(threads)),
    )

    assert AgentService().delete_agent(db, agent_id) is True

    assert db.query(Conversation).filter(Conversation.conversation_id.in_(ids)).count() == 0
    # Contract: the union of threads reported across every call covers exactly these two. The number of
    # calls is not pinned (the scheduled-task purge and the agent purge each report their own today).
    assert set(received) == expected
