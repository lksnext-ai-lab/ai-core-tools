"""Frozen Mattin DTOs of the A2A client (plan.md AD-2). stdlib only at runtime.

No a2a-sdk or httpx type appears here; ``sdk_adapter`` converts at the boundary.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from services.a2a_client.codes import A2AErrorCode, SkipReason

# Bindings Mattin can speak in v1 (AD-7). Enabling HTTP+JSON later means adding it here and to the contract tests.
SUPPORTED_BINDINGS: tuple[str, ...] = ("JSONRPC",)

# ---------------------------------------------------------------- card snapshot


@dataclass(frozen=True)
class CardInterface:
    url: str
    protocol_binding: str
    protocol_version: str = ""
    tenant: str = ""


@dataclass(frozen=True)
class CardSkill:
    id: str
    name: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    input_modes: tuple[str, ...] = ()
    output_modes: tuple[str, ...] = ()


@dataclass(frozen=True)
class CardSecurityScheme:
    """A declared security scheme. ``kind``: api_key | http | oauth2 | openid_connect | mtls."""

    name: str
    kind: str
    location: str = ""  # api_key: header | query | cookie
    param_name: str = ""  # api_key: header / query parameter name
    http_scheme: str = ""  # http: lower-cased (bearer, basic, ...)


@dataclass(frozen=True)
class AgentCardInfo:
    """Normalized, SDK-independent view of a remote Agent Card."""

    name: str
    description: str = ""
    version: str = ""
    provider_organization: str = ""
    provider_url: str = ""
    documentation_url: str = ""
    interfaces: tuple[CardInterface, ...] = ()
    streaming: bool = False
    push_notifications: bool = False
    extended_card: bool = False
    default_input_modes: tuple[str, ...] = ()
    default_output_modes: tuple[str, ...] = ()
    skills: tuple[CardSkill, ...] = ()
    security_schemes: tuple[CardSecurityScheme, ...] = ()
    # OR of ANDs: each alternative lists the scheme names that must all be satisfied.
    security_requirements: tuple[tuple[str, ...], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable form (the stored snapshot)."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AgentCardInfo:
        """Inverse of :meth:`to_dict`. Unknown keys are ignored; missing ones take defaults."""

        def build(kind: type, item: Mapping[str, Any]) -> Any:
            names = {f.name: f for f in dataclasses.fields(kind)}
            kwargs = {}
            for key, value in item.items():
                if key in names:
                    kwargs[key] = tuple(value) if isinstance(value, list) else value
            return kind(**kwargs)

        top = {f.name for f in dataclasses.fields(cls)}
        kwargs: dict[str, Any] = {}
        for key, value in data.items():
            if key not in top:
                continue
            if key == "interfaces":
                value = tuple(build(CardInterface, i) for i in value)
            elif key == "skills":
                value = tuple(build(CardSkill, i) for i in value)
            elif key == "security_schemes":
                value = tuple(build(CardSecurityScheme, i) for i in value)
            elif key == "security_requirements":
                value = tuple(tuple(alt) for alt in value)
            elif isinstance(value, list):
                value = tuple(value)
            kwargs[key] = value
        return cls(**kwargs)


# ------------------------------------------------------------------ connection


class AuthScheme(StrEnum):
    NONE = "none"
    API_KEY = "api_key"
    BEARER = "bearer"
    BASIC = "basic"


@dataclass(frozen=True, repr=False)
class ConnectionAuth:
    """Outgoing credentials of one connection. Secrets never appear in ``repr``."""

    scheme: AuthScheme = AuthScheme.NONE
    api_key_location: Literal["header", "query"] = "header"
    api_key_name: str = ""
    api_key_value: str = field(default="", repr=False)
    token: str = field(default="", repr=False)
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    apply_to_card_fetch: bool = False

    def __repr__(self) -> str:
        return f"ConnectionAuth(scheme={str(self.scheme)!r})"


@dataclass(frozen=True)
class A2AConnectionSpec:
    """Runtime snapshot of one connection (never an ORM object)."""

    connection_id: int
    app_id: int
    name: str
    tool_name: str
    card_info: AgentCardInfo
    rpc_url: str
    rpc_binding: str
    rpc_protocol_version: str = ""
    rpc_tenant: str = ""
    card_final_url: str = ""
    # The card URL as entered by the user (its origin is the one trusted with card-fetch credentials).
    card_url: str = ""
    auth: ConnectionAuth = field(default_factory=ConnectionAuth)
    description_override: str | None = None
    send_files_enabled: bool = False
    selected_skill_ids: tuple[str, ...] = ()
    # Fail closed: False (the default) until the live card was fetched (``card_fetched_at`` set). An unverified
    # connection is unusable (``usability(..., verified=False)``) until an update or refresh has checked it.
    verified: bool = False
    raw_card: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def for_probe(
        cls,
        *,
        name: str,
        card_info: AgentCardInfo,
        raw_card: Mapping[str, Any],
        rpc_url: str,
        rpc_binding: str,
        rpc_protocol_version: str = "",
        rpc_tenant: str = "",
        card_final_url: str = "",
        auth: ConnectionAuth | None = None,
    ) -> A2AConnectionSpec:
        """A throwaway spec for a not-yet-persisted connection (discovery / extended-card fetch).

        ``connection_id`` and ``app_id`` are the sentinel ``0`` (real ids start at 1): such a spec must
        never reach storage, metrics or continuity.
        """
        return cls(
            connection_id=0,
            app_id=0,
            name=name,
            tool_name="",
            card_info=card_info,
            rpc_url=rpc_url,
            rpc_binding=rpc_binding,
            rpc_protocol_version=rpc_protocol_version,
            rpc_tenant=rpc_tenant,
            card_final_url=card_final_url,
            auth=auth or ConnectionAuth(),
            verified=True,
            raw_card=raw_card,
        )


# ------------------------------------------------------------------- messaging


@dataclass(frozen=True)
class OutgoingFile:
    name: str
    media_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class OutgoingMessage:
    text: str = field(repr=False)
    files: tuple[OutgoingFile, ...] = ()
    context_id: str | None = None
    task_id: str | None = None
    hop: int = 0


@dataclass(frozen=True)
class RemoteFilePart:
    """A file the remote returned: inline bytes (``raw``) or a ``url`` (may be ``data:``)."""

    name: str | None = None
    media_type: str | None = None
    raw: bytes | None = field(default=None, repr=False)
    url: str | None = field(default=None, repr=False)


class RemoteState(StrEnum):
    COMPLETED = "completed"
    INPUT_REQUIRED = "input_required"
    AUTH_REQUIRED = "auth_required"
    FAILED = "failed"
    REJECTED = "rejected"
    CANCELED = "canceled"
    MESSAGE = "message"  # direct Message reply (no task)
    TIMEOUT = "timeout"
    ERROR = "error"  # transport / protocol failure; see error_code


@dataclass(frozen=True)
class RemoteOutcome:
    """Raw result of one remote call. Remote-controlled strings: treat as untrusted."""

    state: RemoteState
    task_id: str = ""
    context_id: str = ""
    texts: tuple[str, ...] = field(default=(), repr=False)
    data: tuple[Any, ...] = field(default=(), repr=False)
    files: tuple[RemoteFilePart, ...] = ()
    status_text: str = field(default="", repr=False)
    error_code: A2AErrorCode | None = None
    cancel_attempted: bool = False
    # True when an error cut the stream and only fully received artifacts were kept.
    complete_artifacts_only: bool = False


@dataclass
class MaterializeReport:
    """``saved``: (local name, mime, size). ``skipped``: (sanitized display name, reason)."""

    saved: list[tuple[str, str, int]] = field(default_factory=list)
    skipped: list[tuple[str, SkipReason]] = field(default_factory=list)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    error_code: A2AErrorCode | None = None
