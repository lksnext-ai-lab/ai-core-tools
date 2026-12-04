"""Rows -> runtime snapshots (plan.md AD-2). Never keeps ORM objects.

``card_snapshot`` JSON layout (written by ``A2AConnectionService``): ``{"info": <AgentCardInfo.to_dict()>,
"raw": <raw card JSON>}``. ``load_specs_for_agent`` builds the runtime snapshots of an agent.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from db.database import SessionLocal
from models.a2a_connection import A2AConnection
from repositories.a2a_connection_repository import A2AConnectionRepository
from services.a2a_client.card_policy import UnusableReason, usability
from utils.logger import get_logger
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    AuthScheme,
    ConnectionAuth,
)

logger = get_logger(__name__)

SNAPSHOT_INFO_KEY = "info"
SNAPSHOT_RAW_KEY = "raw"


def auth_from_config(config: Mapping[str, Any] | None) -> ConnectionAuth:
    """The runtime credentials of a stored ``auth_config`` JSON. Unknown schemes fall back to none."""
    cfg = config or {}
    try:
        scheme = AuthScheme(cfg.get("scheme", "none"))
    except ValueError:
        return ConnectionAuth()
    location = cfg.get("location", "header")
    return ConnectionAuth(
        scheme=scheme,
        api_key_location=location if location in ("header", "query") else "header",
        api_key_name=str(cfg.get("name") or ""),
        api_key_value=str(cfg.get("value") or ""),
        token=str(cfg.get("token") or ""),
        username=str(cfg.get("username") or ""),
        password=str(cfg.get("password") or ""),
        apply_to_card_fetch=bool(cfg.get("apply_to_card_fetch", False)),
    )


def build_snapshot(info: AgentCardInfo, raw: Mapping[str, Any]) -> dict[str, Any]:
    """The stored ``card_snapshot`` JSON for a normalized card plus its raw card."""
    return {SNAPSHOT_INFO_KEY: info.to_dict(), SNAPSHOT_RAW_KEY: dict(raw)}


def snapshot_info(snapshot: Mapping[str, Any] | None) -> AgentCardInfo | None:
    """The normalized card of a stored snapshot, or ``None`` when absent or unreadable."""
    if not isinstance(snapshot, Mapping):
        return None
    info = snapshot.get(SNAPSHOT_INFO_KEY)
    if not isinstance(info, Mapping):
        return None
    try:
        return AgentCardInfo.from_dict(info)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def snapshot_raw(snapshot: Mapping[str, Any] | None) -> dict[str, Any]:
    """The raw card JSON of a stored snapshot (``{}`` when absent)."""
    if isinstance(snapshot, Mapping) and isinstance(
        snapshot.get(SNAPSHOT_RAW_KEY), dict
    ):
        return snapshot[SNAPSHOT_RAW_KEY]
    return {}


def snapshot_present(snapshot: Mapping[str, Any] | None) -> bool:
    """True when the stored snapshot holds a readable normalized card (a corrupt one counts as absent)."""
    return snapshot_info(snapshot) is not None


def snapshot_remote_name(snapshot: Mapping[str, Any] | None) -> str:
    """The remote agent's own name from the snapshot (``""`` when absent or unreadable)."""
    info = snapshot_info(snapshot)
    return info.name if info is not None else ""


@dataclasses.dataclass(frozen=True)
class _RowView:
    card_info: AgentCardInfo | None
    rpc_url: str
    rpc_binding: str
    auth: ConnectionAuth


def usability_of_values(
    *,
    card_snapshot: Mapping[str, Any] | None,
    rpc_url: str | None,
    rpc_binding: str | None,
    auth_config: Mapping[str, Any] | None,
    card_fetched_at: Any,
) -> tuple[bool, str | None]:
    """``(usable, reason)`` from stored column values (no ORM object needed, e.g. before a row exists)."""
    info = snapshot_info(card_snapshot)
    if info is None:
        return False, UnusableReason.NO_SNAPSHOT
    view = _RowView(info, rpc_url or "", rpc_binding or "", auth_from_config(auth_config))
    return usability(view, verified=card_fetched_at is not None)


def usability_of_row(conn: A2AConnection) -> tuple[bool, str | None]:
    """``(usable, reason)`` of a stored connection; the one definition shared by list, detail and test."""
    return usability_of_values(
        card_snapshot=conn.card_snapshot,
        rpc_url=conn.rpc_url,
        rpc_binding=conn.rpc_binding,
        auth_config=conn.auth_config,
        card_fetched_at=conn.card_fetched_at,
    )


def spec_from_connection(conn: A2AConnection) -> A2AConnectionSpec | None:
    """Plain-value snapshot of a connection row, or ``None`` when it has no usable stored card.

    ``card_url`` is the card URL as entered by the admin (the only card origin trusted with
    credentials); ``card_final_url`` is informational only.
    """
    info = snapshot_info(conn.card_snapshot)
    if info is None:
        return None
    return A2AConnectionSpec(
        connection_id=conn.id,
        app_id=conn.app_id,
        name=conn.name,
        tool_name=conn.tool_name,
        card_info=info,
        raw_card=snapshot_raw(conn.card_snapshot),
        rpc_url=conn.rpc_url or "",
        rpc_binding=conn.rpc_binding or "",
        rpc_protocol_version=conn.rpc_protocol_version or "",
        rpc_tenant=conn.rpc_tenant or "",
        card_final_url=conn.card_final_url or "",
        card_url=conn.card_url or "",
        auth=auth_from_config(conn.auth_config),
        description_override=conn.description_override or None,
        send_files_enabled=bool(conn.send_files_enabled),
        selected_skill_ids=tuple(conn.selected_skill_ids or ()),
        verified=conn.card_fetched_at is not None,
    )


def _safe_spec(conn: A2AConnection) -> A2AConnectionSpec | None:
    """``spec_from_connection`` behind an exception barrier: a corrupt row is skipped, never fatal."""
    try:
        return spec_from_connection(conn)
    except Exception as exc:  # noqa: BLE001 - one bad row must not break the agent's turn
        logger.warning(
            "a2a.client.specs skipped connection_id=%s error=%s",
            getattr(conn, "id", None),
            type(exc).__name__,
        )
        return None


def load_specs_for_agent(agent_id: int) -> list[A2AConnectionSpec]:
    """Specs of the connections linked to ``agent_id``, read with its OWN short session (blocking).

    Meant for ``asyncio.to_thread``: the request session is never used from a worker thread, one query
    loads every link and rows are mapped to plain specs before the session closes. Order: ``build_a2a_tools`` sorts.
    """
    db = SessionLocal()
    try:
        rows = A2AConnectionRepository.links_with_connections_for_agent(db, agent_id)
        specs = [sp for sp in (_safe_spec(row) for row in rows) if sp is not None]
    finally:
        db.close()
    return specs
