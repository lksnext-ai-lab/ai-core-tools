"""ToolPolicyError is treated like ServiceRetiredError on every agent-execution channel (no 500, no re-log)."""
import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from main import app as main_app
from routers.public.v1 import chat as chat_module
from routers.public.v1 import openai as openai_module
from tests.unit.routers.test_public_chat_router import _mock_execution_service as _chat_exec
from tests.unit.routers.test_public_chat_router import _mock_process_files, _patch_auth as _chat_auth
from tests.unit.routers.test_public_openai_router import (
    _mock_agent_service,
    _mock_app,
    _mock_execution_service as _openai_exec,
    _patch_auth as _openai_auth,
)
from routers.public.v1.schemas_openai import OpenAIChatCompletionRequest, OpenAIMessage
from utils.tool_policy_errors import ToolPolicyError

pytestmark = pytest.mark.unit

BACKEND = Path(__file__).resolve().parents[3] / "backend"
# Agent-execution handlers (file upload / media endpoints build no agent, so they keep ServiceRetiredError only).
EXECUTION_HANDLERS = {
    "routers/internal/agents.py": ["chat_with_agent", "chat_with_agent_stream"],
    "routers/internal/marketplace.py": ["marketplace_chat", "marketplace_chat_stream"],
    "routers/public/v1/chat.py": ["call_agent", "call_agent_stream"],
    "routers/internal/platform_chatbot.py": None,  # every handler is a chat turn
}


def _client_raising(exc: Exception) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(ToolPolicyError, main_app.exception_handlers[ToolPolicyError])

    @app.post("/internal/apps/1/agents/2/chat")
    async def chat():
        raise exc

    return TestClient(app, raise_server_exceptions=False)


def test_playground_json_409_with_error_code():
    resp = _client_raising(ToolPolicyError(agent_id=2, reason="invalid_config")).post("/internal/apps/1/agents/2/chat")
    assert resp.status_code == 409
    assert resp.json()["error_code"] == "TOOL_POLICY_INVALID"
    assert "agent" not in resp.json()["detail"].lower().replace("this agent's", "")


def test_playground_json_503_with_retry_after():
    resp = _client_raising(ToolPolicyError(agent_id=2, reason="mint_failed")).post("/internal/apps/1/agents/2/chat")
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "30"
    assert resp.json()["error_code"] == "TOOL_POLICY_UNAVAILABLE"


@pytest.mark.parametrize("path", list(EXECUTION_HANDLERS))
def test_execution_handlers_pass_tool_policy_error_through(path):
    tree = ast.parse((BACKEND / path).read_text())
    wanted = EXECUTION_HANDLERS[path]
    checked = 0
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)) or (wanted and fn.name not in wanted):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.ExceptHandler) and node.type is not None:
                names = {n.id for n in ast.walk(node.type) if isinstance(n, ast.Name)}
                if "ServiceRetiredError" in names:
                    assert "ToolPolicyError" in names, f"{path}:{node.lineno}"
                    checked += 1
    assert checked >= 1


@pytest.mark.asyncio
async def test_public_chat_propagates_tool_policy_error_unchanged(mocker):
    _chat_auth(mocker)
    _mock_process_files(mocker)
    error = ToolPolicyError(agent_id=1, reason="invalid_config")
    svc = _chat_exec(mocker)
    svc.execute_agent_chat_with_file_refs = AsyncMock(side_effect=error)

    with pytest.raises(ToolPolicyError) as exc_info:
        await chat_module.call_agent(
            response=Response(), app_id=1, agent_id=1, message="hi", files=[],
            file_references=None, search_params=None, conversation_id=None, api_key="key", db=MagicMock(),
        )
    assert exc_info.value is error


@pytest.mark.asyncio
async def test_openai_compatible_propagates_tool_policy_error_to_global_handler(mocker):
    _openai_auth(mocker)
    _mock_app(mocker)
    _mock_agent_service(mocker)
    error = ToolPolicyError(agent_id=1, reason="engine_unavailable")
    svc = _openai_exec(mocker)
    svc.execute_agent_chat_with_file_refs = AsyncMock(side_effect=error)
    req = OpenAIChatCompletionRequest(
        model="1", messages=[OpenAIMessage(role="user", content="Hello")], temperature=None, max_tokens=None,
    )

    with pytest.raises(ToolPolicyError) as exc_info:
        await openai_module.chat_completions(response=Response(), app_id="1", request=req, api_key="key", db=MagicMock())
    assert exc_info.value is error
