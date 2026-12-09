"""Pure helpers for the stored ``auth_config`` JSON of an A2A connection: secret merge, masking, reuse rules.

No database, no network. Shared by ``A2AConnectionService`` (admin CRUD) and ``A2AConnectionImportService``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from schemas.a2a_connection_schemas import (
    ApiKeyAuthIn,
    ApiKeyAuthOut,
    AuthConfigIn,
    AuthConfigOut,
    BasicAuthIn,
    BasicAuthOut,
    BearerAuthIn,
    BearerAuthOut,
    NoAuthOut,
)
from utils.error_handlers import ValidationError
from utils.secret_utils import is_masked_key, mask_api_key

_MASK = "****"
_MASK_MIN_LEN = 13  # shorter secrets get the fixed mask: the last 4 characters would reveal too much


def _is_masked(value: str | None) -> bool:
    return bool(value) and is_masked_key(value)


def _secret(value: Any) -> str | None:
    """Plain text of an incoming ``SecretStr`` (``None`` stays ``None``)."""
    return None if value is None else value.get_secret_value()


def _fresh_secret(incoming: str | None, what: str) -> str:
    """A secret for a brand-new auth config: a masked placeholder is never storable."""
    if _is_masked(incoming):
        raise ValidationError(
            f"The {what} is a masked placeholder; enter the real value."
        )
    return incoming or ""


def has_secrets(config: Mapping[str, Any] | None) -> bool:
    cfg = config or {}
    return any(cfg.get(key) for key in ("value", "token", "password"))


def build_auth_config(
    auth_in: AuthConfigIn, stored: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The ``auth_config`` JSON for ``auth_in``.

    With ``stored`` of the same scheme, secrets merge: ``None`` / a masked value keep, ``""`` clears, anything
    else replaces. A scheme change (or no ``stored``) starts clean, so old secrets are dropped. For an API
    key, changing the location or the name drops the stored value too: the new value must be entered.
    """
    base = dict(stored) if stored and stored.get("scheme") == auth_in.scheme else None
    retargeted_key = False
    if (
        base is not None
        and isinstance(auth_in, ApiKeyAuthIn)
        and (
            auth_in.location != base.get("location", "header")
            or auth_in.name != base.get("name")
        )
    ):
        base, retargeted_key = None, True

    def secret(incoming: Any, key: str, what: str) -> str:
        text = _secret(incoming)
        if retargeted_key and not text:
            raise ValidationError(
                "Changing the API key location or name requires entering the key again."
            )
        if base is None:
            return _fresh_secret(text, what)
        if text is None or _is_masked(text):
            return str(base.get(key) or "")
        return text

    config: dict[str, Any] = {
        "scheme": auth_in.scheme,
        "apply_to_card_fetch": auth_in.apply_to_card_fetch,
    }
    if isinstance(auth_in, ApiKeyAuthIn):
        config.update(
            location=auth_in.location,
            name=auth_in.name,
            value=secret(auth_in.value, "value", "API key"),
        )
    elif isinstance(auth_in, BearerAuthIn):
        config["token"] = secret(auth_in.token, "token", "token")
    elif isinstance(auth_in, BasicAuthIn):
        config.update(
            username=auth_in.username,
            password=secret(auth_in.password, "password", "password"),
        )
    return config


def fresh_complete_auth(auth_in: AuthConfigIn | None) -> dict[str, Any]:
    """Credentials entered from scratch (no stored secret carried over); each secret must be real."""
    if auth_in is None:
        raise ValidationError(
            "The target changed: re-enter the credentials before saving."
        )
    config = build_auth_config(auth_in, None)
    key = {"api_key": "value", "bearer": "token", "basic": "password"}.get(
        config["scheme"]
    )
    if key is not None and not config.get(key):
        raise ValidationError(
            "The target changed: re-enter the credentials before saving."
        )
    return config


def _mask_secret(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    return mask_api_key(text) if len(text) >= _MASK_MIN_LEN else _MASK


def mask_auth_config(config: Mapping[str, Any] | None) -> AuthConfigOut:
    """The read model of a stored ``auth_config``: secrets masked, never the raw value."""
    cfg = config or {}
    scheme = cfg.get("scheme", "none")
    common = {"apply_to_card_fetch": bool(cfg.get("apply_to_card_fetch", False))}
    if scheme == "api_key":
        return ApiKeyAuthOut(
            location=cfg.get("location", "header"),
            name=str(cfg.get("name") or ""),
            value=_mask_secret(cfg.get("value")),
            **common,
        )
    if scheme == "bearer":
        return BearerAuthOut(token=_mask_secret(cfg.get("token")), **common)
    if scheme == "basic":
        return BasicAuthOut(
            username=str(cfg.get("username") or ""),
            password=_MASK if cfg.get("password") else "",
            **common,
        )
    return NoAuthOut(**common)


def can_keep_secrets(stored: Mapping[str, Any] | None, auth_in: AuthConfigIn) -> bool:
    """True when the stored secrets still belong to ``auth_in``: same scheme and card-fetch flag, and for an API
    key the same name and location, for basic auth the same username (a secret never moves to another target)."""
    cfg = stored or {}
    if cfg.get("scheme") != auth_in.scheme:
        return False
    if bool(cfg.get("apply_to_card_fetch", False)) != auth_in.apply_to_card_fetch:
        return False
    if isinstance(auth_in, ApiKeyAuthIn):
        return (
            cfg.get("name") == auth_in.name
            and cfg.get("location", "header") == auth_in.location
        )
    if isinstance(auth_in, BasicAuthIn):
        return cfg.get("username") == auth_in.username
    return True
