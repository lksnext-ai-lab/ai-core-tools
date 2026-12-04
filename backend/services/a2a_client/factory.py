"""Composition root of the A2A connection service (real pinned HTTP client, SDK adapter, discovery)."""

from __future__ import annotations

from services.a2a_client.card_fetcher import CardFetcher
from services.a2a_client.connection_service import A2AConnectionService
from services.a2a_client.discovery_service import A2ADiscoveryService
from services.a2a_client.http import PinnedHttpClientFactory
from services.a2a_client.sdk_adapter import A2ASdkAdapter
from sqlalchemy.orm import Session
from utils.a2a_client_config import A2AClientConfig, get_a2a_client_config


def build_a2a_connection_service(
    db: Session, cfg: A2AClientConfig
) -> A2AConnectionService:
    """Build an :class:`A2AConnectionService` wired to the real network stack."""
    adapter = A2ASdkAdapter(PinnedHttpClientFactory(cfg), cfg)
    discovery = A2ADiscoveryService(CardFetcher(cfg), adapter, cfg)
    return A2AConnectionService(db, discovery, adapter, cfg)


def build_offline_a2a_connection_service(
    db: Session, cfg: A2AClientConfig | None = None
) -> A2AConnectionService:
    """Build a service for list/get/delete/link/validate only (no discovery or probe collaborators)."""
    return A2AConnectionService.without_network(db, cfg or get_a2a_client_config())
