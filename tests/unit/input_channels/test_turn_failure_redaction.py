"""Input channel turn failures are logged with class names only (step_018)."""

from models.hitl_approval import ApprovalChannel
from services.agent_execution_service import _redacts_turn_failure


def test_channel_and_chat_turns_are_redacted_others_are_not():
    assert _redacts_turn_failure(None, ApprovalChannel.INPUT_CHANNEL) is True
    assert _redacts_turn_failure(object(), ApprovalChannel.INTERNAL_CHAT) is True
    assert _redacts_turn_failure(None, ApprovalChannel.PUBLIC_API) is False
    assert _redacts_turn_failure(None, ApprovalChannel.SCHEDULED) is False
