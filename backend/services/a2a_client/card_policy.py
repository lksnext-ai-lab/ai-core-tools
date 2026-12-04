"""Pure card policy of the A2A client (plan.md AD-7, D-6): no I/O, no SDK, stdlib + Mattin DTOs only.

Interface selection, usability, origin comparison, auth-vs-card security evaluation, accepted input
modes, refresh diff and the normalized discovery preview.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, TypedDict

from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.file_type_policy import is_mime_mode, normalize_mime
from services.a2a_client.types import (
    SUPPORTED_BINDINGS,
    A2AConnectionSpec,
    AgentCardInfo,
    AuthScheme,
    CardInterface,
    CardSecurityScheme,
    CardSkill,
    ConnectionAuth,
)
from utils.a2a_url_policy import normalize_card_url

WELL_KNOWN_CARD_PATH = "/.well-known/agent-card.json"
_DEFAULT_PORTS = {"http": 80, "https": 443}
# Lowest protocol version the SDK client can talk (legacy compat), see plan.md S-4.
_MIN_VERSION = (0, 3, 0)
_V1 = (1, 0, 0)
_UNSUPPORTED_KINDS = frozenset({"oauth2", "openid_connect", "mtls", "unknown"})


# ---------------------------------------------------------------------- urls


def redact_url(url: str) -> str:
    """``scheme://host[:port]/path`` only: drops userinfo, query string and fragment.

    Used for every stored/logged card URL, because a query-string API key may ride in the query.
    Returns ``""`` for anything unparseable.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return ""
    if not parsed.scheme or not host:
        return ""
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urllib.parse.urlunsplit((parsed.scheme.lower(), netloc, parsed.path, "", ""))


def origin(url: str) -> str:
    """Normalized ``scheme://host:port`` (default ports made explicit, host lower-cased); ``""`` if invalid."""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    if not scheme or not host:
        return ""
    port = port or _DEFAULT_PORTS.get(scheme)
    host_part = f"[{host}]" if ":" in host else host
    return f"{scheme}://{host_part}:{port}" if port else f"{scheme}://{host_part}"


def rpc_origin_differs(rpc_url: str, card_url: str) -> bool:
    """True when the RPC endpoint's origin differs from the card URL's origin (D-6)."""
    return origin(rpc_url) != origin(card_url)


def rpc_origin_trusted(
    rpc_url: str, card_url: str, confirmed: str | None = None
) -> bool:
    """The RPC origin is the card's own or the one the admin explicitly confirmed (an origin or a URL)."""
    rpc = origin(rpc_url)
    if not rpc:
        return False
    return rpc == origin(card_url) or bool(confirmed and rpc == origin(confirmed))


def validate_card_url(url: str) -> str | A2AErrorCode:
    """The stripped ``url`` when it is an acceptable admin-entered card URL, else ``A2A_INVALID_URL``.

    The rule itself lives in ``utils.a2a_url_policy.normalize_card_url`` (shared with the schemas).
    """
    return normalize_card_url(url) or A2AErrorCode.A2A_INVALID_URL


def normalize_stored_card_url(url: str) -> str | A2AErrorCode:
    """The stored form of an admin-entered card URL (well-known resolved, userinfo/query rejected), or
    ``A2A_INVALID_URL``. Pure: the services raise their own errors."""
    checked = validate_card_url(url)
    if isinstance(checked, A2AErrorCode):
        return checked
    return redact_url(resolve_card_url(checked)) or A2AErrorCode.A2A_INVALID_URL


def unknown_skill_ids(
    info: AgentCardInfo | None, wanted: Sequence[str], already: Sequence[str] = ()
) -> list[str]:
    """Newly selected skill ids that the card does not declare (ids kept from before may have vanished)."""
    known = {s.id for s in info.skills} if info is not None else set()
    return [sid for sid in wanted if sid not in known and sid not in already]


def same_origin(a: str, b: str) -> bool:
    """True when both URLs have the same non-empty origin."""
    oa = origin(a)
    return bool(oa) and oa == origin(b)


def retarget_requires_fresh_auth(
    new_card_url: str,
    old_card_url: str,
    stored_rpc_url: str,
    confirmed_rpc_origin: str | None,
) -> bool:
    """True when saving ``new_card_url`` re-targets credentials: stored secrets must not be carried over.

    That is the case when the card origin changes, or when the admin confirms an RPC origin that differs
    from the pinned one. A missing pin (empty ``stored_rpc_url``) counts as a differing pin.
    """
    if not same_origin(new_card_url, old_card_url):
        return True
    if not confirmed_rpc_origin:
        return False
    return not stored_rpc_url or not same_origin(confirmed_rpc_origin, stored_rpc_url)


def resolve_card_url(input_url: str) -> str:
    """The card URL for ``input_url`` (AD-7).

    A path ending in ``.json`` or containing ``/.well-known/`` is already the card URL. Otherwise the
    well-known path is appended to the base (trailing ``/`` stripped). The query string, if any, is kept
    on the result (it is the caller's), and the well-known path goes before it.
    """
    text = (input_url or "").strip()
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return text
    path = parts.path
    if path.endswith(".json") or "/.well-known/" in path:
        return text
    new_path = path.rstrip("/") + WELL_KNOWN_CARD_PATH
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, new_path, parts.query, "")
    )


# ------------------------------------------------------- interface selection


@dataclass(frozen=True)
class SelectedInterface:
    """The pinned JSON-RPC interface."""

    rpc_url: str
    binding: str
    protocol_version: str = ""
    tenant: str = ""
    legacy: bool = False  # protocol 0.3.x, spoken through the SDK compat transport


@dataclass(frozen=True)
class UsabilityError:
    """Mattin cannot use the card; ``code`` is the stable reason."""

    code: A2AErrorCode


def parse_version(text: str) -> tuple[int, int, int] | None:
    """``"1.0"`` -> ``(1, 0, 0)``; ``None`` when not a numeric dotted version. Empty string is not handled here."""
    parts = (text or "").strip().lstrip("vV").split(".")
    if not 1 <= len(parts) <= 3 or not all(
        p.isdecimal() and len(p) <= 6 for p in parts
    ):
        return None
    nums = [int(p) for p in parts] + [0] * (3 - len(parts))
    return nums[0], nums[1], nums[2]


def _binding_supported(binding: str) -> bool:
    return (binding or "").strip().upper() in SUPPORTED_BINDINGS


def select_interface(info: AgentCardInfo) -> SelectedInterface | UsabilityError:
    """Deterministic JSON-RPC interface choice (AD-7).

    Preference: version ``1.0``; else the lowest version ``> 1.0``; else the highest legacy version in
    ``[0.3, 1.0)``; else an interface with no version. Ties keep card order.
    """
    candidates = [
        i for i in info.interfaces if _binding_supported(i.protocol_binding) and i.url
    ]
    if not candidates:
        return UsabilityError(A2AErrorCode.A2A_NO_COMPATIBLE_BINDING)

    exact: list[CardInterface] = []
    newer: list[tuple[tuple[int, int, int], CardInterface]] = []
    legacy: list[tuple[tuple[int, int, int], CardInterface]] = []
    unversioned: list[CardInterface] = []
    for iface in candidates:
        if not (iface.protocol_version or "").strip():
            unversioned.append(iface)
            continue
        version = parse_version(iface.protocol_version)
        if version is None or version < _MIN_VERSION:
            continue  # unparseable or too old: never selectable
        if version[:2] == _V1[:2]:
            exact.append(iface)
        elif version > _V1:
            newer.append((version, iface))
        else:
            legacy.append((version, iface))

    chosen: CardInterface | None = None
    is_legacy = False
    if exact:
        chosen = exact[0]
    elif newer:
        chosen = min(newer, key=lambda pair: pair[0])[
            1
        ]  # min/max keep the first of equal keys
    elif legacy:
        chosen = max(legacy, key=lambda pair: pair[0])[1]
        is_legacy = True
    elif unversioned:
        chosen = unversioned[0]
    if chosen is None:
        return UsabilityError(A2AErrorCode.A2A_UNSUPPORTED_PROTOCOL_VERSION)
    return SelectedInterface(
        rpc_url=chosen.url,
        binding=chosen.protocol_binding.strip().upper(),
        protocol_version=chosen.protocol_version,
        tenant=chosen.tenant,
        legacy=is_legacy,
    )


# --------------------------------------------------------- security warnings


class WarningCode(StrEnum):
    AUTH_MISMATCH = "AUTH_MISMATCH"
    AUTH_UNSUPPORTED_SCHEME = "AUTH_UNSUPPORTED_SCHEME"
    EXTENDED_CARD_UNAVAILABLE = "EXTENDED_CARD_UNAVAILABLE"
    EXTENDED_CARD_SKIPPED_CROSS_ORIGIN = "EXTENDED_CARD_SKIPPED_CROSS_ORIGIN"
    CARD_REDIRECTED_CROSS_ORIGIN = "CARD_REDIRECTED_CROSS_ORIGIN"
    INVALID_INPUT_MODES = "INVALID_INPUT_MODES"


@dataclass(frozen=True)
class CardWarning:
    """A non-blocking finding shown to the admin (FR-6)."""

    code: WarningCode


def _scheme_provided(scheme: CardSecurityScheme | None, auth: ConnectionAuth) -> bool:
    """True when the configured auth is what ``scheme`` asks for."""
    if scheme is None:
        return False
    if scheme.kind == "api_key":
        if auth.scheme != AuthScheme.API_KEY or scheme.location not in (
            "header",
            "query",
        ):
            return False
        return auth.api_key_location == scheme.location
    if scheme.kind == "http":
        return (
            scheme.http_scheme == "bearer" and auth.scheme == AuthScheme.BEARER
        ) or (scheme.http_scheme == "basic" and auth.scheme == AuthScheme.BASIC)
    return False


def evaluate_security(info: AgentCardInfo, auth: ConnectionAuth) -> list[CardWarning]:
    """FR-6 matrix. Warnings only, never a block (cards can be wrong).

    The card requirements are an OR of ANDs. No warning when some alternative is fully provided by
    ``auth``. Otherwise ``AUTH_UNSUPPORTED_SCHEME`` when every alternative needs a scheme v1 cannot speak
    (OAuth2 / OpenID / mTLS), else ``AUTH_MISMATCH``.
    """
    if not info.security_requirements:
        return []
    by_name = {s.name: s for s in info.security_schemes}
    all_need_unsupported = True
    for alternative in info.security_requirements:
        schemes = [by_name.get(name) for name in alternative]
        if all(_scheme_provided(s, auth) for s in schemes):
            return []
        if not any(s is None or s.kind in _UNSUPPORTED_KINDS for s in schemes):
            all_need_unsupported = False
    code = (
        WarningCode.AUTH_UNSUPPORTED_SCHEME
        if all_need_unsupported
        else WarningCode.AUTH_MISMATCH
    )
    return [CardWarning(code)]


# ------------------------------------------------------------- input modes


def _declared_modes(info: AgentCardInfo, selected_skill_ids: Iterable[str]) -> list[str]:
    """The raw modes the card declares for the selection (see :func:`accepted_input_modes`), normalized."""
    wanted = set(selected_skill_ids)
    selected = [s for s in info.skills if s.id in wanted]
    if selected and all(s.input_modes for s in selected):
        raw = [m for s in selected for m in s.input_modes]
    else:
        raw = list(info.default_input_modes)
    return [m for m in (normalize_mime(x) for x in raw) if m]


def accepted_input_modes(
    info: AgentCardInfo, selected_skill_ids: Iterable[str] = ()
) -> frozenset[str] | None:
    """Input MIME modes the remote accepts, failing closed.

    ``None``: the card declared no modes (any type). A frozenset: the valid declared modes; it is empty
    when modes were declared but none is a real MIME type (send nothing). The card defaults, narrowed to
    the union of the selected skills' modes when skills are selected (ids unknown to the card are ignored)
    and *all* of those skills declare modes.
    """
    declared = _declared_modes(info, selected_skill_ids)
    if not declared:
        return None
    return frozenset(m for m in declared if is_mime_mode(m))


def evaluate_input_modes(
    info: AgentCardInfo, selected_skill_ids: Iterable[str] = ()
) -> list[CardWarning]:
    """``INVALID_INPUT_MODES`` when the card declares a mode (defaults or any skill) that is not a MIME type."""
    raw = list(info.default_input_modes) + [
        m for s in info.skills for m in s.input_modes
    ]
    if any(m and not is_mime_mode(normalize_mime(m)) for m in raw):
        return [CardWarning(WarningCode.INVALID_INPUT_MODES)]
    return []


def mime_accepted(mime: str, modes: Iterable[str] | None) -> bool:
    """Whether ``mime`` is allowed by ``modes`` (``type/*`` and ``*/*`` wildcards).

    ``modes is None`` means "any type"; an empty collection means "nothing accepted" (fail closed). The
    single owner of this rule. An empty ``mime`` is always rejected when ``modes`` is not ``None``.
    """
    if modes is None:
        return True
    allowed = {normalize_mime(m) for m in modes}
    allowed.discard("")
    if not allowed:
        return False
    value = normalize_mime(mime)
    if not value:
        return False
    if "*/*" in allowed or "*" in allowed or value in allowed:
        return True
    major, slash, _ = value.partition("/")
    return bool(slash) and f"{major}/*" in allowed


# ------------------------------------------------------------- usability


class UnusableReason(StrEnum):
    NO_SNAPSHOT = "NO_SNAPSHOT"
    MISSING_CREDENTIALS = "MISSING_CREDENTIALS"
    NO_COMPATIBLE_BINDING = "NO_COMPATIBLE_BINDING"
    NOT_VERIFIED = "NOT_VERIFIED"  # imported from a file: the live card was never fetched

    @property
    def code(self) -> A2AErrorCode:
        """The error code recorded when a connection test fails for this reason (no network involved)."""
        return _UNUSABLE_CODES[self]


_UNUSABLE_CODES = {
    UnusableReason.NO_SNAPSHOT: A2AErrorCode.A2A_INVALID_CARD,
    UnusableReason.NO_COMPATIBLE_BINDING: A2AErrorCode.A2A_NO_COMPATIBLE_BINDING,
    UnusableReason.MISSING_CREDENTIALS: A2AErrorCode.A2A_AUTH_FAILED,
    UnusableReason.NOT_VERIFIED: A2AErrorCode.A2A_NOT_VERIFIED,
}


class SpecLike(Protocol):
    """What :func:`usability` reads (an :class:`A2AConnectionSpec` or a repository row view)."""

    @property
    def card_info(self) -> AgentCardInfo | None: ...

    @property
    def rpc_url(self) -> str: ...

    @property
    def rpc_binding(self) -> str: ...

    @property
    def auth(self) -> ConnectionAuth: ...


def _credentials_missing(auth: ConnectionAuth) -> bool:
    if auth.scheme == AuthScheme.API_KEY:
        return not (auth.api_key_name and auth.api_key_value)
    if auth.scheme == AuthScheme.BEARER:
        return not auth.token
    if auth.scheme == AuthScheme.BASIC:
        return not (auth.username and auth.password)
    return False


def usability(spec: SpecLike, *, verified: bool) -> tuple[bool, str | None]:
    """``(usable, reason)`` for a stored connection. Reasons: see :class:`UnusableReason`.

    ``verified`` is False while the live card was never fetched (``card_fetched_at IS NULL``, an imported
    row): such a row is unusable until an update or refresh has checked it against the real card.
    """
    if spec.card_info is None or not spec.rpc_url:
        return False, UnusableReason.NO_SNAPSHOT
    if not _binding_supported(spec.rpc_binding):
        return False, UnusableReason.NO_COMPATIBLE_BINDING
    if _credentials_missing(spec.auth):
        return False, UnusableReason.MISSING_CREDENTIALS
    if not verified:
        return False, UnusableReason.NOT_VERIFIED
    return True, None


def usability_of_spec(spec: A2AConnectionSpec) -> tuple[bool, str | None]:
    """``(usable, reason)`` of a runtime snapshot: :func:`usability` with ``verified=spec.verified``.

    The one gate of the tool assembly. Unlike ``usability(spec, verified=True)`` it also reports
    ``NOT_VERIFIED`` for a connection whose live card was never fetched, and (like the stored-row check)
    ``MISSING_CREDENTIALS`` / ``NO_SNAPSHOT`` / ``NO_COMPATIBLE_BINDING``.
    """
    return usability(spec, verified=spec.verified)


# ---------------------------------------------------------------- preview


def _skill_dict(skill: CardSkill) -> dict[str, Any]:
    return {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "tags": list(skill.tags),
        "examples": list(skill.examples),
        "input_modes": list(skill.input_modes),
        "output_modes": list(skill.output_modes),
    }


class CardPreview(TypedDict):
    """JSON-serializable discovery preview (FR-2). ``rpc_*`` are ``None`` when the card is unusable."""

    name: str
    description: str
    version: str
    provider: dict[str, str]
    documentation_url: str
    card_url: str
    interfaces: list[dict[str, str]]
    capabilities: dict[str, bool]
    default_input_modes: list[str]
    default_output_modes: list[str]
    accepted_input_modes: list[str] | None
    skills: list[dict[str, Any]]
    security_schemes: list[dict[str, str]]
    security_requirements: list[list[str]]
    usable: bool
    unusable_reason: str | None
    rpc_url: str | None
    rpc_binding: str | None
    rpc_protocol_version: str | None
    rpc_tenant: str | None
    rpc_origin: str | None
    rpc_origin_differs: bool


def _modes_json(modes: frozenset[str] | None) -> list[str] | None:
    """``null`` = any type, ``[]`` = declared but none valid (nothing can be sent)."""
    return None if modes is None else sorted(modes)


def build_preview(
    info: AgentCardInfo,
    input_url: str,
    selected: SelectedInterface | UsabilityError,
    selected_skill_ids: Sequence[str] = (),
) -> CardPreview:
    """Normalized, JSON-serializable preview of the card (FR-2). Every URL is stripped of userinfo and query
    (an unparseable or non-hierarchical one becomes ``""``).

    ``input_url`` is the card URL the admin entered: ``rpc_origin_differs`` (D-6) compares the RPC origin
    with it, not with a post-redirect URL.
    """
    card_url = redact_url(input_url)
    preview: Any = {
        "name": info.name,
        "description": info.description,
        "version": info.version,
        "provider": {
            "organization": info.provider_organization,
            "url": redact_url(info.provider_url),
        },
        "documentation_url": redact_url(info.documentation_url),
        "card_url": card_url,
        "interfaces": [
            {
                "url": redact_url(i.url),
                "protocol_binding": i.protocol_binding,
                "protocol_version": i.protocol_version,
                "tenant": i.tenant,
            }
            for i in info.interfaces
        ],
        "capabilities": {
            "streaming": info.streaming,
            "push_notifications": info.push_notifications,
            "extended_card": info.extended_card,
        },
        "default_input_modes": list(info.default_input_modes),
        "default_output_modes": list(info.default_output_modes),
        "accepted_input_modes": _modes_json(accepted_input_modes(info, selected_skill_ids)),
        "skills": [_skill_dict(s) for s in info.skills],
        "security_schemes": [
            {
                "name": s.name,
                "kind": s.kind,
                "location": s.location,
                "param_name": s.param_name,
                "http_scheme": s.http_scheme,
            }
            for s in info.security_schemes
        ],
        "security_requirements": [list(alt) for alt in info.security_requirements],
    }
    if isinstance(selected, SelectedInterface):
        preview.update(
            usable=True,
            unusable_reason=None,
            rpc_url=redact_url(selected.rpc_url),
            rpc_binding=selected.binding,
            rpc_protocol_version=selected.protocol_version,
            rpc_tenant=selected.tenant,
            rpc_origin=origin(selected.rpc_url),
            rpc_origin_differs=rpc_origin_differs(selected.rpc_url, card_url),
        )
    else:
        preview.update(
            usable=False,
            unusable_reason=str(selected.code),
            rpc_url=None,
            rpc_binding=None,
            rpc_protocol_version=None,
            rpc_tenant=None,
            rpc_origin=None,
            rpc_origin_differs=False,
        )
    return preview


# --------------------------------------------------------------- refresh diff


@dataclass(frozen=True)
class RefreshDiff:
    """Material differences between the stored snapshot and a re-fetched card (FR-3)."""

    rpc_url_changed: bool = False
    rpc_origin_now_differs: bool = False
    removed_selected_skills: tuple[str, ...] = ()
    security_changed: bool = False
    input_modes_changed: bool = False

    @property
    def has_changes(self) -> bool:
        return (
            self.rpc_url_changed
            or self.rpc_origin_now_differs
            or bool(self.removed_selected_skills)
            or self.security_changed
            or self.input_modes_changed
        )


def diff_snapshots(
    old_info: AgentCardInfo,
    new_info: AgentCardInfo,
    old_rpc: str,
    new_rpc: str,
    selected_skill_ids: Sequence[str],
    card_origin: str,
) -> RefreshDiff:
    """Compare a stored snapshot with a refreshed one.

    ``card_origin`` is the origin of the admin-entered card URL. ``rpc_origin_now_differs`` flags the
    transition only: the new RPC origin differs from it while the old one did not (never for an empty
    ``new_rpc``, i.e. an unusable refreshed card). Selected skills that disappeared are reported, never
    dropped here (the caller keeps ``selected_skill_ids``).
    """
    new_skill_ids = {s.id for s in new_info.skills}
    removed = tuple(sid for sid in selected_skill_ids if sid not in new_skill_ids)
    old_security = (old_info.security_schemes, old_info.security_requirements)
    new_security = (new_info.security_schemes, new_info.security_requirements)
    return RefreshDiff(
        rpc_url_changed=old_rpc != new_rpc,
        rpc_origin_now_differs=bool(new_rpc)
        and origin(new_rpc) != card_origin
        and origin(old_rpc) == card_origin,
        removed_selected_skills=removed,
        security_changed=old_security != new_security,
        input_modes_changed=(
            accepted_input_modes(old_info, selected_skill_ids)
            != accepted_input_modes(new_info, selected_skill_ids)
        ),
    )
