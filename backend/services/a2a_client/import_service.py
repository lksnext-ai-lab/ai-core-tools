"""Import of A2A connections (plan.md AD-16, FR-11). Synchronous, no network, no DNS.

An export file is untrusted input. Nothing in it is believed:

- credentials: any secret value in the file (masked placeholders included) is ignored; an imported connection
  never carries a secret, so one that needs credentials is stored unusable (``MISSING_CREDENTIALS``);
- targets: ``rpc_url`` / ``card_final_url`` / origins from the file are never trusted. The interface is
  re-derived from ``raw_card`` (``parse_card`` + ``select_interface``) and the stored ``rpc_url`` must equal
  it. ``card_url`` and the interface URL pass the structural SSRF check (no DNS: DNS-level enforcement
  happens at every network use through the pinned transport). An RPC origin other than the card origin is
  imported UNPINNED (unusable) until an admin confirms it through an update;
- verification: an imported row has ``card_fetched_at`` NULL, so it stays unusable (``NOT_VERIFIED``) until an
  update or refresh has fetched the live card (the update also compares the live interface to the stored one
  before accepting secrets);
- behaviour flags: ``send_files_enabled`` is forced to False, ``last_verified_*`` cleared, ``tool_name``
  recomputed, and ``description_override`` is never imported (it reaches the LLM unframed as trusted text).

The service flushes and never commits: the caller owns the transaction.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from core.export_constants import validate_export_version
from models.a2a_connection import A2AConnection
from pydantic import ValidationError as PydanticValidationError
from repositories.a2a_connection_repository import A2AConnectionRepository
from schemas.a2a_connection_schemas import (
    A2AConnectionCreate,
    ApiKeyAuthIn,
    AuthConfigIn,
    BasicAuthIn,
    BearerAuthIn,
    NoAuthIn,
    clean_connection_name,
)
from schemas.export_schemas import (
    A2AConnectionExportFileSchema,
    ExportA2AConnectionSchema,
)
from schemas.import_schemas import (
    ComponentPreviewItem,
    ComponentType,
    ConflictMode,
    ImportSummarySchema,
)
from services.a2a_client.auth_config import build_auth_config, can_keep_secrets
from services.a2a_client.card_policy import (
    SelectedInterface,
    UnusableReason,
    normalize_stored_card_url,
    same_origin,
    select_interface,
    unknown_skill_ids,
)
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.errors import A2AClientAppError
from services.a2a_client.runtime_specs import build_snapshot, usability_of_values
from services.a2a_client.sdk_adapter import parse_card
from services.a2a_client.tool_naming import tool_name_for
from services.a2a_client.types import AuthScheme
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from utils.a2a_client_config import A2AClientConfig, get_a2a_client_config
from utils.db_errors import is_foreign_key_violation, is_unique_violation
from utils.error_handlers import ConflictError, NotFoundError, ValidationError
from utils.logger import get_logger

logger = get_logger(__name__)

_NAME_CONSTRAINTS = ("uq_a2a_connection_app_name", "uq_a2a_connection_app_tool_name")
_BAD_FILE = "The connection data in the file is not valid."
_MAX_CARD_DEPTH = 32
_IMPORT_SLACK_BYTES = 64 * 1024


def max_import_bytes(cfg: A2AClientConfig) -> int:
    """Size cap of an import upload: the raw card plus its normalized copy and the rest of the file."""
    return 2 * cfg.card_max_bytes + _IMPORT_SLACK_BYTES


def _too_deep(value: Any, limit: int) -> bool:
    """True when JSON-like ``value`` nests deeper than ``limit`` levels (iterative: never recurses)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children = list(item.values())
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def _fail(message: str) -> ValidationError:
    logger.info("a2a.client.import outcome=rejected")
    return ValidationError(message)


@dataclass
class _Prepared:
    """A validated, secret-free connection ready to be stored (everything but the app, name and tool name)."""

    values: dict[str, Any]
    auth_in: AuthConfigIn
    pinned: bool
    card_url: str
    rpc_url: str
    warnings: list[str] = field(
        default_factory=list
    )  # file-level findings (ignored secrets, dropped override)


class A2AConnectionImportService:
    """Imports A2A connections into one App (pattern of ``MCPConfigImportService``)."""

    def __init__(self, session: Session, cfg: A2AClientConfig | None = None):
        self.session = session
        self._cfg = cfg or get_a2a_client_config()

    # --------------------------------------------------------------- preview

    def preview_item(
        self, item: ExportA2AConnectionSchema, app_id: int
    ) -> ComponentPreviewItem:
        """Dry run of the import of one connection: every check, nothing written. A rejected item comes back as
        an entry whose warning says why it will not be imported (this method does not raise for bad data)."""
        conflict = self._find_conflict(app_id, item.name)
        base: dict[str, Any] = {
            "component_type": ComponentType.A2A_CONNECTION,
            "component_name": item.name,
            "bundled": True,
            "has_conflict": conflict is not None,
            "existing_id": conflict.id if conflict is not None else None,
        }
        try:
            prepared = self._prepare(item)
        except ValidationError as exc:
            return ComponentPreviewItem(
                **base, warnings=[f"Will not be imported: {exc.message}"]
            )
        values = {**prepared.values, "auth_config": build_auth_config(prepared.auth_in)}
        _usable, reason = self._usability(values)
        return ComponentPreviewItem(
            **base,
            warnings=self._warnings(item.name, prepared, reason),
            needs_api_key=self._needs_credentials(prepared, reason),
        )

    # ------------------------------------------------------------ validation

    def _prepare(self, item: ExportA2AConnectionSchema) -> _Prepared:
        """Validate an untrusted connection and derive every stored value from ``raw_card`` and ``card_url``."""
        warnings: list[str] = []
        auth_in = self._auth_in(item, warnings)
        try:
            create = A2AConnectionCreate(
                name=item.name,
                card_url=item.card_url,
                auth=auth_in,
                selected_skill_ids=item.selected_skill_ids,
                description_override=item.description_override,
            )
        except PydanticValidationError:
            raise _fail(_BAD_FILE) from None
        if create.description_override:
            warnings.append(
                "Description override not imported: set it again after import if needed."
            )
        # The shared card URL rule (no query / userinfo), then the structural SSRF check (no DNS).
        card_url = normalize_stored_card_url(create.card_url)
        if isinstance(card_url, A2AErrorCode):
            raise _fail("The card URL in the file is not acceptable.")
        self._check_destination(card_url)

        raw = item.raw_card
        if not raw or _too_deep(raw, _MAX_CARD_DEPTH):
            raise _fail("The agent card in the file is missing or too deeply nested.")
        try:
            too_large = len(json.dumps(raw, default=str)) > self._cfg.card_max_bytes
        except (ValueError, RecursionError):
            raise _fail(_BAD_FILE) from None
        if too_large:
            raise _fail("The agent card in the file is too large.")
        try:
            info, canonical = parse_card(raw)
        except A2AClientAppError:
            raise _fail("The agent card in the file is not valid.") from None
        selected = select_interface(info)
        if not isinstance(selected, SelectedInterface):
            raise _fail("The agent card in the file has no usable interface.")
        # Never trust the stored interface: it must be exactly what the card says.
        if item.rpc_url and item.rpc_url != selected.rpc_url:
            raise _fail("The RPC endpoint in the file does not match its agent card.")
        self._check_destination(selected.rpc_url)

        if unknown_skill_ids(info, create.selected_skill_ids):
            raise _fail(
                "A selected skill in the file does not exist in the agent card."
            )

        pinned = same_origin(selected.rpc_url, card_url)
        values: dict[str, Any] = {
            "card_url": card_url,
            "card_final_url": None,
            "card_snapshot": build_snapshot(info, canonical),
            "card_fetched_at": None,  # never fetched: the row stays NOT_VERIFIED until an update / refresh
            "rpc_url": selected.rpc_url if pinned else None,
            "rpc_binding": selected.binding if pinned else None,
            "rpc_protocol_version": selected.protocol_version if pinned else None,
            "rpc_tenant": selected.tenant if pinned else None,
            "selected_skill_ids": list(create.selected_skill_ids),
            "description_override": None,  # admin-authored trusted text: never taken from a file
            "send_files_enabled": False,
            "last_verified_at": None,
            "last_verification_status": None,
            "last_verification_error": None,
        }
        return _Prepared(values, auth_in, pinned, card_url, selected.rpc_url, warnings)

    @staticmethod
    def _auth_in(item: ExportA2AConnectionSchema, warnings: list[str]) -> AuthConfigIn:
        """The secret-free auth model of the file; any secret it carries is dropped (and reported)."""
        auth = item.auth
        if any(v not in (None, "") for v in (auth.value, auth.token, auth.password)):
            warnings.append("Credentials found in the file were ignored.")
        if auth.apply_to_card_fetch:
            warnings.append(
                "Sending credentials with the card fetch was not imported: enable it again after import if needed."
            )
        common = {"apply_to_card_fetch": False}  # a file never decides where secrets go during the card fetch
        try:
            scheme = AuthScheme(auth.scheme)
            if scheme == AuthScheme.NONE:
                return NoAuthIn(**common)
            if scheme == AuthScheme.API_KEY:
                return ApiKeyAuthIn(
                    location=auth.location or "header", name=auth.name or "", **common
                )
            if scheme == AuthScheme.BEARER:
                return BearerAuthIn(**common)
            return BasicAuthIn(username=auth.username or "", **common)
        except (ValueError, PydanticValidationError):
            raise _fail("The authentication scheme in the file is not valid.") from None

    def _check_destination(self, url: str) -> None:
        """Structural SSRF check of a URL (scheme, host, IP-literal policy). Never resolves a name."""
        if self._cfg.ssrf_policy.check_url_structural(url) is not None:
            raise _fail("A URL in the file is not an allowed destination.")

    # --------------------------------------------------------------- helpers

    def _find_conflict(self, app_id: int, name: str) -> A2AConnection | None:
        return A2AConnectionRepository.find_name_conflict(
            self.session, app_id, name, tool_name_for(name)
        )

    @staticmethod
    def _valid_name(name: str) -> str:
        try:
            return clean_connection_name(name)
        except ValueError:
            raise _fail("The connection name is not valid.") from None

    def _unique_name(self, app_id: int, base: str) -> str:
        stamp = datetime.now().strftime("%Y-%m-%d")
        suffix = f" (imported {stamp})"
        candidate, counter = base[: 100 - len(suffix)] + suffix, 1
        while self._find_conflict(app_id, candidate) is not None:
            extra = f" (imported {stamp} {counter})"
            candidate = base[: 100 - len(extra)] + extra
            counter += 1
        return candidate

    @staticmethod
    def _usability(values: dict[str, Any]) -> tuple[bool, str | None]:
        return usability_of_values(
            card_snapshot=values["card_snapshot"],
            rpc_url=values["rpc_url"],
            rpc_binding=values["rpc_binding"],
            auth_config=values.get("auth_config"),
            card_fetched_at=values["card_fetched_at"],
        )

    @staticmethod
    def _needs_credentials(prepared: _Prepared, reason: str | None) -> bool:
        """True when the connection cannot work without credentials (an unpinned one reports it too: its
        credentials are checked only once the RPC origin is confirmed)."""
        return reason == UnusableReason.MISSING_CREDENTIALS or (
            not prepared.pinned and prepared.auth_in.scheme != AuthScheme.NONE
        )

    def _warnings(
        self,
        name: str,
        prepared: _Prepared,
        reason: str | None,
        extra: Sequence[str] = (),
    ) -> list[str]:
        """File-level findings, ``extra`` and what the resulting row still needs (decided by ``usability``)."""
        warnings = [*prepared.warnings, *extra]
        if not prepared.pinned:
            warnings.append(
                f"A2A connection '{name}' needs RPC origin confirmation: its endpoint is on a different "
                "origin than its card. Confirm it by updating the connection."
            )
        if self._needs_credentials(prepared, reason):
            warnings.append(
                f"A2A connection '{name}' needs credentials: enter them before it can be used."
            )
        return warnings

    def _next_steps(self, prepared: _Prepared, reason: str | None) -> list[str]:
        steps: list[str] = []
        if not prepared.pinned:
            steps.append("Confirm the RPC origin by updating the connection")
        if self._needs_credentials(prepared, reason):
            steps.append("Enter the credentials of the connection")
        steps.append(
            "Verify the connection (update it or refresh its card) before using it"
        )
        return steps

    # ----------------------------------------------------------------- import

    def import_a2a_connection(
        self,
        export_data: A2AConnectionExportFileSchema,
        app_id: int,
        conflict_mode: ConflictMode = ConflictMode.FAIL,
        new_name: str | None = None,
    ) -> ImportSummarySchema:
        """Import a connection file into ``app_id`` (flush only; the caller commits).

        Raises:
            ValidationError: unsupported version or a rejected file.
            ConflictError: name conflict in ``FAIL`` mode, or a concurrent writer.
        """
        validate_export_version(export_data.metadata.export_version)
        return self.import_item(
            export_data.a2a_connection, app_id, conflict_mode, new_name
        )

    def import_item(
        self,
        item: ExportA2AConnectionSchema,
        app_id: int,
        conflict_mode: ConflictMode = ConflictMode.FAIL,
        new_name: str | None = None,
    ) -> ImportSummarySchema:
        """Import one connection (see :meth:`import_a2a_connection`)."""
        prepared = self._prepare(item)
        existing = self._find_conflict(app_id, item.name)
        final_name = item.name
        if existing is not None:
            if conflict_mode == ConflictMode.FAIL:
                raise ConflictError(
                    f"A2A connection '{item.name}' already exists.", "A2A_NAME_CONFLICT"
                )
            if conflict_mode == ConflictMode.RENAME:
                final_name = (
                    self._valid_name(new_name)
                    if new_name
                    else self._unique_name(app_id, item.name)
                )
                if self._find_conflict(app_id, final_name) is not None:
                    raise ConflictError(
                        f"A2A connection '{final_name}' already exists.",
                        "A2A_NAME_CONFLICT",
                    )
                existing = None
            elif existing.name != item.name:
                raise ConflictError(
                    f"A2A connection '{item.name}' already exists.", "A2A_NAME_CONFLICT"
                )

        if existing is not None:
            return self._override(existing, prepared, app_id, conflict_mode)

        values = {**prepared.values, "auth_config": build_auth_config(prepared.auth_in)}
        row = A2AConnection(
            app_id=app_id,
            name=final_name,
            tool_name=tool_name_for(final_name),
            **values,
        )
        try:
            with self.session.begin_nested():
                A2AConnectionRepository.create(self.session, row)
        except IntegrityError as exc:
            self._raise_integrity(exc)
        logger.info("a2a.client.import outcome=created")
        _usable, reason = self._usability(values)
        return ImportSummarySchema(
            component_type=ComponentType.A2A_CONNECTION,
            component_id=row.id,
            component_name=final_name,
            mode=conflict_mode,
            created=True,
            conflict_detected=False,
            warnings=self._warnings(final_name, prepared, reason),
            next_steps=self._next_steps(prepared, reason),
        )

    def _override(
        self,
        existing: A2AConnection,
        prepared: _Prepared,
        app_id: int,
        conflict_mode: ConflictMode,
    ) -> ImportSummarySchema:
        """Replace ``existing`` in place. Its stored secrets survive only when they still belong to the same
        target: exactly the same card URL and RPC URL, same card-fetch flag and same key name / location /
        username. The row becomes unverified either way (its card was not fetched)."""
        keep = (
            existing.card_url == prepared.card_url
            and prepared.pinned
            and (existing.rpc_url or "") == prepared.rpc_url
            and can_keep_secrets(existing.auth_config, prepared.auth_in)
        )
        auth_config = build_auth_config(
            prepared.auth_in, existing.auth_config if keep else None
        )
        extra = ["Existing authentication credentials preserved."] if keep else []
        values = {**prepared.values, "auth_config": auth_config}
        try:
            matched = A2AConnectionRepository.update_if_unchanged(
                self.session, app_id, existing.id, existing.update_date, values
            )
        except IntegrityError as exc:
            self._raise_integrity(exc)
        if matched != 1:
            raise ConflictError(
                "The connection was changed concurrently.", "A2A_CONNECTION_CHANGED"
            )
        self.session.expire(existing)
        logger.info("a2a.client.import outcome=overridden")
        _usable, reason = self._usability(values)
        return ImportSummarySchema(
            component_type=ComponentType.A2A_CONNECTION,
            component_id=existing.id,
            component_name=existing.name,
            mode=conflict_mode,
            created=False,
            conflict_detected=True,
            warnings=self._warnings(existing.name, prepared, reason, extra),
            next_steps=self._next_steps(prepared, reason),
        )

    def import_or_link(
        self, item: ExportA2AConnectionSchema, app_id: int
    ) -> tuple[int, list[str]]:
        """Id of the same-name connection of ``app_id`` when there is one (never overwritten), else import it.

        Used by the agent bundle import. A tool-name collision with a differently named connection imports
        the new one under a free name.
        """
        existing = A2AConnectionRepository.get_by_name(self.session, app_id, item.name)
        if existing is not None:
            return existing.id, [
                f"A2A connection '{item.name}' already exists; the existing one was linked."
            ]
        summary = self.import_item(item, app_id, ConflictMode.RENAME)
        return int(summary.component_id or 0), summary.warnings

    @staticmethod
    def _raise_integrity(exc: IntegrityError) -> None:
        if is_unique_violation(exc, _NAME_CONSTRAINTS):
            raise ConflictError(
                "A2A connection name already exists.", "A2A_NAME_CONFLICT"
            ) from None
        if is_foreign_key_violation(exc):
            raise NotFoundError("The App no longer exists.", "app") from None
        raise exc
