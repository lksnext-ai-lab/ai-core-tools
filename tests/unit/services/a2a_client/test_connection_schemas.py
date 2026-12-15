"""AuthConfigIn / request schema validation and the pure secret merge / mask helpers (step_008)."""

from __future__ import annotations

import re

import pytest
from pydantic import TypeAdapter, ValidationError
from schemas.a2a_connection_schemas import (
    A2AConnectionCreate,
    A2AConnectionDetail,
    A2AConnectionUpdate,
    ApiKeyAuthIn,
    AuthConfigIn,
    BasicAuthIn,
    BearerAuthIn,
    DiscoverRequest,
    NoAuthIn,
)
from services.a2a_client.connection_service import build_auth_config, mask_auth_config
from services.a2a_client.runtime_specs import auth_from_config
from services.a2a_client.tool_naming import tool_name_for
from utils.error_handlers import ValidationError as AppValidationError

AUTH = TypeAdapter(AuthConfigIn)


def parse(**kw):
    return AUTH.validate_python(kw)


# ------------------------------------------------------------- auth validation


@pytest.mark.parametrize(
    "name",
    [
        "Host",
        "content-length",
        "Transfer-Encoding",
        "Proxy-Authorization",
        "bad name",
        "a:b",
        "n\r\nx",
        "ñame",
    ],
)
def test_header_name_rejected(name):
    with pytest.raises(ValidationError):
        parse(scheme="api_key", location="header", name=name, value="v")


@pytest.mark.parametrize(
    "value", ["a\r\nX-Evil: 1", "a\nb", "nul\x00", "€uro", "日本語"]
)
def test_header_values_reject_crlf_nul_and_non_latin1(value):
    with pytest.raises(ValidationError):
        parse(scheme="api_key", location="header", name="X-Key", value=value)
    with pytest.raises(ValidationError):
        parse(scheme="bearer", token=value)


@pytest.mark.parametrize("name", ["", "a b", "k\n", "ke$y", "x" * 65, "ñ", "k=v"])
def test_query_key_name_rejected(name):
    with pytest.raises(ValidationError):
        parse(scheme="api_key", location="query", name=name, value="v")


def test_query_key_value_with_newline_rejected():
    with pytest.raises(ValidationError):
        parse(scheme="api_key", location="query", name="key", value="a\nb")


def test_valid_schemes_parse():
    assert isinstance(parse(scheme="none"), NoAuthIn)
    assert isinstance(
        parse(scheme="api_key", location="query", name="api-key_1.x", value="v"),
        ApiKeyAuthIn,
    )
    assert isinstance(parse(scheme="bearer", token="t"), BearerAuthIn)
    assert isinstance(parse(scheme="basic", username="u", password="p"), BasicAuthIn)


def test_basic_username_cannot_contain_colon_and_unknown_scheme_rejected():
    with pytest.raises(ValidationError):
        parse(scheme="basic", username="a:b", password="p")
    with pytest.raises(ValidationError):
        parse(scheme="oauth2", token="t")
    with pytest.raises(ValidationError):
        parse(scheme="bearer", token="t", unexpected=1)


def test_pasted_whitespace_is_stripped_and_empty_stays_empty():
    assert parse(scheme="bearer", token="  tok\n").token.get_secret_value() == "tok"
    assert parse(scheme="bearer", token="").token.get_secret_value() == ""
    assert parse(scheme="bearer").token is None


def test_secret_repr_never_shows_the_value():
    auth = parse(scheme="bearer", token="topsecret")
    assert "topsecret" not in repr(auth)
    assert "topsecret" not in auth.model_dump_json()


# ------------------------------------------------------------------ card url


@pytest.mark.parametrize(
    "url",
    [
        "https://agent.example/.well-known/agent-card.json?key=SECRET",
        "https://user:pw@agent.example/",
        "https://user@agent.example/",
        "https://agent.example/#frag",
        "ftp://agent.example/",
        "file:///etc/passwd",
        "https://",
        "https://agent.example/a b",
        "https://agent.example:99999/",
        "",
        "https://agent.example/" + "a" * 2100,
    ],
)
def test_card_url_rejected(url):
    with pytest.raises(ValidationError):
        DiscoverRequest(card_url=url)
    with pytest.raises(ValidationError):
        A2AConnectionCreate(name="n", card_url=url)
    with pytest.raises(ValidationError):
        A2AConnectionUpdate(card_url=url)


def test_card_url_error_does_not_echo_the_secret_query():
    with pytest.raises(ValidationError) as exc:
        DiscoverRequest(card_url="https://agent.example/card.json?key=SUPERSECRET")
    assert "SUPERSECRET" not in str(exc.value.errors(include_input=False))


def test_create_defaults_and_name_rules():
    data = A2AConnectionCreate(name=" My Agent ", card_url="https://agent.example")
    assert data.name == "My Agent"
    assert data.send_files_enabled is False
    assert isinstance(data.auth, NoAuthIn)
    for bad in ("", "  ", "x" * 101, "a\x00b"):
        with pytest.raises(ValidationError):
            A2AConnectionCreate(name=bad, card_url="https://agent.example")
    with pytest.raises(ValidationError):
        A2AConnectionCreate(
            name="n", card_url="https://agent.example", description_override="x" * 2001
        )


def test_skill_ids_deduplicated_and_bounded():
    data = DiscoverRequest(
        card_url="https://a.example", selected_skill_ids=["a", "b", "a"]
    )
    assert data.selected_skill_ids == ["a", "b"]
    with pytest.raises(ValidationError):
        DiscoverRequest(card_url="https://a.example", selected_skill_ids=[""])


def test_update_distinguishes_omitted_from_null_description():
    assert "description_override" not in A2AConnectionUpdate().model_fields_set
    assert (
        "description_override"
        in A2AConnectionUpdate(description_override=None).model_fields_set
    )


# ------------------------------------------------- secret merge / masking


def cfg(**kw):
    return build_auth_config(AUTH.validate_python(kw))


def merged(stored, **kw):
    return build_auth_config(AUTH.validate_python(kw), stored)


def test_new_config_stores_plain_secrets():
    assert cfg(scheme="bearer", token="tok")["token"] == "tok"
    assert cfg(scheme="basic", username="u", password="pw") == {
        "scheme": "basic",
        "apply_to_card_fetch": False,
        "username": "u",
        "password": "pw",
    }
    assert cfg(scheme="none") == {"scheme": "none", "apply_to_card_fetch": False}


def test_masked_value_in_a_fresh_config_is_rejected():
    with pytest.raises(AppValidationError):
        cfg(scheme="bearer", token="****1234")


def test_merge_keeps_on_none_and_masked_clears_on_empty_replaces_otherwise():
    stored = {"scheme": "bearer", "token": "old-token", "apply_to_card_fetch": False}
    assert merged(stored, scheme="bearer")["token"] == "old-token"
    assert merged(stored, scheme="bearer", token="****oken")["token"] == "old-token"
    assert merged(stored, scheme="bearer", token="")["token"] == ""
    assert merged(stored, scheme="bearer", token="new")["token"] == "new"


def test_merge_basic_and_api_key_fields():
    stored = {"scheme": "basic", "username": "u", "password": "pw"}
    out = merged(stored, scheme="basic", username="u2", password="****")
    assert (out["username"], out["password"]) == ("u2", "pw")
    stored = {
        "scheme": "api_key",
        "location": "header",
        "name": "X-K",
        "value": "sekret-value",
    }
    out = merged(
        stored, scheme="api_key", location="header", name="X-K", value="****alue"
    )
    assert out["value"] == "sekret-value"
    assert (
        merged(stored, scheme="api_key", location="header", name="X-K")["value"]
        == "sekret-value"
    )


@pytest.mark.parametrize(
    "change",
    [{"location": "query", "name": "X-K"}, {"location": "header", "name": "X-Other"}],
)
def test_api_key_location_or_name_change_needs_the_real_value(change):
    stored = {
        "scheme": "api_key",
        "location": "header",
        "name": "X-K",
        "value": "sekret-value",
    }
    for value in ({}, {"value": ""}, {"value": "****alue"}):
        with pytest.raises(AppValidationError):
            merged(stored, scheme="api_key", **change, **value)
    out = merged(stored, scheme="api_key", **change, value="new-value")
    assert out["value"] == "new-value"


def test_scheme_change_drops_old_secrets():
    stored = {"scheme": "bearer", "token": "old-token"}
    out = merged(stored, scheme="basic", username="u", password="new-pw")
    assert out["password"] == "new-pw"
    assert "token" not in out
    assert "old-token" not in str(out)
    with pytest.raises(
        AppValidationError
    ):  # a masked placeholder has nothing to keep after a scheme change
        merged(stored, scheme="basic", username="u", password="****oken")


def test_mask_every_scheme():
    api = mask_auth_config(
        {
            "scheme": "api_key",
            "location": "query",
            "name": "k",
            "value": "abcdef1234563456",
        }
    )
    assert api.value == "****3456"
    assert (
        mask_auth_config({"scheme": "bearer", "token": "abcdef1234563456"}).token
        == "****3456"
    )
    basic = mask_auth_config(
        {"scheme": "basic", "username": "bob", "password": "hunter2hunter2"}
    )
    assert (basic.username, basic.password) == ("bob", "****")
    assert mask_auth_config({"scheme": "bearer", "token": ""}).token == ""
    assert mask_auth_config(None).scheme == "none"


def test_short_secrets_get_the_fixed_mask():
    for secret in (
        "a",
        "abcd",
        "abcdefgh1234",
    ):  # 12 characters or fewer: no last-4 hint
        assert mask_auth_config({"scheme": "bearer", "token": secret}).token == "****"
        assert (
            mask_auth_config({"scheme": "api_key", "name": "k", "value": secret}).value
            == "****"
        )
    assert (
        mask_auth_config({"scheme": "bearer", "token": "abcdefgh12345"}).token
        == "****2345"
    )


def test_masked_dump_has_no_raw_secret():
    out = mask_auth_config({"scheme": "bearer", "token": "RAW-SECRET-TOKEN"})
    assert "RAW-SECRET-TOKEN" not in out.model_dump_json()


def test_auth_from_config_round_trip():
    auth = auth_from_config(
        {
            "scheme": "api_key",
            "location": "query",
            "name": "k",
            "value": "v",
            "apply_to_card_fetch": True,
        }
    )
    assert (
        auth.api_key_location,
        auth.api_key_name,
        auth.api_key_value,
        auth.apply_to_card_fetch,
    ) == ("query", "k", "v", True)
    assert auth_from_config({"scheme": "bogus"}).scheme == "none"
    assert "v" not in repr(auth)


def test_detail_schema_has_no_raw_secret_fields():
    assert "token" not in A2AConnectionDetail.model_fields
    assert "password" not in A2AConnectionDetail.model_fields


# ---------------------------------------------------------------- tool naming


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Weather Bot", "a2a_Weather_Bot"),
        ("", "a2a_agent"),
        ("   ", "a2a_agent"),
        ("123 numbers", "a2a_123_numbers"),
        ("Añadir niño", "a2a_Anadir_nino"),
        ("Étoile Ürün", "a2a_Etoile_Urun"),
        ("Žaldibar-Etxea!", "a2a_Zaldibar-Etxea"),
        ("日本語", "a2a_agent"),
        ("ñ!", "a2a_n"),
        ("a  --  b", "a2a_a_--_b"),
    ],
)
def test_tool_name_for(name, expected):
    assert tool_name_for(name) == expected


def test_tool_name_is_truncated_to_64_and_charset_safe():
    long = tool_name_for("x" * 100)
    assert len(long) == 64 and long.startswith("a2a_x")
    assert re.fullmatch(r"[A-Za-z0-9_-]+", tool_name_for("a/b\\c:d é 日本 😀"))
