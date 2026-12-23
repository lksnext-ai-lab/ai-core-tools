"""MCP endpoints accept an app API key in X-API-KEY or as a bearer token (real test DB)."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from mcp_handler.auth import _authenticate_with_api_key, _authenticate_with_bearer_token

SERVER = SimpleNamespace(server_id=1, slug="srv", name="srv")


def _with_header(db, app, key):
    return _authenticate_with_api_key(db, app, SERVER, key)


def _with_bearer(db, app, key):
    return _authenticate_with_bearer_token(db, app, SERVER, f"Bearer {key}")


@pytest.mark.parametrize("authenticate", [_with_header, _with_bearer])
def test_the_raw_key_authenticates(db, fake_app, fake_api_key, authenticate):
    assert authenticate(db, fake_app, fake_api_key.key).api_key_id == fake_api_key.key_id
    assert fake_api_key.last_used_at is not None


@pytest.mark.parametrize("authenticate", [_with_header, _with_bearer])
def test_the_stored_digest_and_unknown_keys_are_rejected(db, fake_app, fake_api_key, authenticate):
    for value in (fake_api_key.key_hash, "unknown-key"):
        with pytest.raises(HTTPException) as error:
            authenticate(db, fake_app, value)
        assert error.value.status_code == 401
