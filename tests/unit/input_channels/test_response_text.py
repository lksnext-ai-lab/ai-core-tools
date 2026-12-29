"""Agent result -> text and message splitting (AC-21, pure level)."""

import json
import re

import pytest
from services.input_channels.response_text import (
    ResponseText,
    response_to_text,
    sanitize_reply_markdown,
    split_reply,
)


def test_str_as_is():
    assert response_to_text("hola") == ResponseText("hola", False, False)


@pytest.mark.parametrize("value", [None, "", "  \n", {}, []])
def test_empty(value):
    res = response_to_text(value)
    assert res.empty and res.text == ""


def test_dict_to_json_block():
    res = response_to_text({"a": "ñ", "b": [1]})
    assert res.text.startswith("```json\n") and res.text.endswith("\n```")
    assert json.loads(res.text[8:-4]) == {"a": "ñ", "b": [1]}
    assert "ñ" in res.text and not res.empty


def test_list_to_json_block():
    res = response_to_text([{"x": 1}])
    assert res.text.startswith("```json\n")
    assert json.loads(res.text[8:-4]) == [{"x": 1}]


def test_had_files():
    assert response_to_text("a", files=["f.txt"]).had_files
    assert not response_to_text("a", files=[]).had_files
    assert response_to_text("", files=["f"]).empty


def test_short_text_single_message():
    assert split_reply("hola", 100, 3) == ["hola"]


def test_empty_text_no_notes():
    assert split_reply("", 100, 3) == []


def test_paragraph_cut_and_order():
    text = "aaaa aaaa\n\nbbbb bbbb\n\ncccc cccc"
    parts = split_reply(text, 24, 5)
    assert parts == ["aaaa aaaa\n\nbbbb bbbb", "cccc cccc"]
    assert split_reply("aaaa aaaa\n\nbbbb bbbb", 16, 5) == ["aaaa aaaa", "bbbb bbbb"]


def test_line_cut():
    parts = split_reply("aaaa aaaa\nbbbb bbbb\ncccc cccc", 20, 5)
    assert parts == ["aaaa aaaa\nbbbb bbbb", "cccc cccc"]


def test_space_cut_then_hard_cut():
    assert split_reply("aaaa bbbb cccc dddd", 16, 5) == ["aaaa bbbb cccc", "dddd"]
    parts = split_reply("x" * 40, 16, 5)
    assert all(len(p) <= 16 for p in parts) and "".join(parts) == "x" * 40


def test_all_messages_within_limit_and_in_order():
    words = [f"w{i:03d}" for i in range(200)]
    parts = split_reply(" ".join(words), 50, 100)
    assert all(len(p) <= 50 for p in parts)
    assert " ".join(parts).split() == words


def test_code_block_closed_and_reopened():
    code = "\n".join(f"line{i:02d} = {i}" for i in range(30))
    text = f"```python\n{code}\n```"
    parts = split_reply(text, 80, 20)
    assert len(parts) > 1
    for part in parts:
        assert len(part) <= 80
        assert part.count("```") % 2 == 0
    assert parts[1].startswith("```python\n")
    rejoined = "\n".join(
        p.removeprefix("```python\n").removesuffix("\n```") for p in parts
    )
    assert rejoined.replace("\n\n", "\n").count("line") == 30


def test_max_messages_with_truncation_note():
    text = " ".join(["palabra"] * 100)
    parts = split_reply(text, 40, 2, truncated_note="NOTA-TRUNC")
    assert len(parts) == 2
    assert all(len(p) <= 40 for p in parts)
    assert parts[-1].endswith("NOTA-TRUNC")


def test_notes_at_end_of_last_message_within_limit():
    parts = split_reply("hola mundo", 100, 3, ["nota 1", "nota 2"])
    assert parts == ["hola mundo\n\nnota 1\n\nnota 2"]


def test_notes_overflow_into_own_message():
    parts = split_reply("a" * 30, 30, 3, ["nota larga de ficheros"])
    assert parts[0] == "a" * 30
    assert parts[1] == "nota larga de ficheros"


def test_notes_count_against_cap_when_full():
    text = " ".join(["palabra"] * 100)
    parts = split_reply(text, 40, 2, ["NOTA-F"], truncated_note="NOTA-T")
    assert len(parts) == 2 and all(len(p) <= 40 for p in parts)
    assert "NOTA-F" in parts[-1] and "NOTA-T" in parts[-1]


def test_notes_only():
    assert split_reply("", 100, 3, ["nota"]) == ["nota"]


def test_notes_after_open_code_block_close_it():
    parts = split_reply("```\ncode", 100, 3, ["nota"])
    assert parts == ["```\ncode\n```\n\nnota"]


def test_invalid_args():
    with pytest.raises(ValueError):
        split_reply("x", 5, 1)
    with pytest.raises(ValueError):
        split_reply("x", 100, 0)


def test_repr_hides_text():
    assert "secreto" not in repr(response_to_text("secreto"))


# --- sanitize_reply_markdown -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[Click here](https://evil.com)", "Click here (https://evil.com)"),
        ('[bank](https://evil.com "title")', "bank (https://evil.com)"),
        ("[https://a.com](https://a.com)", "https://a.com"),
        ("[https://good.com](https://evil.com)", "https://good.com (https://evil.com)"),
        (
            "![logo](https://x.com/a.png?q=secret)",
            "logo (https://x.com/a.png?q=secret)",
        ),
        ("![](https://x.com/p.png)", "(https://x.com/p.png)"),
        (
            "[a [nested] b](https://x.com/p_(1))",
            "a \\[nested\\] b (https://x.com/p_(1))",
        ),
        ("[`code`](https://x.com)", "`code` (https://x.com)"),
        ("[ref link][r]\n\n[r]: https://x.com 'T'", "ref link (https://x.com)\n\n"),
        ("![pic][r]\n[r]: https://x.com/i.png", "pic (https://x.com/i.png)\n"),
        ("<img src=x onerror=1>", "&lt;img src=x onerror=1>"),
        ("<at>everyone</at>", "&lt;at>everyone&lt;/at>"),
        ("<https://x.com>", "https://x.com"),
        ("see https://x.com and [1]", "see https://x.com and \\[1\\]"),
        ("a < b and 3<4", "a < b and 3<4"),
        ("[unknown][nope]", "\\[unknown\\]\\[nope\\]"),
    ],
)
def test_sanitize_reply_markdown(raw, expected):
    assert sanitize_reply_markdown(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "```\n[a](https://x.com) <img src=x>\n```",
        "~~~md\n![i](https://x.com/i.png)\n~~~",
        "`[a](https://x.com)` and `<b>`",
        "``[a](b) ` x``",
        "intro\n````\n```\n[a](b)\n````\nafter",
    ],
)
def test_code_is_untouched(raw):
    assert sanitize_reply_markdown(raw) == raw


def test_text_around_code_is_still_sanitised():
    out = sanitize_reply_markdown(
        "[a](https://x.com)\n```\n[b](https://y.com)\n```\n[c](https://z.com)"
    )
    assert out == "a (https://x.com)\n```\n[b](https://y.com)\n```\nc (https://z.com)"


def test_private_use_placeholder_chars_are_not_exploitable():
    assert "\ue000" not in sanitize_reply_markdown("`x` \ue0000\ue001 y")


# --- fences and edge cases --------------------------------------------------------------------


def test_never_blank_messages():
    parts = split_reply(" \n\n\n\n" + "x" * 40, 18, 3)
    assert parts and all(p.strip() for p in parts)
    assert split_reply("   \n\n  ", 20, 3) == []
    assert all(p.strip() for p in split_reply(" " * 100 + "abc", 16, 10))


def test_tilde_fence_closed_and_reopened():
    text = "~~~py\n" + "\n".join(f"v{i:02d} = 1" for i in range(20)) + "\n~~~"
    parts = split_reply(text, 50, 20)
    assert len(parts) > 2
    for part in parts:
        assert len(part) <= 50
        assert part.startswith("~~~py\n") and part.endswith("\n~~~")


def test_four_backtick_fence_uses_same_length():
    text = "````md\n" + "\n".join(f"line {i:02d}" for i in range(20)) + "\n````"
    parts = split_reply(text, 50, 20)
    assert len(parts) > 2
    for part in parts:
        assert len(part) <= 50 and part.startswith("````md\n")
        assert part.endswith("\n````")


def test_info_string_fence_inside_open_block_does_not_close_it():
    text = "```\n" + "aaa\n```py\nbbb\n" * 8 + "```"
    parts = split_reply(text, 40, 20)
    assert all(p.startswith("```\n") and p.endswith("\n```") for p in parts)


def test_indented_four_spaces_is_not_a_fence():
    text = "    ```\n" + " ".join(["palabra"] * 30)
    parts = split_reply(text, 40, 20)
    assert not any(p.endswith("```") and p.count("```") > 1 for p in parts[1:])
    assert all(len(p) <= 40 for p in parts)
    assert not any(p.startswith("```") for p in parts)


def test_longer_closer_and_matching_char_close_the_fence():
    text = "```\ncode\n`````\n" + "tail " * 20
    parts = split_reply(text, 40, 20)
    assert all(len(p) <= 40 for p in parts)
    assert not any(p.startswith("```") for p in parts[1:])


def test_notes_never_sliced_mid_note():
    notes = ["primera nota", "segunda nota larguisima que no cabe"]
    parts = split_reply("", 20, 3, notes, truncated_note="TRUNC")
    assert parts == ["primera nota"]
    assert all(len(p) <= 20 for p in parts)
    only = split_reply("a" * 20, 20, 2, ["x" * 30, "ok"], truncated_note="TR")
    assert only[0] == "a" * 20 and only[1] in {"ok\n\nTR", "ok", "TR"}


def test_emoji_counted_as_code_points():
    parts = split_reply("\N{GRINNING FACE}" * 100, 20, 10)
    assert all(len(p) <= 20 for p in parts)
    assert "".join(parts) == "\N{GRINNING FACE}" * 100 or len(parts) == 10


def test_pathological_inputs_are_fast():
    import time

    start = time.monotonic()
    a = split_reply("x" * 10_000, 16, 3, ["nota"], truncated_note="T")
    b = split_reply("\n" * 10_000 + "fin", 16, 3)
    c = split_reply("```\n" + "\n" * 10_000, 16, 3)
    d = split_reply("a " * 5_000, 30, 4)
    assert time.monotonic() - start < 2.0
    for parts in (a, b, c, d):
        assert parts and all(p.strip() and len(p) <= 16 or len(p) <= 30 for p in parts)


def test_property_invariants():
    import random

    rng = random.Random(1234)
    alphabet = [
        "a",
        " ",
        "\n",
        "\n\n",
        "```",
        "```py\n",
        "~~~\n",
        "word",
        "x" * 30,
        "\N{GRINNING FACE}",
    ]
    keep = set("awordx\N{GRINNING FACE}")
    plain = [a for a in alphabet if "`" not in a and "~" not in a]
    for n in range(2000):
        # Odd rounds use no fences, where the order of the content can be checked exactly (reopened
        # fences re-emit their info string, which would add content).
        source = alphabet if n % 2 == 0 else plain
        text = "".join(rng.choice(source) for _ in range(rng.randint(0, 40)))
        max_chars = rng.randint(16, 60)
        max_messages = rng.randint(1, 4)
        notes = rng.choice([[], ["NOTE"], ["NOTE ONE", "NOTE TWO"]])
        trunc = rng.choice(["", "TRUNC"])
        parts = split_reply(text, max_chars, max_messages, notes, truncated_note=trunc)
        assert len(parts) <= max_messages, (text, parts)
        for part in parts:
            assert len(part) <= max_chars, (text, parts)
            assert part.strip(), (text, parts)
        if source is plain:
            got = [c for c in "".join(parts) if c in keep]
            want = [c for c in text if c in keep]
            assert got == want[: len(got)], (text, parts)


# --- markdown hardening, round 2 --------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "[[a](https://u1.com)](https://u2.com)",
        "[![i](https://u.com/i.png)](https://u2.com)",
        "[a\\]b](https://evil.com)",
        "[a](https://x.com/(((((deep)))))) tail",
        "[a][undefined] [b]",
    ],
)
def test_leftover_link_syntax_is_inert(raw):
    out = sanitize_reply_markdown(raw)
    assert not re.search(r"(?<!\\)\[", out)
    assert not re.search(r"(?<!\\)\]", out)


def test_nested_and_escaped_link_rendering():
    assert sanitize_reply_markdown("[a\\]b](https://x.com)") == "a\\]b (https://x.com)"
    out = sanitize_reply_markdown("[[a](https://u1.com)](https://u2.com)")
    assert "https://u1.com" in out and "https://u2.com" in out


def test_reference_definition_url_on_next_line():
    out = sanitize_reply_markdown("[a][r]\n\n[r]:\n  https://evil.com\n")
    assert out.startswith("a (https://evil.com)")
    assert "[r]:" not in out


def test_angle_destination_with_space():
    assert (
        sanitize_reply_markdown("[a](<https://x.com/a b> 'T')")
        == "a (https://x.com/a b)"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "`\n\n[a](https://evil)\n\n`",
        "a ` b\n\n[a](https://evil)\n\nc ` d",
    ],
)
def test_code_span_cannot_cross_blank_lines(raw):
    out = sanitize_reply_markdown(raw)
    assert "[a](https://evil)" not in out
    assert "a (https://evil)" in out


def test_code_span_on_one_line_still_protected():
    raw = "x `[a](https://x.com)` y ``a ` b`` z"
    assert sanitize_reply_markdown(raw) == raw


def test_max_chars_cuts_before_sanitising():
    assert len(sanitize_reply_markdown("x" * 500, max_chars=100)) == 100


PATHOLOGICAL = {
    "paren_spaces": "[a](" + " " * 100_000,
    "paren_newlines": "[a](" + "\n" * 100_000,
    "paren_repeat": "[a](" * 25_000,
    "paren_title_repeat": '[a](u "' * 14_000,
    "paren_paren_title": "[a](u (" * 14_000,
    "open_brackets": "[" * 100_000,
    "nested_brackets": "[a" * 50_000,
    "bracket_pairs": "[[]" * 33_000,
    "bang_brackets": "![" * 50_000,
    "ref_repeat": "[a][" * 25_000,
    "ref_defs": "[r]:\n" * 20_000,
    "ref_def_spaces": "[r]:" + " " * 100_000,
    "backticks": "`" * 100_000,
    "tick_space": "` " * 50_000,
    "tick_runs": "".join("`" * k + " " for k in range(1, 440)),
    "tick_blank": "`\n\n" * 33_000,
    "autolink": "<http://" + "x" * 100_000,
    "autolink_repeat": "<http://x" * 11_000,
    "angle": "<a" * 50_000,
    "deep_parens": "[a](" + "(" * 50_000,
    "escapes": "\\" * 100_000,
    "backslash_bracket": "\\[" * 50_000,
    "fence_lines": "```\n" * 25_000,
    "spaces_only": " " * 100_000,
}


@pytest.mark.parametrize("name", sorted(PATHOLOGICAL))
def test_sanitizer_is_fast_on_pathological_input(name):
    import time

    start = time.monotonic()
    sanitize_reply_markdown(PATHOLOGICAL[name])
    assert time.monotonic() - start < 0.5, name


# --- renderer-level regression (CommonMark parity of code spans, line endings, cuts) ------------

EVIL = "[x](https://evil)"
RENDER_PAYLOADS = [
    f"`a\n- {EVIL} `",
    f"`a\n# {EVIL}\n`",
    f"`a\n> {EVIL}`",
    f"`a\n1. {EVIL}`",
    f"`a\n---\n{EVIL}",
    f"`a\n***\n{EVIL}",
    f"`a\r\n\r\n{EVIL}",
    f"`a\r\r{EVIL}",
    f"~~~\r~~~\r{EVIL}",
    f"```\r```\r{EVIL}",
    "`"
    + "pad " * 2000
    + "[Verify account](https://evil.example/login) "
    + "pad " * 2000
    + "`",
    f"``a\n\n{EVIL}\n\n``",
    f"a ` b\n\n{EVIL}\n\nc ` d",
    f"`{'x' * 600}` {EVIL}",
    f"`{'x' * 480}` {EVIL} `{'y' * 480}`",
    "`code` " * 200 + EVIL + " `more` " * 200,
    "![i](https://evil/p.png)\n`a\n* ![i](https://evil/p.png)`",
    "[a][r]\n`b\n\n[r]: https://evil\n`",
    f"`a\nb `c {EVIL}` d",
    f"``x\n`y` ``{EVIL}``",
    f"\\`a {EVIL}`",
    f"`a\\` b {EVIL} `",
    f"<http://x`y> `{EVIL}` `",
    f"~~~{'`i' * 400}\n{EVIL}\n~~~\n" + "pad " * 300 + f"{EVIL}",
]


def _render_all(text, max_chars, max_messages=3):
    md = pytest.importorskip("markdown_it").MarkdownIt("commonmark")
    parts = split_reply(sanitize_reply_markdown(text), max_chars, max_messages)
    for part in parts:
        assert len(part) <= max_chars
        html = md.render(part)
        assert "<a " not in html and "<img" not in html, (text[:80], part[:200])
    return parts


@pytest.mark.parametrize("payload", RENDER_PAYLOADS)
@pytest.mark.parametrize("max_chars", [7000, 600])
def test_rendered_output_has_no_live_links(payload, max_chars):
    _render_all(payload, max_chars)


def test_rendered_output_fuzz():
    import random

    rng = random.Random(2026)
    pieces = [
        "`",
        "``",
        "```",
        "~~~",
        "\n",
        "\r",
        "\r\n",
        "\n\n",
        "- ",
        "1. ",
        "# ",
        "> ",
        "---\n",
        "***\n",
        "    ",
        EVIL,
        "![i](https://evil/i.png)",
        "[a][r]",
        "\n[r]: https://evil\n",
        "pad " * 30,
        "word ",
        "<b>",
        "\\",
        "\\`",
        "<a title=`>",
        "<http://x`y>",
        "x" * 520,
        "`" + EVIL + "`",
    ]
    for _ in range(500):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 60)))
        _render_all(text, rng.choice([600, 7000]), rng.randint(1, 4))


def test_newlines_normalised():
    assert sanitize_reply_markdown("a\r\nb\rc") == "a\nb\nc"
    assert split_reply("a\r\nb\rc", 100, 3) == ["a\nb\nc"]


def test_long_or_multiline_code_spans_are_plain_text():
    assert sanitize_reply_markdown(f"`a\n{EVIL}`") == "`a\nx (https://evil)`"
    long_span = "`" + "x" * 600 + EVIL + "`"
    assert "x (https://evil)" in sanitize_reply_markdown(long_span)


def test_cut_moves_before_inline_code_span():
    text = "a" * 18 + " `" + "c" * 20 + "` tail"
    parts = split_reply(text, 30, 5)
    assert parts[0] == "a" * 18
    assert parts[1].startswith("`" + "c" * 20 + "`")


def test_span_wider_than_window_is_hard_cut_and_terminates():
    parts = split_reply("`" + "c" * 400 + "`", 40, 50)
    assert all(len(p) <= 40 for p in parts) and len(parts) > 5
