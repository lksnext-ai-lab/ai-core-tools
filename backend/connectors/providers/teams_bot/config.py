"""Typed settings of the Teams bot input channel (public config + credentials).

Errors are translated to ``ValueError`` with fixed messages: the input (ids, secrets) is never echoed.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from connectors.core.messages import JsonDict
from connectors.core.settings import InboundSettingsBase

_MODEL_CONFIG = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
_MAX_ALLOWED_TENANTS = 100
_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")

INVALID_CONFIG_MESSAGE = "Invalid Teams bot configuration"
CREDENTIALS_REQUIRED_MESSAGE = "Teams bot credentials are required"
INVALID_CREDENTIALS_MESSAGE = "Invalid Teams bot credentials"


def _guid(value: str) -> str:
    if not isinstance(value, str) or not _GUID_RE.fullmatch(value):
        raise ValueError("invalid GUID")
    return value.lower()


class TeamsBotPublicConfig(BaseModel):
    model_config = _MODEL_CONFIG

    app_type: Literal["single_tenant", "multi_tenant"]
    bot_app_id: str
    bot_tenant_id: str | None = None
    allowed_tenant_ids: tuple[str, ...] = ()

    @field_validator("allowed_tenant_ids", mode="before")
    @classmethod
    def _list_to_tuple(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @field_validator("allowed_tenant_ids")
    @classmethod
    def _check_allowed(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > _MAX_ALLOWED_TENANTS:
            raise ValueError("too many allowed tenants")
        normalized = tuple(_guid(item) for item in value)
        if len(set(normalized)) != len(normalized):
            raise ValueError("allowed tenants must be unique")
        return normalized

    @field_validator("bot_app_id")
    @classmethod
    def _check_app_id(cls, value: str) -> str:
        return _guid(value)

    @field_validator("bot_tenant_id")
    @classmethod
    def _check_tenant_id(cls, value: str | None) -> str | None:
        return None if value is None else _guid(value)

    @model_validator(mode="before")
    @classmethod
    def _default_allowed(cls, data: object) -> object:
        if isinstance(data, dict) and "allowed_tenant_ids" not in data:
            tenant = data.get("bot_tenant_id")
            if isinstance(tenant, str):
                return {**data, "allowed_tenant_ids": (tenant,)}
        return data

    @model_validator(mode="after")
    def _check_consistency(self) -> "TeamsBotPublicConfig":
        if self.app_type == "single_tenant" and self.bot_tenant_id is None:
            raise ValueError("single tenant requires a tenant")
        if not self.allowed_tenant_ids:
            raise ValueError("allowed tenants must be non-empty")
        return self


class TeamsBotCredentials(BaseModel):
    model_config = _MODEL_CONFIG

    client_secret: SecretStr

    @field_validator("client_secret")
    @classmethod
    def _check_secret(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if not 1 <= len(secret) <= 512 or not secret.strip():
            raise ValueError("invalid secret length")
        if not all(0x20 <= ord(char) <= 0x7E for char in secret):
            raise ValueError("invalid secret characters")
        return value


class TeamsBotChannelSettings(InboundSettingsBase):
    provider_key: Literal["teams_bot"] = "teams_bot"
    public_config: TeamsBotPublicConfig
    credentials: TeamsBotCredentials

    def public_config_json(self) -> JsonDict:
        cfg = self.public_config
        return {
            "app_type": cfg.app_type,
            "bot_app_id": cfg.bot_app_id,
            "bot_tenant_id": cfg.bot_tenant_id,
            "allowed_tenant_ids": list(cfg.allowed_tenant_ids),
        }

    def credentials_json(self) -> dict[str, str]:
        return {"client_secret": self.credentials.client_secret.get_secret_value()}

    def __repr__(self) -> str:
        return "TeamsBotChannelSettings(<redacted>)"

    __str__ = __repr__


def parse_teams_bot_settings(
    public_config: Mapping[str, Any] | None,
    credentials: Mapping[str, Any] | None,
) -> TeamsBotChannelSettings:
    """Build typed settings from stored dicts.

    Raises:
        ValueError: with a fixed message; never contains the input.
    """
    if not credentials:
        raise ValueError(CREDENTIALS_REQUIRED_MESSAGE)
    # The errors are raised outside the ``except`` blocks: a ValidationError kept as ``__context__`` would
    # still carry the (attacker-shaped) input names for anything that walks the exception chain.
    cfg = creds = None
    try:
        cfg = TeamsBotPublicConfig(**dict(public_config or {}))
    except (ValidationError, TypeError, ValueError):
        pass
    if cfg is None:
        raise ValueError(INVALID_CONFIG_MESSAGE) from None
    try:
        creds = TeamsBotCredentials(**dict(credentials))
    except (ValidationError, TypeError, ValueError):
        pass
    if creds is None:
        raise ValueError(INVALID_CREDENTIALS_MESSAGE) from None
    return TeamsBotChannelSettings(provider_key="teams_bot", public_config=cfg, credentials=creds)
