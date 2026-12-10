"""System message catalogue (AC-22, catalogue part)."""

import re

import pytest
from services.input_channels.system_messages import (
    MESSAGES,
    SystemMessageKey,
    render,
)

LANGS = ["en", "es", "eu"]
BANNED = ["{", "}", "Traceback", "Exception", "http", "None", "Error(", "Error:"]


@pytest.mark.parametrize("key", list(SystemMessageKey))
@pytest.mark.parametrize("lang", LANGS)
def test_every_key_in_every_language(key, lang):
    text = render(key, lang, correlation_id="abc123")
    assert text and text == text.strip()
    for word in BANNED:
        assert word not in text
    assert not re.search(r"\b[A-Z][a-z]+(Error|Exception)\b", text)
    assert len(text) < 200


def test_catalogue_is_closed_and_complete():
    assert set(MESSAGES) == set(SystemMessageKey)
    for texts in MESSAGES.values():
        assert set(texts) == set(LANGS)


@pytest.mark.parametrize("lang", LANGS)
def test_agent_error_has_correlation_id(lang):
    assert "ab12cd" in render(
        SystemMessageKey.AGENT_ERROR, lang, correlation_id="ab12cd"
    )


def test_correlation_id_is_sanitised_and_optional():
    text = render(
        SystemMessageKey.AGENT_ERROR, "en", correlation_id="x{}<b>\n" + "9" * 40
    )
    assert "{" not in text and "<" not in text and "\n" not in text
    assert "9" * 17 not in text
    assert render(SystemMessageKey.AGENT_ERROR, "en").endswith("-")


def test_unknown_language_falls_back_to_english():
    assert render(SystemMessageKey.BUSY, "fr") == render(SystemMessageKey.BUSY, "en")


def test_languages_differ():
    for key in SystemMessageKey:
        texts = {render(key, lang, correlation_id="1") for lang in LANGS}
        assert len(texts) == 3, key
