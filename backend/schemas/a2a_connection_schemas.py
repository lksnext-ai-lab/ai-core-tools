"""Pydantic v2 schemas of the A2A client connections API (plan.md AD-4, AD-14).

Secrets enter as ``SecretStr`` and leave masked; a raw secret never appears in any ``*Out`` schema.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from utils.a2a_url_policy import normalize_card_url
from utils.secret_utils import normalize_credential
from utils.ssrf_guard import is_forbidden_request_header

# RFC 9110 token (a header field name).
_HEADER_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}")
_QUERY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_CTRL = re.compile(
    r"[\x00-\x08\x0a-\x1f\x7f]"
)  # C0 controls (incl. CR/LF/NUL) except tab
_MAX_SECRET_LEN = 4096
_MAX_SKILL_IDS = 200


def _latin1(text: str) -> bool:
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _check_card_url(url: str) -> str:
    """Normalize and check an admin-entered card URL (the shared ``card_policy.validate_card_url`` rule)."""
    checked = normalize_card_url(url)
    if checked is None:
        raise ValueError(
            "card_url must be an http(s) URL of at most 2048 characters without whitespace, credentials, "
            "query string or fragment (use the API key in query authentication instead)"
        )
    return checked


# --------------------------------------------------------------------- auth in


class _AuthIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    apply_to_card_fetch: bool = False


def _clean_secret(value: SecretStr | None) -> SecretStr | None:
    """Strip pasted whitespace; keep ``None`` (= keep stored) and ``""`` (= clear)."""
    if value is None:
        return None
    raw = normalize_credential(value.get_secret_value())
    if len(raw) > _MAX_SECRET_LEN:
        raise ValueError("secret is too long")
    return SecretStr(raw)


def _check_header_value(raw: str) -> None:
    if _CTRL.search(raw) or "\t" in raw or not _latin1(raw):
        raise ValueError(
            "value contains characters that cannot be sent in an HTTP header"
        )


class NoAuthIn(_AuthIn):
    scheme: Literal["none"] = "none"


class ApiKeyAuthIn(_AuthIn):
    scheme: Literal["api_key"] = "api_key"
    location: Literal["header", "query"] = "header"
    name: str = Field(min_length=1, max_length=128)
    value: SecretStr | None = None

    @field_validator("value")
    @classmethod
    def _value(cls, v: SecretStr | None) -> SecretStr | None:
        return _clean_secret(v)

    @model_validator(mode="after")
    def _check(self) -> ApiKeyAuthIn:
        if self.location == "header":
            if not _HEADER_TOKEN.fullmatch(self.name) or is_forbidden_request_header(
                self.name
            ):
                raise ValueError("name is not an allowed HTTP header name")
            if self.value is not None:
                _check_header_value(self.value.get_secret_value())
        else:
            if not _QUERY_NAME.fullmatch(self.name):
                raise ValueError("name must match [A-Za-z0-9_.-]{1,64}")
            if self.value is not None and _CTRL.search(self.value.get_secret_value()):
                raise ValueError("value contains control characters")
        return self


class BearerAuthIn(_AuthIn):
    scheme: Literal["bearer"] = "bearer"
    token: SecretStr | None = None

    @field_validator("token")
    @classmethod
    def _token(cls, v: SecretStr | None) -> SecretStr | None:
        v = _clean_secret(v)
        if v is not None:
            _check_header_value(v.get_secret_value())
        return v


class BasicAuthIn(_AuthIn):
    scheme: Literal["basic"] = "basic"
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr | None = None

    @field_validator("username")
    @classmethod
    def _username(cls, v: str) -> str:
        if ":" in v or _CTRL.search(v) or "\t" in v:
            raise ValueError("username must not contain ':' or control characters")
        return v

    @field_validator("password")
    @classmethod
    def _password(cls, v: SecretStr | None) -> SecretStr | None:
        v = _clean_secret(v)
        if v is not None and _CTRL.search(v.get_secret_value()):
            raise ValueError("password contains control characters")
        return v


AuthConfigIn = Annotated[
    NoAuthIn | ApiKeyAuthIn | BearerAuthIn | BasicAuthIn,
    Field(discriminator="scheme"),
]


# -------------------------------------------------------------------- auth out


class _AuthOut(BaseModel):
    apply_to_card_fetch: bool = False


class NoAuthOut(_AuthOut):
    scheme: Literal["none"] = "none"


class ApiKeyAuthOut(_AuthOut):
    scheme: Literal["api_key"] = "api_key"
    location: Literal["header", "query"] = "header"
    name: str = ""
    value: str = ""  # masked; "" = not set


class BearerAuthOut(_AuthOut):
    scheme: Literal["bearer"] = "bearer"
    token: str = ""  # masked; "" = not set


class BasicAuthOut(_AuthOut):
    scheme: Literal["basic"] = "basic"
    username: str = ""
    password: str = ""  # masked; "" = not set


AuthConfigOut = Annotated[
    NoAuthOut | ApiKeyAuthOut | BearerAuthOut | BasicAuthOut,
    Field(discriminator="scheme"),
]


# -------------------------------------------------------------------- requests


def _clean_skill_ids(ids: list[str] | None) -> list[str] | None:
    if ids is None:
        return None
    if len(ids) > _MAX_SKILL_IDS:
        raise ValueError("too many skills selected")
    seen: dict[str, None] = {}
    for item in ids:
        if not item or len(item) > 255:
            raise ValueError("invalid skill id")
        seen.setdefault(item, None)
    return list(seen)


def clean_connection_name(name: str) -> str:
    name = (name or "").strip()
    if not name or len(name) > 100 or _CTRL.search(name):
        raise ValueError("name must be 1-100 characters without control characters")
    return name


class A2AConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    card_url: str
    auth: AuthConfigIn = Field(default_factory=NoAuthIn)
    selected_skill_ids: list[str] = Field(default_factory=list)
    description_override: str | None = Field(default=None, max_length=2000)
    send_files_enabled: bool = False
    # The RPC origin the admin confirmed after seeing it differs from the card origin (preview `rpc_origin`).
    confirmed_rpc_origin: str | None = Field(default=None, max_length=300)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return clean_connection_name(v)

    @field_validator("card_url")
    @classmethod
    def _card_url(cls, v: str) -> str:
        return _check_card_url(v)

    @field_validator("selected_skill_ids")
    @classmethod
    def _skills(cls, v: list[str]) -> list[str]:
        return _clean_skill_ids(v) or []


class A2AConnectionUpdate(BaseModel):
    """All fields optional. Omitted = unchanged; ``description_override: null`` clears it."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    card_url: str | None = None
    auth: AuthConfigIn | None = None
    selected_skill_ids: list[str] | None = None
    description_override: str | None = Field(default=None, max_length=2000)
    send_files_enabled: bool | None = None
    confirmed_rpc_origin: str | None = Field(default=None, max_length=300)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else clean_connection_name(v)

    @field_validator("card_url")
    @classmethod
    def _card_url(cls, v: str | None) -> str | None:
        return None if v is None else _check_card_url(v)

    @field_validator("selected_skill_ids")
    @classmethod
    def _skills(cls, v: list[str] | None) -> list[str] | None:
        return _clean_skill_ids(v)


class DiscoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    card_url: str
    auth: AuthConfigIn = Field(default_factory=NoAuthIn)
    selected_skill_ids: list[str] = Field(default_factory=list)

    @field_validator("card_url")
    @classmethod
    def _card_url(cls, v: str) -> str:
        return _check_card_url(v)

    @field_validator("selected_skill_ids")
    @classmethod
    def _skills(cls, v: list[str]) -> list[str]:
        return _clean_skill_ids(v) or []


# ------------------------------------------------------------------- responses


class A2AConnectionListItem(BaseModel):
    id: int
    name: str
    tool_name: str
    remote_name: str = ""
    card_url: str
    last_verified_at: datetime | None = None
    last_verification_status: str | None = None
    usable: bool
    unusable_reason: str | None = None
    send_files_enabled: bool = False
    used_by_count: int = 0
    # Scheme only (never secrets): lets the UI gate VIEWER export of credentialed connections up front.
    auth_scheme: str = "none"


class A2AConnectionDetail(A2AConnectionListItem):
    auth: AuthConfigOut
    description_override: str | None = None
    selected_skill_ids: list[str] = Field(default_factory=list)
    preview: dict[str, Any] | None = None
    rpc_url: str | None = None  # query/userinfo stripped
    rpc_origin: str | None = None
    rpc_origin_differs: bool = False
    warnings: list[str] = Field(default_factory=list)
    card_fetched_at: datetime | None = None
    last_verification_error: str | None = None


class DiscoverResponse(BaseModel):
    usable: bool
    unusable_reason: str | None = None
    rpc_origin: str | None = None
    rpc_origin_differs: bool = False
    preview: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)


class TestResponse(BaseModel):
    __test__ = False  # not a pytest class

    status: Literal["ok", "error"]
    error_code: str | None = None
    checked_at: datetime


class RefreshDiffOut(BaseModel):
    rpc_url_changed: bool = False
    rpc_origin_now_differs: bool = False
    removed_selected_skills: list[str] = Field(default_factory=list)
    security_changed: bool = False
    input_modes_changed: bool = False
    has_changes: bool = False


class RefreshResponse(BaseModel):
    detail: A2AConnectionDetail
    diff: RefreshDiffOut


class UsageAgent(BaseModel):
    agent_id: int
    name: str


class UsageResponse(BaseModel):
    connection_id: int
    count: int
    agents: list[UsageAgent] = Field(default_factory=list)
