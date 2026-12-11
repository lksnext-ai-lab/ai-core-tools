"""End to end: who said it, and which conversation it lands in (AC-39, AC-40, AC-17).

Real ``main.app`` webhook, PostgreSQL and DBOS; the agent is the recording double of ``turn_support`` (it replaces
``AgentExecutionService.execute_agent_chat_with_file_refs`` and records its arguments). Unit coverage of the prefix
itself lives in ``tests/unit/input_channels/test_attribution.py``; this file proves it on the full path.
"""

from __future__ import annotations

import pytest
from services.input_channels.identity import channel_storage_user_id

from tests.integration.input_channels.dbos_flow_support import wait_terminal
from tests.integration.input_channels.e2e_support import (
    CHANNEL,
    GROUP,
    PERSONAL,
    activity,
    conversations_of,
    dump,
    send,
)

pytestmark = pytest.mark.integration

NAME = "Ana Pérez"
THREAD_A = "19:channelid@thread.tacv2;messageid=1700000000001"
THREAD_B = "19:channelid@thread.tacv2;messageid=1700000000002"


def _turn(flow, text: str, **kwargs) -> int:
    event_id = send(flow, activity(flow, text, **kwargs))
    assert wait_terminal(flow, event_id) == "replied"
    return event_id


@pytest.mark.parametrize(
    ("kind", "conversation"),
    [(GROUP, "19:groupchat@thread.v2"), (CHANNEL, THREAD_A)],
)
def test_ac39_a_shared_conversation_message_reaches_the_agent_with_the_sender_prefix(
    flow, agent, server, kind, conversation
):
    _turn(flow, "hola", kind=kind, conversation=conversation, name=NAME)
    (call,) = agent.calls
    assert call["message"] == f"[sender: {NAME}]\nhola"


def test_ac39_a_personal_message_reaches_the_agent_bare_and_the_name_is_not_used(
    flow, agent, server
):
    _turn(flow, "hola", kind=PERSONAL, name=NAME)
    (call,) = agent.calls
    assert call["message"] == "hola"
    # Nothing the agent receives carries the visible name (identity context included).
    assert "Ana" not in dump({k: v for k, v in call.items() if k != "db"})
    assert server.replies == ["agent answer"]


def test_ac40_two_users_in_the_same_group_share_one_conversation_each_marked_with_its_own_name(
    flow, agent, server
):
    group = "19:shared-group@thread.v2"
    _turn(flow, "first", kind=GROUP, conversation=group, name="Ana Pérez", aad="aad-ana", sender_id="29:ana")
    _turn(flow, "second", kind=GROUP, conversation=group, name="Beto Ruiz", aad="aad-beto", sender_id="29:beto")
    assert [c["message"] for c in agent.calls] == [
        "[sender: Ana Pérez]\nfirst",
        "[sender: Beto Ruiz]\nsecond",
    ]
    assert agent.calls[0]["conversation_id"] == agent.calls[1]["conversation_id"]
    assert len(conversations_of(flow.channel_id)) == 1


def test_ac17_two_users_in_personal_chats_get_two_conversations(flow, agent, server):
    _turn(flow, "mine", kind=PERSONAL, conversation="a:personal-ana", aad="aad-ana", sender_id="29:ana")
    _turn(flow, "mine", kind=PERSONAL, conversation="a:personal-beto", aad="aad-beto", sender_id="29:beto")
    first, second = (c["conversation_id"] for c in agent.calls)
    assert first != second
    assert {c.conversation_id for c in conversations_of(flow.channel_id)} == {first, second}


def test_ac17_two_threads_of_the_same_channel_are_two_conversations_and_a_thread_keeps_its_own(
    flow, agent, server
):
    _turn(flow, "in a", kind=CHANNEL, conversation=THREAD_A)
    _turn(flow, "in b", kind=CHANNEL, conversation=THREAD_B)
    _turn(flow, "in a again", kind=CHANNEL, conversation=THREAD_A)
    a1, b, a2 = (c["conversation_id"] for c in agent.calls)
    assert a1 != b and a1 == a2
    assert len(conversations_of(flow.channel_id)) == 2


def test_the_user_context_of_a_channel_turn_is_the_channel_and_never_the_person(
    flow, agent, server
):
    """Whoever writes, the agent runs as the channel (no user id, no person): scoping rests on ``conversation_id``."""
    _turn(flow, "hola", kind=GROUP, conversation="19:ctx@thread.v2", name=NAME, aad="aad-ctx")
    (call,) = agent.calls
    ctx = call["user_context"]
    assert ctx["caller_type_override"] == "INPUT_CHANNEL"
    assert ctx["input_channel_id"] == flow.channel_id
    assert ctx["user_id"] == channel_storage_user_id(flow.channel_id)  # the synthetic channel owner
    assert ctx["billing_user_id"] == flow.ids["user"]  # the channel's creator pays
    blob = dump(ctx)
    assert NAME not in blob and "aad-ctx" not in blob and "29:sender" not in blob
