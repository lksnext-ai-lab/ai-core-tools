"""Deleting content by id or metadata fails when the vector store cannot be asked, instead of reporting that
there was nothing to delete. Real Qdrant clients: one in memory, and one on a closed port."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from routers.public.v1 import silos as public_silos
from services import silo_service
from services.silo_service import COLLECTION_PREFIX, SiloService
from sqlalchemy.exc import OperationalError, ProgrammingError
from tools.vector_stores.pgvector_store import PGVectorStore
from tools.vector_stores.qdrant_store import QdrantStore

SILO_ID = 7
COLLECTION = COLLECTION_PREFIX + str(SILO_ID)
ONE_AUTHOR = {"author": {"$eq": "ana"}}

DELETIONS = {
    "by metadata": lambda: SiloService.delete_docs_by_metadata(SILO_ID, ONE_AUTHOR, MagicMock()),
    "by ids": lambda: SiloService.delete_docs_in_collection(SILO_ID, [1, 2], MagicMock()),
    "content": lambda: SiloService.delete_content(SILO_ID, "a", MagicMock()),
    "all": lambda: SiloService.delete_all_docs_in_collection(SILO_ID, MagicMock()),
}
each_deletion = pytest.mark.parametrize("delete", DELETIONS.values(), ids=DELETIONS.keys())


@pytest.fixture
def store(mocker):
    """A silo whose collection is in an in-memory Qdrant with three chunks, two of them by the same author."""
    client = QdrantClient(":memory:")
    client.create_collection(COLLECTION, vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    client.upsert(COLLECTION, points=[
        PointStruct(id=point, vector=[1.0, 0.0], payload={"metadata": {"author": author, "id": content}})
        for point, author, content in ((1, "ana", "a"), (2, "ana", "b"), (3, "jon", "c"))
    ])
    qdrant = QdrantStore.__new__(QdrantStore)  # without connecting to a server
    qdrant.client = client
    silo = SimpleNamespace(silo_id=SILO_ID, embedding_service=SimpleNamespace(), vector_db_type="QDRANT")
    mocker.patch.object(silo_service.SiloRepository, "get_by_id", return_value=silo)
    mocker.patch.object(SiloService, "get_silo", return_value=silo)
    mocker.patch.object(silo_service, "_get_vector_store", return_value=qdrant)
    return qdrant


@pytest.fixture
def unreachable(store):
    store.client = QdrantClient(url="http://127.0.0.1:1", prefer_grpc=False, check_compatibility=False)
    return store


def points(store):
    return [point.id for point in store.client.scroll(COLLECTION)[0]]


@each_deletion
def test_an_unreachable_store_is_an_error(unreachable, delete):
    with pytest.raises(Exception, match="refused"):
        delete()


@each_deletion
def test_a_collection_that_was_never_created_is_not_an_error(store, delete):
    store.client.delete_collection(COLLECTION)

    assert not delete()


@pytest.mark.parametrize(
    ("deletion", "left"), [("by metadata", [3]), ("by ids", [3]), ("content", [2, 3])]
)
def test_only_the_requested_chunks_are_deleted(store, deletion, left):
    DELETIONS[deletion]()

    assert points(store) == left


def test_deleting_by_metadata_needs_no_embedding_service(store, mocker):
    """The silo may have lost it: the matching chunks would be searchable again with a new one."""
    silo = SimpleNamespace(silo_id=SILO_ID, embedding_service=None, vector_db_type="QDRANT")
    mocker.patch.object(silo_service.SiloRepository, "get_by_id", return_value=silo)

    assert DELETIONS["by metadata"]() == 2
    assert points(store) == [3]


INCOMPLETE_FILTERS = [
    {"author": {"$foo": 1}}, {"author": {}}, {"author": {"$in": []}}, {"author": {"$eq": "ana", "$nin": ["b"]}},
    {"author": {"$eq": "ana"}, "id": {"$like": "a"}}, {"author": {"$gt": None}}, {"author": {"$ne": None}},
    {"author": {"$ne": ["ana", "jon"]}}, {"author": {"$in": ["ana", None]}},
    {"n": {"$gt": float("inf")}}, {"n": {"$lt": float("nan")}}, {"n": {"$lt": "NaN"}}, {"n": {"$gte": "1e999"}},
]
VALID_CONDITION = {"key": "metadata.author", "match": {"value": "ana"}}
INCOMPLETE_NATIVE_FILTERS = [
    {"must": []}, {"must": [{}]}, {"must": {}}, {"must": [{"must": []}]}, {"should": [{}], "must": []},
    {"min_should": {"conditions": [], "min_count": 0}}, {"min_should": {"conditions": [VALID_CONDITION], "min_count": 0}},
    {"must": [VALID_CONDITION, {}]}, {"must": [{"key": "metadata.author"}]},
    {"must": [{"key": "metadata.n", "range": {}}]}, {"must": [{"key": "metadata.n", "range": {"gt": float("inf")}}]}, {"must": [{"key": "metadata.author", "match": {"except": []}}]},
]


@pytest.mark.parametrize("filter_metadata", [*INCOMPLETE_FILTERS, *INCOMPLETE_NATIVE_FILTERS], ids=str)
def test_a_filter_that_would_be_partly_ignored_deletes_and_changes_nothing(store, filter_metadata):
    """Ignoring a condition would delete more than was asked for, up to the whole silo."""
    with pytest.raises(ValueError, match="filter"):
        SiloService.delete_docs_by_metadata(SILO_ID, filter_metadata, MagicMock())
    with pytest.raises(ValueError, match="filter"):
        SiloService.update_docs_metadata(SILO_ID, filter_metadata, {"author": "eve"}, MagicMock())

    left = store.client.scroll(COLLECTION)[0]
    assert [point.payload["metadata"]["author"] for point in left] == ["ana", "ana", "jon"]


@pytest.mark.parametrize("filter_metadata", [
    {"must": VALID_CONDITION},
    {"must": [{"must": [VALID_CONDITION]}]},
    {"min_should": {"conditions": [VALID_CONDITION], "min_count": 1}},
    {"must_not": [{"key": "metadata.author", "match": {"value": "jon"}}]},
    {"must": [{"is_empty": {"key": "metadata.gone"}}, VALID_CONDITION]},
], ids=str)
def test_complete_native_filters_still_delete_what_they_match(store, filter_metadata):
    SiloService.delete_docs_by_metadata(SILO_ID, filter_metadata, MagicMock())

    assert points(store) == [3]


def test_reindexing_removes_only_the_old_chunks(store):
    """The new chunks were deleted too, so a reindexed document was no longer found."""
    store.delete_documents_excluding(COLLECTION, ONE_AUTHOR, {"id": "b"})

    assert points(store) == [2, 3]


def test_excluding_keeps_every_clause_of_a_native_filter(store):
    store.delete_documents_excluding(
        COLLECTION, {"min_should": {"conditions": [VALID_CONDITION], "min_count": 1}}, {"id": "a"}
    )

    assert points(store) == [1, 3]


@pytest.mark.parametrize("filter_metadata", INCOMPLETE_FILTERS, ids=str)
def test_pgvector_refuses_the_same_filters_before_any_sql(filter_metadata):
    pg = PGVectorStore(SimpleNamespace(engine=MagicMock()))

    with pytest.raises(ValueError, match="filter"):
        pg.delete_documents(COLLECTION, filter_metadata)
    with pytest.raises(ValueError, match="filter"):
        pg.delete_documents_excluding(COLLECTION, filter_metadata, {"index_batch": "x"})
    with pytest.raises(ValueError, match="filter"):
        pg.update_documents_metadata(COLLECTION, filter_metadata, {"author": "eve"})
    pg.engine.begin.assert_not_called()


def test_pgvector_deletes_by_metadata_without_an_embedding_service():
    pg = PGVectorStore(SimpleNamespace(engine=MagicMock()))

    pg.delete_documents(COLLECTION, ONE_AUTHOR, embedding_service=None)

    pg.engine.begin.assert_called_once()


def test_a_failed_count_is_not_reported_as_nothing_to_delete(store, mocker):
    mocker.patch.object(store.client, "count", side_effect=ConnectionError("down"))

    with pytest.raises(ConnectionError):
        DELETIONS["by metadata"]()

    assert points(store) == [1, 2, 3]


def test_the_public_api_answers_with_an_error(unreachable, mocker):
    mocker.patch.object(public_silos, "validate_api_key_for_app")
    mocker.patch.object(public_silos, "validate_silo_ownership")

    with pytest.raises(HTTPException) as raised:
        asyncio.run(public_silos.delete_docs_by_metadata(
            app_id=1, silo_id=SILO_ID, request=SimpleNamespace(filter_metadata=ONE_AUTHOR), api_key="k",
            db=MagicMock(),
        ))

    assert raised.value.status_code >= 400


def test_counting_and_checking_stay_tolerant(unreachable):
    """Searches, counts and the deletion of a whole silo go on without the store."""
    assert SiloService.check_silo_collection_exists(SILO_ID, MagicMock()) is False
    assert SiloService.count_docs_in_silo(SILO_ID, MagicMock()) == 0
    assert SiloService.count_docs_with_filter(SILO_ID, ONE_AUTHOR, MagicMock()) == 0


def pgvector(error):
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.execute.side_effect = error
    return PGVectorStore(SimpleNamespace(engine=engine))


def test_pgvector_tables_that_were_never_created_hold_nothing():
    missing = pgvector(ProgrammingError("SELECT", {}, SimpleNamespace(pgcode="42P01")))

    assert missing.collection_exists(COLLECTION) is False
    assert missing.count_documents(COLLECTION) == 0


def test_pgvector_reports_other_database_errors():
    down = pgvector(OperationalError("SELECT", {}, SimpleNamespace(pgcode="08006")))

    with pytest.raises(OperationalError):
        down.collection_exists(COLLECTION)
    with pytest.raises(OperationalError):
        down.count_documents(COLLECTION)
