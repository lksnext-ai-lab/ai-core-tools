"""Shared card-URL / origin-trust helpers and the preview URL redaction (step_008 review round)."""

from __future__ import annotations

import pytest
from services.a2a_client.card_policy import (
    UnusableReason,
    build_preview,
    rpc_origin_differs,
    rpc_origin_trusted,
    select_interface,
    validate_card_url,
)
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.types import AgentCardInfo, CardInterface
from sqlalchemy.exc import IntegrityError
from utils import db_errors


@pytest.mark.parametrize(
    "url",
    [
        "https://agent.example",
        "http://agent.example:8080/base/",
        "https://agent.example/.well-known/agent-card.json",
        "  https://agent.example/x  ",
    ],
)
def test_validate_card_url_accepts(url):
    assert validate_card_url(url) == url.strip()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "https://agent.example/card.json?key=SECRET",
        "https://agent.example/#frag",
        "https://u:p@agent.example/",
        "https://u@agent.example/",
        "ftp://agent.example/",
        "https://",
        "https://agent.example:99999/",
        "https://agent.example/a b",
        "https://agent.example/\x00",
        "https://agent.example/" + "a" * 2100,
    ],
)
def test_validate_card_url_rejects(url):
    assert validate_card_url(url) == A2AErrorCode.A2A_INVALID_URL


def test_rpc_origin_helpers():
    assert rpc_origin_differs("https://rpc.example/x", "https://card.example/c") is True
    assert (
        rpc_origin_differs("https://card.example:443/x", "https://CARD.example/c")
        is False
    )
    assert (
        rpc_origin_trusted("https://card.example/rpc", "https://card.example/c") is True
    )
    assert (
        rpc_origin_trusted("https://rpc.example/x", "https://card.example/c") is False
    )
    assert (
        rpc_origin_trusted(
            "https://rpc.example/x", "https://card.example/c", "https://rpc.example:443"
        )
        is True
    )
    assert (
        rpc_origin_trusted(
            "https://rpc.example/x", "https://card.example/c", "https://other.example"
        )
        is False
    )
    assert rpc_origin_trusted("", "https://card.example/c", "") is False


def test_unusable_reason_codes():
    assert UnusableReason.NO_SNAPSHOT.code == A2AErrorCode.A2A_INVALID_CARD
    assert UnusableReason.MISSING_CREDENTIALS.code == A2AErrorCode.A2A_AUTH_FAILED
    assert (
        UnusableReason.NO_COMPATIBLE_BINDING.code
        == A2AErrorCode.A2A_NO_COMPATIBLE_BINDING
    )


def test_build_preview_redacts_every_url_it_emits():
    info = AgentCardInfo(
        name="R",
        provider_url="https://prov.example/p?token=LEAK",
        documentation_url="https://u:pw@docs.example/d?key=LEAK",
        interfaces=(
            CardInterface(
                url="https://rpc.example/rpc?key=LEAK",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            ),
        ),
    )
    selected = select_interface(info)
    preview = build_preview(info, "https://card.example/card.json", selected)
    assert "LEAK" not in str(preview) and "pw" not in str(preview)
    assert preview["rpc_url"] == "https://rpc.example/rpc"
    assert preview["interfaces"][0]["url"] == "https://rpc.example/rpc"
    assert preview["provider"]["url"] == "https://prov.example/p"
    assert preview["rpc_origin_differs"] is True


class _Orig(Exception):
    def __init__(self, code, constraint=None):
        self.pgcode = code

        class Diag:
            constraint_name = constraint

        self.diag = Diag()


def _err(code, constraint=None):
    return IntegrityError("stmt", {}, _Orig(code, constraint))


def test_db_error_classification():
    fk, uq = _err("23503"), _err("23505", "uq_a")
    assert db_errors.is_foreign_key_violation(
        fk
    ) and not db_errors.is_foreign_key_violation(uq)
    assert db_errors.is_unique_violation(uq) and db_errors.is_unique_violation(
        uq, "uq_a"
    )
    assert db_errors.is_unique_violation(uq, ("uq_x", "uq_a"))
    assert not db_errors.is_unique_violation(
        uq, "uq_other"
    ) and not db_errors.is_unique_violation(fk)
    assert db_errors.is_lock_timeout(_err("55P03")) and not db_errors.is_lock_timeout(
        fk
    )
    assert db_errors.sqlstate(IntegrityError("s", {}, Exception("no code"))) is None

    class V3:  # psycopg3 style
        sqlstate = "23503"

    assert db_errors.is_foreign_key_violation(IntegrityError("s", {}, V3()))


def test_deadlock_classification():
    assert db_errors.is_deadlock(_err("40P01")) and not db_errors.is_deadlock(
        _err("23505")
    )


def test_same_origin_and_retarget_rule():
    from services.a2a_client.card_policy import (
        retarget_requires_fresh_auth,
        same_origin,
    )

    assert same_origin("https://a.example/x", "https://A.example:443/y")
    assert not same_origin("https://a.example", "https://b.example")
    assert not same_origin("", "")  # an invalid URL never matches, not even itself

    old, rpc = "https://a.example/c.json", "https://a.example/rpc"
    assert (
        retarget_requires_fresh_auth("https://b.example/c.json", old, rpc, None) is True
    )
    assert (
        retarget_requires_fresh_auth("https://a.example/v2.json", old, rpc, None)
        is False
    )
    assert (
        retarget_requires_fresh_auth(
            "https://a.example/v2.json", old, rpc, "https://a.example"
        )
        is False
    )
    assert (
        retarget_requires_fresh_auth(
            "https://a.example/v2.json", old, rpc, "https://rpc.other.example"
        )
        is True
    )
    # a missing pin counts as a differing pin
    assert (
        retarget_requires_fresh_auth(
            "https://a.example/v2.json", old, "", "https://a.example"
        )
        is True
    )
    assert (
        retarget_requires_fresh_auth("https://a.example/v2.json", old, "", None)
        is False
    )
