"""Threads that use a vector store for the first time at once: one class setup, and no failed collection."""

import threading
import time
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import IntegrityError, ProgrammingError
from tools.vector_stores import pgvector_store
from tools.vector_stores.pgvector_store import PGVectorStore
from tools.vector_stores.qdrant_store import QdrantStore


class _UniqueViolation(Exception):
    pgcode = "23505"


class _DuplicateTable(Exception):
    pgcode = "42P07"


class _OtherViolation(Exception):
    pgcode = "23503"


@pytest.fixture
def store(mocker):
    mocker.patch.object(pgvector_store, "get_embeddings_model")
    return PGVectorStore(MagicMock())


def test_the_lazy_class_setup_runs_in_one_thread_at_a_time(mocker, store):
    running, overlaps = [], []

    def set_up(*_args):
        running.append(1)
        overlaps.append(len(running))
        time.sleep(0.02)
        running.pop()

    mocker.patch.object(pgvector_store, "_get_embedding_collection_store", side_effect=set_up, create=True)
    mocker.patch.object(pgvector_store, "PGVector")
    threads = [threading.Thread(target=store._get_vector_store, args=("silo_1",)) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert overlaps == [1] * 5


@pytest.mark.parametrize(
    "error",
    [
        IntegrityError("INSERT", {}, _UniqueViolation()),
        ProgrammingError("CREATE TABLE", {}, _DuplicateTable()),
    ],
    ids=["collection row", "table"],
)
def test_losing_the_race_to_create_the_collection_is_retried(mocker, store, error):
    mocker.patch.object(pgvector_store, "_get_embedding_collection_store", create=True)
    pgvector = mocker.patch.object(pgvector_store, "PGVector", side_effect=[error, "the store"])

    assert store._get_vector_store("silo_1") == "the store"
    assert pgvector.call_count == 2


def test_other_integrity_errors_are_not_retried(mocker, store):
    mocker.patch.object(pgvector_store, "_get_embedding_collection_store", create=True)
    pgvector = mocker.patch.object(
        pgvector_store, "PGVector", side_effect=IntegrityError("INSERT", {}, _OtherViolation())
    )

    with pytest.raises(IntegrityError):
        store._get_vector_store("silo_1")
    assert pgvector.call_count == 1


@pytest.mark.parametrize("exists_after_the_failure", [True, False])
def test_qdrant_collection_created_by_another_thread(mocker, exists_after_the_failure):
    mocker.patch("tools.vector_stores.qdrant_store.get_embeddings_model").return_value.embed_query.return_value = [1.0]
    qdrant = QdrantStore.__new__(QdrantStore)
    qdrant.client = MagicMock()
    missing = Exception("not found")
    qdrant.client.get_collection.side_effect = [missing, MagicMock() if exists_after_the_failure else missing]
    qdrant.client.create_collection.side_effect = RuntimeError("already exists")
    mocker.patch.object(qdrant, "_get_vector_store").return_value.add_documents.return_value = ["1"]

    if exists_after_the_failure:
        qdrant.index_documents("silo_1", ["a document"])
    else:
        with pytest.raises(RuntimeError):
            qdrant.index_documents("silo_1", ["a document"])
