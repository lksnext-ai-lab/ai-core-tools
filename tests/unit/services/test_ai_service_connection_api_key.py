"""API-key requirement of ``AIServiceService.test_connection_with_config``.

The ``Custom`` provider is Ollama (ChatOllama) and the wizard marks its API
key as optional, so a keyless server must reach the LLM call. Every other
provider still needs a key before the test runs.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.export_constants import PLACEHOLDER_API_KEY
from services.ai_service_service import AIServiceService

_API_KEY_REQUIRED = "API key is required"


def _config(provider: str, api_key: str | None) -> dict:
    return {
        "provider": provider,
        "description": "inkling-2-mini:latest",
        "api_key": api_key,
        "endpoint": "http://ollama.internal:11434",
    }


class TestCustomProviderWithoutApiKey:
    @pytest.mark.parametrize("api_key", ["", None, PLACEHOLDER_API_KEY])
    def test_reaches_the_llm_and_succeeds(self, api_key):
        llm = MagicMock()
        llm.invoke.return_value = SimpleNamespace(content="hi")

        with patch(
            "services.ai_service_service.create_llm_from_service", return_value=llm
        ) as build:
            result = AIServiceService.test_connection_with_config(_config("Custom", api_key))

        assert result["status"] == "success", result
        build.assert_called_once()
        llm.invoke.assert_called_once()


class TestOtherProvidersStillRequireApiKey:
    @pytest.mark.parametrize("api_key", ["", None, PLACEHOLDER_API_KEY])
    def test_openai_without_key_is_rejected_before_building(self, api_key):
        with patch("services.ai_service_service.create_llm_from_service") as build:
            result = AIServiceService.test_connection_with_config(_config("OpenAI", api_key))

        assert result["status"] == "error"
        assert _API_KEY_REQUIRED in result["message"]
        build.assert_not_called()
