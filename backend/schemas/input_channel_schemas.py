"""Pydantic v2 schemas of the input channels admin API (AD-13).

Credentials are ``SecretStr`` and hidden from ``repr``; they enter through ``InputChannelCreate`` / ``InputChannelUpdate`` only and never appear in a ``*Read``
schema (``has_credentials`` says whether any are stored). ``provider_key`` is a plain string: it is validated
against the connector registry in the service, so the schema never names a provider.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
)

_Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]
_ReplyLanguage = Literal["en", "es", "eu"]
_MAX_CREDENTIALS = 16
_NOT_NULL_FIELDS = ("name", "agent_id", "enabled", "reply_language", "public_config")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class InputChannelCreate(_Strict):
    name: _Name
    provider_key: str = Field(min_length=1, max_length=64)
    agent_id: int
    enabled: bool = True
    reply_language: _ReplyLanguage = "en"
    public_config: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, SecretStr] | None = Field(default=None, repr=False)

    @field_validator("credentials")
    @classmethod
    def _bounded_credentials(
        cls, value: dict[str, SecretStr] | None
    ) -> dict[str, SecretStr] | None:
        if value is not None and len(value) > _MAX_CREDENTIALS:
            raise ValueError("too many credential fields")
        return value


class InputChannelUpdate(_Strict):
    """Partial update: an omitted field is kept, an explicit ``null`` is only meaningful for ``credentials``
    (where it, like an empty or blank secret, is refused by the service)."""

    name: _Name | None = None
    agent_id: int | None = None
    enabled: bool | None = None
    reply_language: _ReplyLanguage | None = None
    public_config: dict[str, Any] | None = None
    credentials: dict[str, SecretStr | None] | None = Field(default=None, repr=False)

    @field_validator(*_NOT_NULL_FIELDS, mode="before")
    @classmethod
    def _not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("this field cannot be null")
        return value

    @field_validator("credentials")
    @classmethod
    def _bounded_credentials(
        cls, value: dict[str, SecretStr | None] | None
    ) -> dict[str, SecretStr | None] | None:
        if value is not None and len(value) > _MAX_CREDENTIALS:
            raise ValueError("too many credential fields")
        return value


class InputChannelRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    public_id: str
    name: str
    provider_key: str
    provider_name: str | None = None
    provider_supported: bool
    agent_id: int
    agent_name: str | None = None
    enabled: bool
    reply_language: str
    public_config: dict[str, Any]
    has_credentials: bool
    messaging_endpoint_url: str | None = None
    last_event_at: datetime | None = None
    last_reply_at: datetime | None = None
    last_error_code: str | None = None
    last_error_at: datetime | None = None
    warning_code: str | None = None
    created_at: datetime
    updated_at: datetime


class InputChannelList(BaseModel):
    enabled: bool
    processing_available: bool
    items: list[InputChannelRead]


class ProviderCapabilitiesRead(BaseModel):
    typing_indicator: bool
    max_reply_chars: int
    reply_format: str
    mention_required_in_shared: bool
    credential_bound_fields: list[str]
    connection_test_fields: list[str]


class CredentialFieldRead(BaseModel):
    name: str
    required: bool


class ProviderConfigRead(BaseModel):
    public_config_schema: dict[str, Any]
    credential_fields: list[CredentialFieldRead]


class InputChannelProviderRead(BaseModel):
    key: str
    name: str
    capabilities: ProviderCapabilitiesRead
    config: ProviderConfigRead


class AgentOptionRead(BaseModel):
    id: int
    name: str
    tool_kinds: list[str]


class ConnectionTestResponse(BaseModel):
    status: str
