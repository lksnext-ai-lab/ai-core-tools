"""Composition root of the A2A connection service (real pinned HTTP client, SDK adapter, discovery)."""

from __future__ import annotations

from functools import lru_cache

from services.a2a_client.card_fetcher import CardFetcher
from services.a2a_client.connection_service import A2AConnectionService
from services.a2a_client.discovery_service import A2ADiscoveryService
from services.a2a_client.continuity import ContinuityStore
from services.a2a_client.http import PinnedHttpClientFactory
from services.a2a_client.incoming_files import IncomingFileMaterializer
from services.a2a_client.outgoing_files import OutgoingFileResolver
from services.a2a_client.remote_call import RemoteAgentCall
from services.a2a_client.sdk_adapter import A2ASdkAdapter
from sqlalchemy.orm import Session
from utils.a2a_client_config import A2AClientConfig, get_a2a_client_config


def _adapter(cfg: A2AClientConfig) -> A2ASdkAdapter:
    """The real SDK adapter over per-call pinned HTTP clients (shared by the service and the call)."""
    return A2ASdkAdapter(PinnedHttpClientFactory(cfg), cfg)


def build_a2a_connection_service(
    db: Session, cfg: A2AClientConfig
) -> A2AConnectionService:
    """Build an :class:`A2AConnectionService` wired to the real network stack."""
    adapter = _adapter(cfg)
    discovery = A2ADiscoveryService(CardFetcher(cfg), adapter, cfg)
    return A2AConnectionService(db, discovery, adapter, cfg)


def build_offline_a2a_connection_service(
    db: Session, cfg: A2AClientConfig | None = None
) -> A2AConnectionService:
    """Build a service for list/get/delete/link/validate only (no discovery or probe collaborators)."""
    return A2AConnectionService.without_network(db, cfg or get_a2a_client_config())


@lru_cache(maxsize=1)
def build_remote_agent_call(cfg: A2AClientConfig) -> RemoteAgentCall:
    """The production :class:`RemoteAgentCall` (real adapter, continuity store, file resolver/materializer).

    Cached per config (a frozen, hashable dataclass). After changing config in tests clear BOTH caches:
    ``get_a2a_client_config.cache_clear()`` and ``build_remote_agent_call.cache_clear()``.
    """
    from services.file_management_service import FileManagementService

    return RemoteAgentCall(
        _adapter(cfg),
        ContinuityStore(),
        OutgoingFileResolver(FileManagementService(), cfg),
        IncomingFileMaterializer(cfg),
        cfg,
    )


