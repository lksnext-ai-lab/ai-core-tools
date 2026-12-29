"""Agent result -> reply parts (AC-21) and the system messages of every FR-9 case in en/es/eu (AC-22)."""

import re

import pytest
from services.input_channels import system_messages as sm
from services.input_channels.reply_builder import build_reply_parts, system_part
from services.input_channels.system_messages import SystemMessageKey as K

LANGS = ["en", "es", "eu"]


def _build(
    result, language="en", *, max_chars=200, max_messages=3, attachments_ignored=False
):
    return build_reply_parts(
        result,
        language=language,
        correlation_id="abc123",
        max_chars=max_chars,
        max_messages=max_messages,
        attachments_ignored=attachments_ignored,
    )


def test_plain_text_is_one_part():
    assert _build({"response": "hello"}) == ["hello"]


def test_long_text_is_split_in_order_and_truncated_with_the_note():
    text = " ".join(f"word{i:03d}" for i in range(400))
    parts = _build({"response": text}, max_chars=200, max_messages=3)
    assert len(parts) == 3 and all(len(p) <= 200 for p in parts)
    assert parts[0].startswith("word000")
    assert sm.render(K.TRUNCATED_NOTE, "en") in parts[-1]


@pytest.mark.parametrize("lang", LANGS)
def test_files_note_in_the_channel_language(lang):
    parts = _build({"response": "done", "files_data": [{"file_id": "1"}]}, lang)
    assert parts[-1].endswith(sm.render(K.FILES_NOT_SENT_NOTE, lang))


def test_file_markers_never_reach_the_reply_and_imply_the_files_note():
    text = (
        "see ![chart](file://data/out/chart.png) and [📎 r.pdf](file://data/out/r.pdf)"
    )
    (part,) = _build({"response": text})
    assert "file://" not in part and "chart.png" not in part and "r.pdf" not in part
    assert sm.render(K.FILES_NOT_SENT_NOTE, "en") in part


@pytest.mark.parametrize("lang", LANGS)
def test_attachments_ignored_note(lang):
    (part,) = _build({"response": "ok"}, lang, attachments_ignored=True)
    assert sm.render(K.ATTACHMENTS_IGNORED_NOTE, lang) in part


def test_output_parser_dict_is_a_json_block():
    (part,) = _build({"response": {"a": 1, "b": "x"}})
    assert part.startswith("```json\n") and part.endswith("\n```")


def test_markdown_links_and_html_are_neutralised():
    (part,) = _build({"response": "[click](http://evil.example/x) <img src=x>"})
    assert "](" not in part and "<img" not in part


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize(
    "result",
    [
        None,
        {},
        {"response": ""},
        {"response": "  \n"},
        {"response": {}},
        {"response": None},
    ],
)
def test_empty_answer_is_the_no_response_message(result, lang):
    assert _build(result, lang) == [sm.render(K.NO_RESPONSE, lang)]


# AC-22: every FR-9 case, in each language, with no internals.
_FR9_CASES = [
    K.AGENT_ERROR,
    K.SERVICE_RETIRED,
    K.STEP_LIMIT,
    K.APPROVAL_REQUIRED,
    K.QUOTA_EXCEEDED,
    K.ATTACHMENTS_ONLY,
    K.ATTACHMENTS_IGNORED_NOTE,
    K.EMPTY_MESSAGE,
    K.BUSY,
    K.RATE_LIMITED,
    K.FILES_NOT_SENT_NOTE,
    K.TRUNCATED_NOTE,
]


@pytest.mark.parametrize("key", _FR9_CASES)
@pytest.mark.parametrize("lang", LANGS)
def test_fr9_message_is_localised_and_has_no_internals(key, lang):
    (text,) = system_part(key, lang, "corr-1234")
    assert text == sm.render(key, lang, correlation_id="corr-1234")
    for banned in (
        "Traceback",
        "Exception",
        "http",
        "{",
        "}",
        "langgraph",
        "Recursion",
        "HTTPException",
    ):
        assert banned not in text
    assert not re.search(r"\b\w+(Error|Exception)\b", text)
    if key is K.AGENT_ERROR:
        assert "corr-1234" in text
    if lang != "en":
        assert text != sm.render(key, "en", correlation_id="corr-1234")


def test_markers_rebuilt_from_files_data_are_removed_even_with_brackets_and_newlines_in_the_name():
    name = "we]ird\nname (1).png"
    files = [{"file_id": "abc-123", "filename": name, "file_type": "image/png"}]
    text = f"here\n\n![{name}](file://abc-123)\n\n[\U0001f4ce {name}](file://abc-123)"
    (part,) = _build({"response": text, "files_data": files})
    assert "file://" not in part and "abc-123" not in part and "we]ird" not in part
    assert sm.render(K.FILES_NOT_SENT_NOTE, "en") in part


def test_a_leftover_file_url_is_removed_before_sanitising():
    (part,) = _build(
        {"response": "broken ![x](file://data/o/x.png and file://other/secret.txt end"}
    )
    assert "file://" not in part and "secret.txt" not in part
