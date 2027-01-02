"""Export of A2A connections (plan.md AD-16, FR-11).

Secrets are removed by an explicit whitelist of non-secret fields: a field not named here is never read, so a
new secret column or auth key cannot leak by omission. The card snapshot travels with the file; the importer
re-derives everything it uses from the raw card and never trusts the stored interface or origins.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from models.a2a_connection import A2AConnection
from repositories.a2a_connection_repository import A2AConnectionRepository
from schemas.export_schemas import (
    A2AConnectionExportFileSchema,
    ExportA2AConnectionAuthSchema,
    ExportA2AConnectionSchema,
)
from services.a2a_client.runtime_specs import snapshot_info, snapshot_raw
from services.a2a_client.types import AuthScheme
from services.base_export_service import BaseExportService
from sqlalchemy.orm import Session
from utils.error_handlers import AuthorizationError, NotFoundError
from utils.logger import get_logger

logger = get_logger(__name__)

# The only ``auth_config`` keys an export may read, per scheme (never a deny-list of secret names).
_SAFE_AUTH_FIELDS: dict[str, tuple[str, ...]] = {
    AuthScheme.NONE: (),
    AuthScheme.API_KEY: ("location", "name"),  # not "value"
    AuthScheme.BEARER: (),  # not "token"
    AuthScheme.BASIC: ("username",),  # not "password"
}


def public_auth(config: Mapping[str, Any] | None) -> ExportA2AConnectionAuthSchema:
    """The exportable part of a stored ``auth_config``: scheme, ``apply_to_card_fetch`` and whitelisted fields."""
    cfg = config or {}
    try:
        scheme = AuthScheme(cfg.get("scheme", "none"))
    except ValueError:
        return ExportA2AConnectionAuthSchema()
    kept = {
        key: cfg[key]
        for key in _SAFE_AUTH_FIELDS[scheme]
        if isinstance(cfg.get(key), str)
    }
    return ExportA2AConnectionAuthSchema(
        scheme=str(scheme),
        apply_to_card_fetch=bool(cfg.get("apply_to_card_fetch", False)),
        **kept,
    )


class A2AConnectionExportService(BaseExportService):
    """Exports A2A connections of one App."""

    def __init__(self, session: Session):
        super().__init__(session)

    @staticmethod
    def uses_auth(conn: A2AConnection) -> bool:
        """True when the connection authenticates (any scheme other than ``none``)."""
        return public_auth(conn.auth_config).scheme != str(AuthScheme.NONE)

    @staticmethod
    def export_item(conn: A2AConnection) -> ExportA2AConnectionSchema:
        """The sanitized export schema of a connection row (no secret is ever read)."""
        info = snapshot_info(conn.card_snapshot)
        return ExportA2AConnectionSchema(
            name=conn.name,
            card_url=conn.card_url,
            card_final_url=conn.card_final_url,
            auth=public_auth(conn.auth_config),
            card_snapshot=info.to_dict() if info is not None else {},
            raw_card=snapshot_raw(conn.card_snapshot),
            rpc_url=conn.rpc_url,
            rpc_binding=conn.rpc_binding,
            rpc_protocol_version=conn.rpc_protocol_version,
            rpc_tenant=conn.rpc_tenant,
            selected_skill_ids=list(conn.selected_skill_ids or ()),
            description_override=conn.description_override,
            send_files_enabled=bool(conn.send_files_enabled),
        )

    def export_a2a_connection(
        self,
        connection_id: int,
        app_id: int,
        user_id: int | None = None,
        *,
        include_authenticated: bool = True,
    ) -> A2AConnectionExportFileSchema:
        """Export one connection of ``app_id``.

        ``include_authenticated=False`` (a caller below ADMINISTRATOR) refuses a connection that uses
        authentication: its card may have been fetched with credentials.

        Raises:
            NotFoundError: the connection does not exist in this App.
            AuthorizationError: the connection uses authentication and ``include_authenticated`` is False.
        """
        conn = A2AConnectionRepository.get(self.session, app_id, connection_id)
        if conn is None:
            raise NotFoundError("Remote agent connection not found.", "a2a_connection")
        if not include_authenticated and self.uses_auth(conn):
            raise AuthorizationError(
                "Only administrators can export a connection that uses authentication."
            )
        logger.info("a2a.client.export outcome=ok")
        return A2AConnectionExportFileSchema(
            metadata=self.create_metadata(user_id, app_id),
            a2a_connection=self.export_item(conn),
        )

    def export_all(
        self, app_id: int, include_authenticated: bool = True
    ) -> list[ExportA2AConnectionSchema]:
        """Every connection of ``app_id``, sanitized (only the no-auth ones unless ``include_authenticated``)."""
        return [
            self.export_item(c)
            for c in A2AConnectionRepository.list_by_app(self.session, app_id)
            if include_authenticated or not self.uses_auth(c)
        ]
