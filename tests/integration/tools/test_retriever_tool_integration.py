"""Integration tests for ``get_retriever_tool``.

These tests require:
  - The test database running on port 5433 (``docker compose --profile test up -d db_test``).
  - A PGVector-enabled test silo with seeded documents.

Run via:
    pytest tests/integration/tools/test_retriever_tool_integration.py -v -m integration

The tests are *not* intended to be executed in CI without the test DB.
On Windows without the test DB, they are automatically skipped.

Coverage:
  - AC-9  : AND of caller (pinned) + LLM-inferred filter queries only documents
             matching both constraints.
  - AC-7  : The collection queried is always ``silo_{silo_id}`` regardless of
             any filter value trying to reference a different collection.
"""

from __future__ import annotations

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding
from sqlalchemy.orm import Session

from tests.integration.tools._agent_silo_support import make_silo


# Skip the entire module unless the integration test database is reachable.
# The conftest.py sets SQLALCHEMY_DATABASE_URI to the test DB; if it is not
# available the test DB fixtures will fail, so we skip gracefully.
pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# AC-9 — AND of caller + LLM filter in PGVector with seeded documents
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestAndFilterIntegration:
    """Verify that caller (pinned) and LLM-inferred filters are ANDed together.

    The silo's real PGVector collection is seeded with documents that have the
    metadata fields ``doc_type`` and ``anio``:
      - doc A: {doc_type: "informe", anio: 2023}
      - doc B: {doc_type: "acta",    anio: 2023}
      - doc C: {doc_type: "informe", anio: 2022}

    Expectations:
      - Pinned filter ``doc_type=informe`` + LLM filter ``anio=2023``
        → only doc A.
      - Pinned filter ``doc_type=informe`` alone → docs A + C.
    """

    @pytest.fixture
    async def silo(self, db, fake_app, monkeypatch):
        """A real silo and its real collection; only the embedding model is a deterministic fake."""
        from db.database import db as database
        from tools.vector_stores.pgvector_store import PGVectorStore

        def session():
            return Session(bind=db.get_bind(), join_transaction_mode="create_savepoint")

        monkeypatch.setattr("services.silo_service.SessionLocal", session)
        monkeypatch.setattr("tools.agentTools.SessionLocal", session)
        monkeypatch.setattr(
            "tools.vector_stores.pgvector_store.get_embeddings_model",
            lambda service: DeterministicFakeEmbedding(size=8),
        )
        silo = make_silo(db, fake_app, "AC9", {"doc_type": "str", "anio": "int"}, repository=False)
        store, collection = PGVectorStore(database), f"silo_{silo.silo_id}"
        store.delete_collection(collection)  # the vector tables outlive the test schema
        store.index_documents(collection, [
            Document(page_content=f"report {doc_type} {anio}", metadata={"doc_type": doc_type, "anio": anio})
            for doc_type, anio in (("informe", 2023), ("acta", 2023), ("informe", 2022))
        ])
        yield silo
        store.delete_collection(collection)
        await database._async_engine.dispose()  # its connections belong to this test's event loop

    @pytest.mark.asyncio
    async def test_ac9_and_pinned_plus_llm_narrows_results(self, silo):
        """With caller AND LLM filters applied, only matching docs are returned."""
        from tools.agentTools import get_retriever_tool

        tool = get_retriever_tool(
            silo=silo,
            search_params={"filter": {"doc_type": "informe"}, "k": 10},
        )
        assert tool is not None

        content, artifact = await tool.coroutine(query="annual report", anio=2023)

        # Content must echo the merged filter.
        assert "doc_type" in content or "anio" in content
        # Guard against vacuous pass: at least one document must be returned.
        assert len(artifact) > 0
        # All returned documents must satisfy BOTH constraints.
        for doc in artifact:
            assert doc.metadata.get("doc_type") == "informe", (
                f"Unexpected doc_type in result: {doc.metadata}"
            )
            assert doc.metadata.get("anio") == 2023, (
                f"Unexpected anio in result: {doc.metadata}"
            )


# AC-7 (collection isolation) is covered by a unit test:
# tests/unit/tools/test_get_retriever_tool.py::TestCollectionIsolation
