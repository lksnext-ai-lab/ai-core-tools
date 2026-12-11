"""Shared helpers for the input-channels integration tests (reused by step_012 and step_021)."""

from types import SimpleNamespace

import pytest
from lks_idprovider.models.auth import AuthContext
from models.api_key import APIKey
from models.conversation import Conversation
from repositories.internal_chat_repository import InternalChatAgentRepository
from services.conversation_service import ConversationService
from services.internal_chat.chat_service import InternalChatService
from services.internal_chat.errors import ChatResourceNotFoundError
from services.internal_chat.system_prompt import get_internal_chat_system_prompt
from services.marketplace_service import MarketplaceService

from tests.integration.input_channels.dbos_flow_support import flow  # noqa: F401 - DBOS flow fixture (step_019)
from tests.integration.input_channels.runtime_support import short_waits, world  # noqa: F401 - shared fixtures
from tests.integration.input_channels.turn_support import agent, server, sleeps  # noqa: F401 - turn fixtures
from tests.integration.input_channels.webhook_support import hook  # noqa: F401 - shared fixture
from tests.support.dbos_runtime import dbos_runtime  # noqa: F401 - real DBOS fixture (step_019)

FALLBACK_API_KEY = "h" * 64


@pytest.fixture
def app_chat_agent(db, fake_app) -> int:
    """Id of the App's hidden internal chat agent, created by the production creator."""
    return InternalChatAgentRepository.get_or_create(
        db, fake_app.app_id, get_internal_chat_system_prompt()
    )


def _auth_context(user_id: int) -> AuthContext:
    # model_construct skips identity validation: only ``identity.id`` is read, and isinstance() still holds.
    return AuthContext.model_construct(identity=SimpleNamespace(id=str(user_id)))


def find_leaks(
    db,
    conversation: Conversation,
    *,
    app_owner_user_id: int,
    app_chat_agent_id: int,
    api_key: str | None = None,
) -> list[str]:
    """Names of every get/list path through which the conversation is visible (empty = hidden)."""
    assert app_chat_agent_id is not None, (
        "the App's internal chat agent is required (fixture app_chat_agent)"
    )
    cid, agent_id, app_id = (
        conversation.conversation_id,
        conversation.agent_id,
        conversation.agent.app_id,
    )
    if (
        api_key is None
    ):  # prefer a real key of the same App (fixture fake_api_key); constant only as fallback
        row = (
            db.query(APIKey)
            .filter(APIKey.app_id == app_id, APIKey.is_active.is_(True))
            .first()
        )
        api_key = row.key if row else FALLBACK_API_KEY
    owner_ctx = {"user_id": app_owner_user_id}
    contexts = {
        "owner": owner_ctx,
        "owner_str": {"user_id": str(app_owner_user_id)},
        "api_key": {"api_key": api_key, "user_id": "apikey_x"},
        "auth_context": _auth_context(app_owner_user_id),
    }
    leaks: list[str] = []
    get = ConversationService.get_conversation
    list_ = ConversationService.list_conversations

    for name, ctx in contexts.items():
        if get(db, cid, ctx) is not None:
            leaks.append(f"get[{name}]")
        if get(db, cid, ctx, agent_id=agent_id) is not None:
            leaks.append(f"get[{name},agent_id]")
        if get(db, cid, ctx, include_internal_chat=True) is not None:
            leaks.append(f"get[{name},include_internal_chat]")
        for flag in (False, True):
            listed, _ = list_(db, agent_id, ctx, include_internal_chat=flag)
            if cid in {c.conversation_id for c in listed}:
                leaks.append(f"list[{name},include_internal_chat={flag}]")

    if (
        ConversationService.get_marketplace_conversation(db, cid, app_owner_user_id)
        is not None
    ):
        leaks.append("marketplace_get")
    listed, _ = MarketplaceService.get_marketplace_conversations(
        db, app_owner_user_id, limit=1000
    )
    if cid in {item.conversation_id for item in listed}:
        leaks.append("marketplace_list")

    # App Chat surfaces (real service of the owner) and the internal-agent shapes.
    chat = InternalChatService(db, owner_ctx)
    chat_listed, _ = chat.list_conversations(app_id, limit=1000)
    if cid in {c.conversation_id for c in chat_listed}:
        leaks.append("app_chat_list")
    try:
        chat._load_conversation(app_id, cid)
        leaks.append("app_chat_load")
    except ChatResourceNotFoundError:
        pass
    if (
        get(db, cid, owner_ctx, agent_id=app_chat_agent_id, include_internal_chat=True)
        is not None
    ):
        leaks.append("app_chat_get[internal_agent]")
    # Regression guard: listing the internal agent itself must never surface a conversation of another agent.
    listed, _ = list_(db, app_chat_agent_id, owner_ctx, include_internal_chat=True)
    if cid in {c.conversation_id for c in listed}:
        leaks.append("list[internal_agent]")
    return leaks


def assert_conversation_hidden(
    db,
    conversation: Conversation,
    *,
    app_owner_user_id: int,
    app_chat_agent_id: int,
    api_key: str | None = None,
) -> None:
    """Assert that a conversation is invisible to the App owner, API keys, the marketplace and App Chat.

    Fails with the names of the leaking paths. Checked: ``ConversationService.get_conversation`` and
    ``list_conversations`` with dict (int and str user id), API-key and ``AuthContext`` contexts (with the
    ``agent_id`` / ``include_internal_chat`` variants), ``get_marketplace_conversation`` and the marketplace
    list, ``InternalChatService.list_conversations`` / ``_load_conversation``, and the internal-agent get/list.
    ``api_key`` defaults to a real active key of the same App, else a constant.

    Documented exception (positive expectation, asserted last): the server-side context
    ``{"hitl_conversation_id": cid}`` (``_validate_user_access``) returns that one row.

    Not covered (internal paths without a user context): ``playground_media_service.py:275``,
    ``sandbox_session_service.py:312/420/1381``, ``a2a_connection_context_repository.py:123/164``,
    ``ConversationService.release_agent_conversations``, ``get_pending_approval`` and
    ``history_of_conversation`` (the latter two sit behind ``get_conversation`` once the row is loaded).
    """
    leaks = find_leaks(
        db,
        conversation,
        app_owner_user_id=app_owner_user_id,
        app_chat_agent_id=app_chat_agent_id,
        api_key=api_key,
    )
    assert not leaks, (
        f"conversation {conversation.conversation_id} is visible through: {leaks}"
    )
    row = ConversationService.get_conversation(
        db,
        conversation.conversation_id,
        {"hitl_conversation_id": conversation.conversation_id},
    )
    assert row is conversation, (
        "hitl_conversation_id context must resolve exactly its conversation"
    )
