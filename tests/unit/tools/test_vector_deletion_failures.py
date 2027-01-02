"""A filtered delete raises when the store cannot be reached, so the caller keeps the item (FR-23). A store or
collection that was never created holds nothing, and deleting from it must not block the deletion."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from sqlalchemy.exc import OperationalError, ProgrammingError
from tools.vector_stores.pgvector_store import PGVectorStore
from tools.vector_stores.qdrant_store import QdrantStore

ONE_RESOURCE = {"resource_id": {"$eq": 1}}


def qdrant(client):
    store = QdrantStore.__new__(QdrantStore)  # without connecting to a server
    store.client = client
    return store


class TestQdrant:
    def test_removes_only_the_matching_chunks(self):
        client = QdrantClient(":memory:")
        client.create_collection("silo_1", vectors_config=VectorParams(size=2, distance=Distance.COSINE))
        client.upsert("silo_1", points=[
            PointStruct(id=point, vector=[1.0, 0.0], payload={"metadata": {"resource_id": resource}})
            for point, resource in ((1, 1), (2, 1), (3, 2))
        ])

        qdrant(client).delete_documents("silo_1", ids=ONE_RESOURCE)

        assert [point.id for point in client.scroll("silo_1")[0]] == [3]

    def test_a_collection_that_was_never_created_is_not_an_error(self):
        qdrant(QdrantClient(":memory:")).delete_documents("silo_1", ids=ONE_RESOURCE)

    def test_a_failed_delete_of_an_existing_collection_raises(self):
        client = MagicMock()
        client.delete.side_effect = ConnectionError("down")
        client.collection_exists.return_value = True

        with pytest.raises(ConnectionError):
            qdrant(client).delete_documents("silo_1", ids=ONE_RESOURCE)

    def test_an_unreachable_server_raises(self):
        client = MagicMock()
        client.delete.side_effect = ConnectionError("down")
        client.collection_exists.side_effect = ConnectionError("still down")

        with pytest.raises(ConnectionError):
            qdrant(client).delete_documents("silo_1", ids=ONE_RESOURCE)


def pgvector(error):
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value.execute.side_effect = error
    return PGVectorStore(SimpleNamespace(engine=engine))


class TestPGVector:
    def test_tables_that_were_never_created_are_not_an_error(self):
        missing = ProgrammingError("DELETE", {}, SimpleNamespace(pgcode="42P01"))

        pgvector(missing).delete_documents("silo_1", ids=ONE_RESOURCE)

    def test_another_database_error_raises(self):
        down = OperationalError("DELETE", {}, SimpleNamespace(pgcode="08006"))

        with pytest.raises(OperationalError):
            pgvector(down).delete_documents("silo_1", ids=ONE_RESOURCE)


class TestMetadataOfAMissingCollection:
    """Moving a file or folder has nothing to update there; a store that cannot be reached still raises."""

    def test_qdrant_collection_that_was_never_created(self):
        store = qdrant(QdrantClient(":memory:"))

        assert store.update_documents_metadata("silo_1", ONE_RESOURCE, {"name": "a"}) == 0

    @pytest.mark.parametrize("exists", [True, ConnectionError("still down")])
    def test_qdrant_failure_that_is_not_a_missing_collection(self, exists):
        client = MagicMock()
        client.scroll.side_effect = ConnectionError("down")
        client.collection_exists.side_effect = [exists]

        with pytest.raises(ConnectionError):
            qdrant(client).update_documents_metadata("silo_1", ONE_RESOURCE, {"name": "a"})

    def test_pgvector_tables_that_were_never_created(self):
        missing = ProgrammingError("UPDATE", {}, SimpleNamespace(pgcode="42P01"))

        assert pgvector(missing).update_documents_metadata("silo_1", ONE_RESOURCE, {"name": "a"}) == 0

    def test_pgvector_unreachable_database(self):
        down = OperationalError("UPDATE", {}, SimpleNamespace(pgcode="08006"))

        with pytest.raises(OperationalError):
            pgvector(down).update_documents_metadata("silo_1", ONE_RESOURCE, {"name": "a"})
