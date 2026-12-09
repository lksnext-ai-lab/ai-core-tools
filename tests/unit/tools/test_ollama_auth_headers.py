"""Auth headers for Ollama-protocol endpoints (runtime LLM, embeddings, listing).

Ollama servers without auth are configured with no API key. Sending
``Authorization: Bearer `` (empty), ``Bearer None`` or the import placeholder
``Bearer CHANGE_ME`` either makes httpx reject the header or leaks a bogus
token to the server, so every "no key" variant must produce no header.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

from core.export_constants import PLACEHOLDER_API_KEY
from tools.aiServiceTools import build_ollama_auth_headers
from utils.secret_utils import mask_api_key

_HOST = "http://ollama.internal:11434"


class TestBuildOllamaAuthHeaders:
    @pytest.mark.parametrize(
        "api_key",
        ["", None, "   ", PLACEHOLDER_API_KEY, mask_api_key("tok-1234567890")],
    )
    def test_no_key_variants_send_no_authorization(self, api_key):
        assert build_ollama_auth_headers(api_key, _HOST) == {}

    def test_real_key_sends_bearer(self):
        assert build_ollama_auth_headers("tok", _HOST) == {"Authorization": "Bearer tok"}

    def test_key_is_stripped(self):
        assert build_ollama_auth_headers("  tok\n", _HOST) == {"Authorization": "Bearer tok"}

    def test_basic_auth_in_url_wins_over_key(self):
        expected = "Basic " + base64.b64encode(b"u:p").decode()
        assert build_ollama_auth_headers("tok", "http://u:p@host:11434") == {
            "Authorization": expected
        }

    def test_basic_auth_in_url_without_key(self):
        expected = "Basic " + base64.b64encode(b"u:p").decode()
        assert build_ollama_auth_headers("", "http://u:p@host:11434") == {
            "Authorization": expected
        }


class _RecordingOllamaEmbeddings:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def _embedding_service(api_key, endpoint: str = _HOST) -> SimpleNamespace:
    return SimpleNamespace(api_key=api_key, endpoint=endpoint)


class TestBuildOllamaEmbeddings:
    @pytest.mark.parametrize("api_key", ["", None, PLACEHOLDER_API_KEY])
    def test_without_key_sends_no_authorization(self, monkeypatch, api_key):
        import tools.embeddingTools as embedding_tools

        monkeypatch.setattr(embedding_tools, "OllamaEmbeddings", _RecordingOllamaEmbeddings)

        client = embedding_tools._build_ollama_embeddings(
            _embedding_service(api_key), "qwen3-embedding:4b"
        )

        headers = client.kwargs["client_kwargs"].get("headers") or {}
        assert "Authorization" not in headers
        assert client.kwargs["model"] == "qwen3-embedding:4b"
        assert client.kwargs["base_url"] == _HOST

    def test_with_key_sends_bearer(self, monkeypatch):
        import tools.embeddingTools as embedding_tools

        monkeypatch.setattr(embedding_tools, "OllamaEmbeddings", _RecordingOllamaEmbeddings)

        client = embedding_tools._build_ollama_embeddings(
            _embedding_service("tok"), "qwen3-embedding:4b"
        )

        assert client.kwargs["client_kwargs"]["headers"] == {"Authorization": "Bearer tok"}


class TestBuildCustomLLM:
    @pytest.mark.parametrize("api_key", ["", None, PLACEHOLDER_API_KEY])
    def test_without_key_sends_no_authorization(self, monkeypatch, api_key):
        import tools.aiServiceTools as ai_service_tools

        captured: dict = {}

        def _fake_chat_ollama(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(**kwargs)

        monkeypatch.setattr(ai_service_tools, "ChatOllama", _fake_chat_ollama)

        ai_service_tools._build_custom_llm(
            SimpleNamespace(description="inkling-2-mini:latest", api_key=api_key, endpoint=_HOST),
            temperature=0,
        )

        assert "headers" not in captured["client_kwargs"]
