"""The provider-side tools we offer must produce a valid request with the installed LLM clients."""
import json
from types import SimpleNamespace

import httpx
import pytest

from tools.aiServiceTools import create_llm_from_service
from utils.server_tools import server_tool_definitions


class _Captured(BaseException):
    def __init__(self, body):
        self.body = body


def _sent_tools(monkeypatch, provider, model, definition):
    """The `tools` of the request the client would send; nothing leaves the process."""
    def capture(client, request, *args, **kwargs):
        raise _Captured(json.loads(request.content))

    monkeypatch.setattr(httpx.Client, "send", capture)
    service = SimpleNamespace(provider=provider, description=model, api_key="test-key", endpoint=None)
    llm = create_llm_from_service(service, 0.5)
    with pytest.raises(_Captured) as captured:
        llm.bind_tools([definition]).invoke("hi")
    return captured.value.body["tools"]


@pytest.mark.parametrize(
    "provider, model, name, expected",
    [
        ("OpenAI", "gpt-5", "web_search", {"type": "web_search"}),
        ("OpenAI", "gpt-5", "image_generation", {"type": "image_generation"}),
        ("Anthropic", "claude-sonnet-4-5", "web_search", {"type": "web_search_20250305", "name": "web_search"}),
    ],
)
def test_offered_tool_reaches_the_provider(monkeypatch, provider, model, name, expected):
    definition = server_tool_definitions(provider, None)[name]

    assert _sent_tools(monkeypatch, provider, model, definition) == [expected]


@pytest.mark.parametrize(
    "provider, endpoint",
    [
        ("OpenAI", "https://gateway.example/v1"),
        ("Azure", "https://example.services.ai.azure.com/models"),
        ("Google", None),
        ("MistralAI", None),
        (None, None),
    ],
)
def test_no_tools_where_they_would_fail(provider, endpoint):
    assert server_tool_definitions(provider, endpoint) == {}


@pytest.mark.parametrize("name", ["code_interpreter", "file_search"])
def test_withdrawn_tools_are_not_offered(name):
    for provider in ("OpenAI", "Anthropic"):
        assert name not in server_tool_definitions(provider, None)


@pytest.mark.parametrize(
    "blocks, expected",
    [
        ([{"type": "text", "text": "Sales rose "}, {"type": "text", "text": "12%"}, {"type": "text", "text": "."}],
         "Sales rose 12%."),
        ([{"type": "text", "text": "Done."}, {"type": "image_generation_call", "id": "ig_1", "result": ""}],
         "Done. [Image generated]"),
    ],
)
def test_answer_split_in_text_blocks_is_joined_as_written(blocks, expected):
    from services.agent_execution_service import AgentExecutionService

    assert AgentExecutionService._extract_content_blocks(AgentExecutionService.__new__(AgentExecutionService), blocks) == expected
