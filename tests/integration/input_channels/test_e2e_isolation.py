"""End to end: a conversation CREATED BY A REAL CHANNEL TURN is invisible to every other surface (FR-5, NFR-3).

The conversation is produced by the real flow (webhook -> DBOS -> turn), not built by hand. It must pass the step_001
helper ``assert_conversation_hidden`` (service level: owner / API key / marketplace / App Chat get and list paths)
and answer 404 by id on the HTTP routes of the playground, the marketplace, App Chat and the public API, with the
same status and body as an id that does not exist (nothing tells "hidden" from "absent"). The service-level paths
for a hand-made channel conversation are covered by ``test_conversation_access.py``; here only the real flow adds.

Not covered: A2A and MCP take no conversation id of their own at the router level (an A2A ``contextId`` resolves
through the A2A link tables, which a channel conversation never has); the unit/service paths above are the gate.
"""

from __future__ import annotations

import uuid

import pytest
from db.database import SessionLocal
from models.agent import Agent
from models.api_key import APIKey
from models.conversation import Conversation, ConversationSource
from repositories.internal_chat_repository import InternalChatAgentRepository
from services.conversation_service import ConversationService
from services.internal_chat.system_prompt import get_internal_chat_system_prompt

from tests.integration.input_channels.conftest import assert_conversation_hidden
from tests.integration.input_channels.dbos_flow_support import wait_terminal
from tests.integration.input_channels.e2e_support import (
    GROUP,
    activity,
    conversations_of,
    owner_headers_of,
    remove_collaborators,
    send,
)

pytestmark = pytest.mark.integration

MISSING = 2_000_000_000


@pytest.fixture
def surfaces(flow):
    """Owner headers and an API key of the channel's App (committed; removed before the App is)."""
    headers = owner_headers_of(flow)
    # The agent keeps memory: the chat, reset and attachment routes only look a conversation up for such agents.
    s = SessionLocal()
    try:
        s.query(Agent).filter(Agent.agent_id == flow.ids["agent"]).update({"has_memory": True})
        s.commit()
    finally:
        s.close()
    key = "e2e" + uuid.uuid4().hex + "0" * 29
    s = SessionLocal()
    try:
        s.add(
            APIKey(
                key=key,
                name="e2e",
                app_id=flow.ids["app"],
                user_id=flow.ids["user"],
                is_active=True,
            )
        )
        s.commit()
    finally:
        s.close()
    yield {"headers": headers, "api_key": key}
    s = SessionLocal()
    try:
        s.query(APIKey).filter(APIKey.app_id == flow.ids["app"]).delete()
        s.query(Conversation).filter(
            Conversation.agent_id == flow.ids["agent"]
        ).delete()
        s.commit()
    finally:
        s.close()
    remove_collaborators(flow.ids["app"])


def _channel_conversation(flow, agent, server) -> int:
    event_id = send(flow, activity(flow, "hola", kind=GROUP, conversation="19:iso@thread.v2"))
    assert wait_terminal(flow, event_id) == "replied"
    (conversation,) = conversations_of(flow.channel_id)
    assert conversation.source == ConversationSource.INPUT_CHANNEL
    assert conversation.user_id is None and conversation.api_key_hash is None
    return conversation.conversation_id


def test_the_conversation_made_by_a_channel_turn_passes_the_hidden_helper(
    flow, agent, server, surfaces, db
):
    cid = _channel_conversation(flow, agent, server)
    conversation = db.get(Conversation, cid)
    app_chat_agent = InternalChatAgentRepository.get_or_create(
        db, flow.ids["app"], get_internal_chat_system_prompt()
    )
    assert_conversation_hidden(
        db,
        conversation,
        app_owner_user_id=flow.ids["user"],
        app_chat_agent_id=app_chat_agent,
        api_key=surfaces["api_key"],
    )


def test_by_id_every_http_surface_answers_404_exactly_as_for_a_missing_id(
    flow, agent, server, surfaces
):
    cid = _channel_conversation(flow, agent, server)
    app, agent_id, client = flow.ids["app"], flow.ids["agent"], flow.client
    owner = surfaces["headers"]
    key = {"X-API-KEY": surfaces["api_key"]}
    form = {"data": {"message": "hola"}}
    routes = [
        ("get", "/internal/conversations/{c}", owner, {}),
        ("get", "/internal/conversations/{c}/history", owner, {}),
        ("patch", "/internal/conversations/{c}", owner, {"json": {"title": "x"}}),
        ("delete", "/internal/conversations/{c}", owner, {}),
        ("get", "/internal/marketplace/conversations/{c}", owner, {}),
        ("get", "/internal/marketplace/conversations/{c}/files", owner, {}),
        ("post", "/internal/marketplace/conversations/{c}/chat", owner, form),
        ("get", f"/internal/apps/{app}/chat/conversations/{{c}}", owner, {}),
        ("get", f"/internal/apps/{app}/chat/conversations/{{c}}/files", owner, {}),
        ("post", f"/internal/apps/{app}/agents/{agent_id}/chat?conversation_id={{c}}", owner, {}),
        ("post", f"/internal/apps/{app}/agents/{agent_id}/reset?conversation_id={{c}}", owner, {}),
        ("get", f"/internal/apps/{app}/agents/{agent_id}/files?conversation_id={{c}}", owner, {}),
        ("get", f"/public/v1/app/{app}/chat/{agent_id}/conversations/{{c}}", key, {}),
        ("delete", f"/public/v1/app/{app}/chat/{agent_id}/conversations/{{c}}", key, {}),
        ("post", f"/public/v1/app/{app}/chat/{agent_id}/call", key, {"data": {"message": "hola", "conversation_id": "{c}"}}),
        ("post", f"/public/v1/app/{app}/chat/{agent_id}/reset", key, {"params": {"conversation_id": "{c}"}}),
        (
            "post",
            f"/public/v1/app/{app}/files/{agent_id}/attach-file",
            key,
            {"files": {"file": ("a.txt", b"x", "text/plain")}, "data": {"conversation_id": "{c}"}},
        ),
    ]

    def fill(value, conversation_id: int):
        if isinstance(value, dict):
            return {k: fill(v, conversation_id) for k, v in value.items()}
        return value.format(c=conversation_id) if isinstance(value, str) else value

    def call(method: str, template: str, headers: dict, extra: dict, conversation_id: int):
        # ``chat`` carries the id in the query for the internal route, which reads it from the form: send both.
        extra = fill(extra, conversation_id)
        if method == "post" and "/agents/" in template and template.split("?")[0].endswith("/chat"):
            extra = {"data": {"message": "hola", "conversation_id": str(conversation_id)}}
        return getattr(client, method)(
            template.format(c=conversation_id), headers=headers, **extra
        )

    for method, template, headers, extra in routes:
        absent = call(method, template, headers, extra, MISSING)
        hidden = call(method, template, headers, extra, cid)
        assert (hidden.status_code, hidden.text) == (absent.status_code, absent.text), template
        assert hidden.status_code != 200, (method, template)  # never a success on a hidden conversation

    # The control: the same caller reaches a conversation of its own through the same playground route.
    s = SessionLocal()
    try:
        own = ConversationService.create_conversation(
            s, agent_id, {"user_id": flow.ids["user"]}
        )
        own_id = own.conversation_id
    finally:
        s.close()
    assert client.get(f"/internal/conversations/{own_id}", headers=owner).status_code == 200
    # ... and the channel conversation is still there for its own channel (nothing was deleted by the 404 DELETEs).
    assert [c.conversation_id for c in conversations_of(flow.channel_id)] == [cid]


def test_no_list_surface_shows_the_channel_conversation(flow, agent, server, surfaces):
    cid = _channel_conversation(flow, agent, server)
    app, agent_id, client = flow.ids["app"], flow.ids["agent"], flow.client
    owner, key = surfaces["headers"], {"X-API-KEY": surfaces["api_key"]}
    s = SessionLocal()
    try:
        own_id = ConversationService.create_conversation(
            s, agent_id, {"user_id": flow.ids["user"]}
        ).conversation_id
    finally:
        s.close()
    control = client.get(f"/internal/conversations?agent_id={agent_id}", headers=owner)
    assert f'"conversation_id":{own_id}' in control.text.replace(" ", ""), "the check can see a listed id"
    listings = [
        (f"/internal/conversations?agent_id={agent_id}", owner),
        ("/internal/marketplace/conversations", owner),
        (f"/internal/apps/{app}/chat/conversations", owner),
        (f"/public/v1/app/{app}/chat/{agent_id}/conversations", key),
    ]
    for path, headers in listings:
        response = client.get(path, headers=headers)
        assert response.status_code == 200, (path, response.status_code)
        assert f'"conversation_id":{cid}' not in response.text.replace(" ", ""), path
        assert f'"id":{cid},' not in response.text.replace(" ", ""), path
