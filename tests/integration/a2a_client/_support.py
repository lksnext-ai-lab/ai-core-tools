"""Fakes and builders shared by the A2A connection integration tests (real DB, fake network)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from models.a2a_connection import A2AConnection
from repositories.a2a_connection_repository import A2AConnectionRepository as Repo
from services.a2a_client.card_policy import (
    SelectedInterface,
    build_preview,
    diff_snapshots,
    evaluate_security,
    origin,
    redact_url,
    resolve_card_url,
    select_interface,
)
from services.a2a_client.discovery_service import DiscoveryResult
from services.a2a_client.sdk_adapter import parse_card
from services.a2a_client.types import ConnectionAuth, ProbeResult
from utils.a2a_client_config import get_a2a_client_config

CARD_URL = "https://agents.example"
RPC = "https://agents.example/rpc"


def card_json(
    rpc: str = RPC,
    version: str = "1.0",
    binding: str = "JSONRPC",
    skills: Sequence[str] = ("s1", "s2"),
    **extra,
):
    data: dict[str, Any] = {
        "name": "Remote Agent",
        "description": "does things",
        "version": "1",
        "supportedInterfaces": [
            {"url": rpc, "protocolBinding": binding, "protocolVersion": version}
        ],
        "capabilities": {},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {"id": s, "name": s.upper(), "description": f"skill {s}", "tags": ["t"]}
            for s in skills
        ],
    }
    data.update(extra)
    return data


OAUTH_ONLY = {
    "securitySchemes": {
        "oauth": {
            "oauth2SecurityScheme": {
                "flows": {"clientCredentials": {"tokenUrl": "https://x.example/t"}}
            }
        }
    },
    "securityRequirements": [{"schemes": {"oauth": {"list": []}}}],
}


class FakeDiscovery:
    """Stands in for ``A2ADiscoveryService``: builds results from ``self.card`` and records the calls."""

    def __init__(self, card: dict | None = None, *, final_url: str | None = None):
        self.card = card if card is not None else card_json()
        self.final_url = final_url
        self.exc: Exception | None = None
        self.calls: list[tuple] = []
        # Awaited at the start of every network call: lets a test interleave work during the "network wait".
        self.before = None

    def _result(
        self, card_url, auth: ConnectionAuth, selected_ids, trusted: set[str]
    ) -> DiscoveryResult:
        if self.exc is not None:
            raise self.exc
        entered = resolve_card_url(card_url)
        info, raw = parse_card(self.card)
        selected = select_interface(info)
        input_url = redact_url(entered)
        confirmed = isinstance(selected, SelectedInterface) and origin(
            selected.rpc_url
        ) in (trusted | {origin(input_url)})
        return DiscoveryResult(
            preview=build_preview(info, input_url, selected, selected_ids),
            info=info,
            raw_card=raw,
            final_url=self.final_url or entered,
            input_url=input_url,
            selected=selected,
            warnings=tuple(evaluate_security(info, auth)),
            rpc_origin_confirmed=confirmed,
        )

    async def discover(
        self, card_url, auth, selected_skill_ids=(), *, confirmed_rpc_origin=None
    ):
        self.calls.append(("discover", card_url, confirmed_rpc_origin))
        if self.before is not None:
            await self.before("discover")
        trusted = {origin(confirmed_rpc_origin)} if confirmed_rpc_origin else set()
        return self._result(card_url, auth, selected_skill_ids, trusted)

    async def refresh(
        self, card_url, auth, *, old_info, old_rpc_url, selected_skill_ids=()
    ):
        self.calls.append(("refresh", card_url, old_rpc_url))
        if self.before is not None:
            await self.before("refresh")
        result = self._result(card_url, auth, selected_skill_ids, {origin(old_rpc_url)})
        new_rpc = result.selected_interface.rpc_url if result.selected_interface else ""
        diff = diff_snapshots(
            old_info,
            result.info,
            old_rpc_url,
            new_rpc,
            selected_skill_ids,
            origin(result.input_url),
        )
        return result, diff


class FakeAdapter:
    def __init__(self, result: ProbeResult | None = None):
        self.result = result or ProbeResult(ok=True)
        self.specs: list = []

    async def probe(self, spec):
        self.specs.append(spec)
        return self.result


def make_cfg(**overrides):
    import dataclasses

    return dataclasses.replace(get_a2a_client_config(), **overrides)


def make_connection(db, app, name="c"):
    """A stored connection of ``app`` (flushed, not committed; no card snapshot)."""
    conn = A2AConnection(
        app_id=app.app_id,
        name=name,
        tool_name=f"a2a_{name}",
        card_url="https://a.example/card.json",
        rpc_url="https://a.example/rpc",
        rpc_binding="JSONRPC",
    )
    Repo.create(db, conn)
    db.flush()
    return conn
