"""Fixed filters and delete/count by metadata mean the same in PGVector (real) and Qdrant (in memory).

One definition in every path. A value equals another also when stored with another JSON type (5, 5.0, "5"; true,
"true"), a list field matches by any element, ``$ne`` never matches a document without the field or with an excluded
element, ranges match numbers and ISO dates (as instants) only.
"""

import json
from types import SimpleNamespace

import pytest
from db.database import db as database
from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding
from models.agent import Agent
from services.agent_service import AgentService
from services.metadata_values_cache_service import MetadataValuesCacheService
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine
from tools.vector_stores.metadata_filters import FixedFilterError, build_fixed_filter
from tools.vector_stores.pgvector_store import PGVectorStore
from tools.vector_stores.qdrant_store import QdrantStore

from tests.integration.tools._agent_silo_support import build, make_agent, make_silo, runtime, search, search_tools

pytestmark = pytest.mark.integration

COLLECTION = "claude_filter_meaning"


def _index(store, collection, documents):
    """Index ``{content: metadata}`` into a collection, which Qdrant needs created first."""
    if isinstance(store, QdrantStore):
        from qdrant_client import models

        if not store.client.collection_exists(collection):
            store.client.create_collection(
                collection, vectors_config=models.VectorParams(size=8, distance=models.Distance.COSINE)
            )
    store.index_documents(
        collection,
        [Document(page_content=name, metadata={**metadata, "n": name}) for name, metadata in documents.items()],
    )


@pytest.fixture(params=["PGVECTOR", "QDRANT"])
async def store(request, monkeypatch):
    backend = request.param
    monkeypatch.setattr(
        f"tools.vector_stores.{backend.lower()}_store.get_embeddings_model",
        lambda service: DeterministicFakeEmbedding(size=8),
    )
    MetadataValuesCacheService._reset_for_testing()  # silo ids repeat across tests
    if backend == "PGVECTOR":
        store = PGVectorStore(database)
        store.delete_collection(COLLECTION)
    else:
        from langchain_qdrant import QdrantVectorStore
        from qdrant_client import QdrantClient

        store = QdrantStore.__new__(QdrantStore)
        store.client = QdrantClient(":memory:")
        store._QdrantVectorStore = QdrantVectorStore
    yield store
    store.delete_collection(COLLECTION)
    MetadataValuesCacheService._reset_for_testing()
    await database._async_engine.dispose()  # its connections belong to this test's event loop


async def _retrieved(store, filter_metadata):
    """What the agent's search tool gets: the async retriever, as in a turn."""
    params = {"k": 50, "filter": filter_metadata}
    retriever = store.get_retriever(COLLECTION, None, params, use_async=True, search_type="similarity")
    assert params == {"k": 50, "filter": filter_metadata}  # the caller's parameters are not changed
    return {document.page_content for document in await retriever.ainvoke("q")}


async def _matching(store, filter_metadata):
    """The documents every reading path selects for a filter; they must all agree."""
    found = await _retrieved(store, filter_metadata)
    plain = store.search_similar_documents(COLLECTION, "q", filter_metadata=filter_metadata, k=50)
    values = store.get_distinct_metadata_values(
        COLLECTION, "n", filter_metadata=filter_metadata, raise_errors=True
    )
    assert {document.page_content for document in plain} == found, "plain search"
    assert set(values) == found, "value listing"
    assert store.count_documents(COLLECTION, filter_metadata) == len(found), "count"
    return found


async def _assert_selects_everywhere(store, documents, filter_metadata, expected):
    _index(store, COLLECTION, documents)
    assert await _matching(store, filter_metadata) == expected

    store.delete_documents(COLLECTION, filter_metadata)

    assert store.count_documents(COLLECTION) == len(documents) - len(expected)


# ---------------------------------------------------------------- equality

VALUES = {name: {"x": value} for name, value in {
    "int": 1, "float": 1.0, "text": "1", "two": 2, "five": 5, "five-float": 5.0, "five-text": "5",
    "with-one": [1, 2], "with-one-text": ["1"], "without-one": [2, 3],
    "conf": "confidential", "conf-list": ["confidential", "hr"], "conf-only": ["confidential"], "hr": ["hr"],
    "null": None, "empty": [],
}.items()} | {"missing": {}}
PRESENT = set(VALUES) - {"null", "empty", "missing"}
ONES = {"int", "float", "text", "with-one", "with-one-text"}
FIVES = {"five", "five-float", "five-text"}
CONFIDENTIAL = {"conf", "conf-list", "conf-only"}
EQUALITY_CASES = [
    pytest.param({"$ne": "confidential"}, PRESENT - CONFIDENTIAL, id="ne-text"),
    pytest.param({"$ne": 1}, PRESENT - ONES, id="ne-int"),
    pytest.param({"$ne": 1.0}, PRESENT - ONES, id="ne-float"),
    pytest.param({"$ne": "1"}, PRESENT - ONES, id="ne-number-as-text"),
    pytest.param({"$ne": "5"}, PRESENT - FIVES, id="ne-five-as-text"),
    pytest.param({"$eq": 1}, ONES, id="eq-int"),
    pytest.param({"$eq": "1"}, ONES, id="eq-number-as-text"),
    pytest.param({"$eq": 5.0}, FIVES, id="eq-float"),
    pytest.param({"$eq": "confidential"}, CONFIDENTIAL, id="eq-text"),
    pytest.param({"$in": [5, "confidential"]}, FIVES | CONFIDENTIAL, id="in-mixed"),
    pytest.param({"$in": [2.0]}, {"two", "with-one", "without-one"}, id="in-float"),
    pytest.param({"$in": ["confidential", "hr"]}, CONFIDENTIAL | {"hr"}, id="in-texts"),
    pytest.param(2, {"two", "with-one", "without-one"}, id="plain-value"),
    pytest.param({"$eq": 2, "$ne": 1}, {"two", "without-one"}, id="two-operators-on-a-field"),
    pytest.param({"$gt": 2}, {"five", "five-float", "without-one"}, id="gt-numbers-only"),
    pytest.param({"$gte": 1, "$lte": 1}, {"int", "float", "with-one"}, id="between-numbers"),
]


# 2^53 + 1: a float rounds it to 2^53.
UNROUNDABLE = 9007199254740993


@pytest.mark.parametrize("value", [UNROUNDABLE, str(UNROUNDABLE), f"{UNROUNDABLE}.0"], ids=["int", "text", "dotted"])
@pytest.mark.parametrize("operator, expected", [("$eq", {"it"}), ("$ne", {"far"}), ("$in", {"it"})])
async def test_a_fixed_filter_on_a_float_field_does_not_round_a_whole_number(store, operator, expected, value):
    definition = SimpleNamespace(fields=[{"name": "x", "type": "float"}])
    backend = "QDRANT" if isinstance(store, QdrantStore) else "PGVECTOR"
    built = build_fixed_filter(
        [{"field": "x", "op": operator, "value": [value] if operator == "$in" else value}], definition, backend
    )

    documents = {"it": {"x": UNROUNDABLE}, "far": {"x": UNROUNDABLE + 10**6}}
    await _assert_selects_everywhere(store, documents, built, expected)


@pytest.mark.parametrize("condition, expected", EQUALITY_CASES)
async def test_equality_means_the_same_in_every_path(store, condition, expected):
    await _assert_selects_everywhere(store, VALUES, {"x": condition}, expected)


@pytest.mark.parametrize("excluded", [7.246911876053861e+19, int(7.246911876053861e+19), str(int(7.246911876053861e+19))])
async def test_ne_leaves_out_a_large_number_stored_as_a_float(store, excluded):
    """An id column can arrive as floats, which are written with fewer digits than the integer has."""
    documents = {"large": {"x": 7.246911876053861e+19}, "other": {"x": 3.5e+18}, "small": {"x": 5}}

    await _assert_selects_everywhere(store, documents, {"x": {"$ne": excluded}}, {"other", "small"})


async def test_eq_finds_a_large_number_stored_as_a_float_in_pgvector(store):
    if isinstance(store, QdrantStore):
        pytest.skip("Qdrant would need a range, which can reach the neighbour of a large integer")
    documents = {"large": {"x": 7.246911876053861e+19}, "other": {"x": 3.5e+18}}

    await _assert_selects_everywhere(store, documents, {"x": {"$eq": 7.246911876053861e+19}}, {"large"})


BOOLEANS = {name: {"b": value} for name, value in {
    "yes": True, "yes-text": "true", "yes-title": "True", "yes-list": [True], "no": False, "no-text": "false",
}.items()} | {"missing": {}}
YES = {"yes", "yes-text", "yes-title", "yes-list"}
NO = {"no", "no-text"}


@pytest.mark.parametrize("condition, expected", [
    pytest.param({"$eq": True}, YES, id="eq"),
    pytest.param({"$eq": "true"}, YES - {"yes-title"}, id="eq-as-text"),
    pytest.param({"$in": ["True"]}, {"yes", "yes-title", "yes-list"}, id="in-as-title-text"),
    pytest.param({"$ne": True}, NO, id="ne"), pytest.param({"$ne": "false"}, YES, id="ne-as-text"),
    pytest.param({"$in": [False]}, NO, id="in"), pytest.param({"$in": [True, False]}, YES | NO, id="in-both"),
])
async def test_booleans_mean_the_same_in_every_path(store, condition, expected):
    await _assert_selects_everywhere(store, BOOLEANS, {"b": condition}, expected)


async def test_conditions_on_two_fields_are_both_required(store):
    documents = {"both": {"s": "b", "x": 1}, "one": {"s": "b", "x": 5}, "none": {"s": "a", "x": 5}, "half": {"s": "b"}}

    await _assert_selects_everywhere(store, documents, {"s": {"$ne": "a"}, "x": {"$ne": 5}}, {"both"})


async def test_filters_with_logical_operators_and_non_scalar_values(store):
    """Public searches can send these; nothing is widened by a value that cannot be compared."""
    documents = {"a": {"x": "a"}, "b": {"x": "b"}, "list": {"x": ["a", "b"]}, "missing": {}}
    _index(store, COLLECTION, documents)

    for condition in ({"$ne": ["a"]}, {"$eq": ["a", "b"]}, {"$eq": None}, {"$in": [None]}):
        assert await _retrieved(store, {"x": condition}) == set(), condition
    assert await _retrieved(store, {"x": {"$ne": None}}) == {"a", "b", "list"}
    if isinstance(store, QdrantStore):
        return  # no $or / $not
    either = {"$or": [{"x": {"$eq": "a"}}, {"x": {"$eq": "b"}}]}
    assert await _retrieved(store, either) == {"a", "b", "list"}
    assert await _retrieved(store, {"$not": {"x": {"$eq": "a"}}}) == {"b", "missing"}
    assert await _retrieved(store, {"x": {"$like": "a"}}) == {"a"}


async def test_a_long_list_finds_no_more_than_a_short_one(store):
    """Above ten values Qdrant may miss whole numbers stored as floats (its server does, the in-memory mode does
    not); PostgreSQL never does."""
    documents = {name: {"x": value} for name, value in {
        "int": 1, "float": 1.0, "text": "2.0", "list": [3], "float-list": [4.0], "other": 99,
    }.items()}
    _index(store, COLLECTION, documents)
    found = {"int", "float", "text", "list", "float-list"}

    assert await _matching(store, {"x": {"$in": [1, 2, 3, 4]}}) == found
    long_list = {"x": {"$in": list(range(1, 20))}}
    result = await _matching(store, long_list)
    assert found - {"float", "float-list"} <= result <= found
    if not isinstance(store, QdrantStore):
        assert result == found

    store.delete_documents(COLLECTION, long_list)
    assert store.count_documents(COLLECTION) == len(documents) - len(result)
    assert await _matching(store, {"x": {"$ne": 99}}) == set(documents) - result - {"other"}


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
async def test_a_deletion_excluding_a_number_that_is_not_finite_is_refused(store, value):
    documents = {"a": {"x": 1}, "b": {"x": 2}}
    _index(store, COLLECTION, documents)

    for condition in ({"$ne": value}, {"$in": [value]}, value):
        with pytest.raises(ValueError):
            store.delete_documents(COLLECTION, {"x": condition})
        with pytest.raises(ValueError):
            store.update_documents_metadata(COLLECTION, {"x": condition}, {"y": 1})

    assert store.count_documents(COLLECTION) == len(documents)


async def test_an_empty_or_non_list_in_selects_nothing_in_any_path(store):
    _index(store, COLLECTION, {"a": {"x": 1}, "b": {"x": "a"}, "missing": {}})

    for value in ([], "a", None):
        assert await _matching(store, {"x": {"$in": value}}) == set(), value
        with pytest.raises(ValueError):
            store.delete_documents(COLLECTION, {"x": {"$in": value}})

    assert store.count_documents(COLLECTION) == 3


SPELLINGS = {"one": {"x": "1"}, "decimal": {"x": "1.0"}, "int": {"x": 1}, "float": {"x": 1.0}, "other": {"x": "1.00"}}
NUMBERS = {"int", "float"}


@pytest.mark.parametrize("condition, expected", [
    pytest.param({"$eq": "1.0"}, NUMBERS | {"decimal"}, id="eq-decimal-text"),
    pytest.param({"$eq": "1"}, NUMBERS | {"one"}, id="eq-whole-text"),
    pytest.param({"$in": ["1.0"]}, NUMBERS | {"decimal"}, id="in-decimal-text"),
    pytest.param({"$eq": 1}, NUMBERS | {"one", "decimal"}, id="eq-number"),
    pytest.param({"$ne": "1.0"}, {"other"}, id="ne-decimal-text"),
    pytest.param({"$ne": "1"}, {"other"}, id="ne-whole-text"),
    pytest.param({"$ne": 1}, {"other"}, id="ne-number"),
])
async def test_text_finds_its_own_spelling_and_an_exclusion_leaves_out_every_one(store, condition, expected):
    await _assert_selects_everywhere(store, SPELLINGS, {"x": condition}, expected)


BIG = 1000000000000000001


@pytest.mark.parametrize("condition, expected", [
    pytest.param({"$eq": str(BIG)}, {"number", "text"}, id="eq-text"),
    pytest.param({"$ne": str(BIG)}, {"next", "previous"}, id="ne-text"),
    pytest.param({"$eq": BIG}, {"number", "text"}, id="eq"),
    pytest.param({"$in": [BIG, 8876115489197783]}, {"number", "text", "sixteen"}, id="in"),
    pytest.param({"$eq": 8876115489197783}, {"sixteen"}, id="eq-sixteen-digits"),
])
async def test_a_long_id_is_not_taken_for_its_neighbour(store, condition, expected):
    documents = {name: {"x": value} for name, value in {
        "number": BIG, "text": str(BIG), "next": BIG + 100000, "previous": BIG - 100000,
        "sixteen": 8876115489197783, "beside": 8876115489197782,
    }.items()}
    if "$ne" in condition:
        documents = {name: v for name, v in documents.items() if name not in ("sixteen", "beside")}

    await _assert_selects_everywhere(store, documents, {"x": condition}, expected)


@pytest.mark.parametrize("value", [5.5219107082226114e-09, 3.1499214762227436e-09, 2.5])
async def test_a_decimal_is_left_out_by_its_own_exclusion(store, value):
    documents = {"same": {"x": value}, "other": {"x": value * 2}}

    await _assert_selects_everywhere(store, documents, {"x": {"$ne": value}}, {"other"})


async def test_ne_leaves_out_values_that_cannot_be_compared(store):
    if isinstance(store, QdrantStore):
        pytest.skip("Qdrant has no condition on the type of a value: an object or nested list is not equal to one")
    documents = {
        "plain": {"x": "a"}, "list": {"x": ["a", 1]}, "object": {"x": {"k": "v"}}, "empty-object": {"x": {}},
        "nested": {"x": [["v"]]}, "objects": {"x": ["a", {"k": "v"}]},
    }

    await _assert_selects_everywhere(store, documents, {"x": {"$ne": "v"}}, {"plain", "list"})


async def test_a_list_of_a_thousand_ids_is_not_compared_value_by_value(store):
    """A statement timeout that a lookup per row meets with room to spare, and a comparison per value does not."""
    if isinstance(store, QdrantStore):
        pytest.skip("Qdrant's cost is the number of conditions, checked in test_qdrant_filter_translator.py")
    _index(store, COLLECTION, {str(i): {"resource_id": i} for i in range(5000)})
    limit = "-c statement_timeout=1500"
    engine = create_engine(database.engine.url, connect_args={"options": limit})
    async_engine = create_async_engine(database._async_engine.url, connect_args={"options": limit})
    limited = PGVectorStore(SimpleNamespace(engine=engine, _async_engine=async_engine))
    long_list = {"resource_id": {"$in": list(range(1000))}}
    try:
        assert limited.count_documents(COLLECTION, long_list) == 1000
        assert await _retrieved(limited, long_list) <= {str(i) for i in range(1000)}
        assert len(limited.search_similar_documents(COLLECTION, "q", filter_metadata=long_list, k=5)) == 5
        limited.delete_documents(COLLECTION, long_list)
        assert limited.count_documents(COLLECTION) == 4000
    finally:
        engine.dispose()
        await async_engine.dispose()


async def test_a_deletion_can_name_more_ids_than_a_statement_takes_parameters(store):
    _index(store, COLLECTION, {"kept": {"resource_id": -1}, "first": {"resource_id": 0}, "last": {"resource_id": 29999}})

    store.delete_documents(COLLECTION, {"resource_id": {"$in": list(range(30_000))}})

    assert store.count_documents(COLLECTION) == 1


# ---------------------------------------------------------------- whatever a fixed filter accepts runs

# declared type -> (stored value, value of the filter)
TYPES = {
    "str": ("abc", "abc"), "int": (5, 5), "integer": (5, "5"), "float": (2.5, 2.5), "number": (2.0, 2),
    "bool": (True, True), "boolean": (True, "yes"), "date": ("2024-03-01", "2024-03-01"),
    "list": (["a", "b"], "a"), "dict": ("a", "a"), "parser": ("a", "a"),
}
RANGES = ("$gt", "$gte", "$lt", "$lte")
NUMERIC = ("int", "integer", "float", "number")


async def test_every_accepted_operator_and_type_runs(store):
    backend = "QDRANT" if isinstance(store, QdrantStore) else "PGVECTOR"
    fields = {f"f_{kind}": kind for kind in TYPES} | {
        "my field": "str", "año": "int", "file-type": "date", "a:b": "str", "it's": "int",
    }
    definition = SimpleNamespace(fields=[{"name": name, "type": kind} for name, kind in fields.items()])
    document = {"all": {name: TYPES[kind][0] for name, kind in fields.items()}}
    _index(store, COLLECTION, document)

    for name, kind in fields.items():
        value = TYPES[kind][1]
        for op in ("$eq", "$ne", "$in", *RANGES):
            where = (name, kind, op)
            clause = {"field": name, "op": op, "value": [value] if op == "$in" else value}
            accepted = op not in RANGES or kind in NUMERIC or kind == "date"
            if not accepted:
                with pytest.raises(FixedFilterError):
                    build_fixed_filter([clause], definition, backend)
                continue
            built = build_fixed_filter([clause], definition, backend)
            expected = {"all"} if op in ("$eq", "$in", "$gte", "$lte") else set()
            assert await _matching(store, built) == expected, where
            store.delete_documents(COLLECTION, built)
            assert store.count_documents(COLLECTION) == 1 - len(expected), where
            if expected:
                _index(store, COLLECTION, document)


@pytest.mark.parametrize("name", ["a.b", "a[0]", 'say "x"', "back\\slash"])
async def test_a_name_qdrant_reads_as_a_path_is_refused_there(store, name):
    definition = SimpleNamespace(fields=[{"name": name, "type": "str"}])
    clause = {"field": name, "op": "$eq", "value": "v"}

    if isinstance(store, QdrantStore):
        with pytest.raises(FixedFilterError, match="Qdrant"):
            build_fixed_filter([clause], definition, "QDRANT")
        return
    built = build_fixed_filter([clause], definition, "PGVECTOR")
    await _assert_selects_everywhere(store, {"yes": {name: "v"}, "no": {name: "w"}}, built, {"yes"})


# ---------------------------------------------------------------- date ranges

DATED = {
    "old": {"d": "2023-12-31"}, "new": {"d": "2024-01-01"}, "later": {"d": "2024-06-15"},
    "noon": {"d": "2024-01-01T12:00:00Z"},
    "offset": {"d": "2024-01-01T01:00:00+02:00"},  # 23:00 of the day before
    "naive": {"d": "2023-12-31 23:30"},  # no offset: UTC
    "no-such-day": {"d": "2024-02-30"}, "text": {"d": "unknown"}, "number": {"d": 20240101},
    "null": {"d": None}, "missing": {},
    "dates": {"d": ["2023-01-01", "2024-06-01"]},  # any element
}
DATE_CASES = [
    pytest.param({"d": {"$gte": "2024-01-01"}}, {"new", "later", "noon", "dates"}, id="gte-date"),
    pytest.param({"d": {"$gt": "2024-01-01"}}, {"later", "noon", "dates"}, id="gt-date"),
    pytest.param({"d": {"$lt": "2024-01-01"}}, {"old", "offset", "naive", "dates"}, id="lt-date"),
    pytest.param({"d": {"$lte": "2024-01-01"}}, {"old", "new", "offset", "naive", "dates"}, id="lte-date"),
    pytest.param({"d": {"$gte": "2024-01-01T12:00:00"}}, {"later", "noon", "dates"}, id="gte-datetime"),
    pytest.param(
        {"d": {"$gte": "2023-12-31T23:00:00Z", "$lt": "2024-01-02T00:00:00+0000"}},
        {"new", "noon", "offset", "naive", "dates"}, id="between-datetimes",
    ),
]


@pytest.mark.parametrize("filter_metadata, expected", DATE_CASES)
async def test_date_ranges_mean_the_same_in_every_path(store, filter_metadata, expected):
    await _assert_selects_everywhere(store, DATED, filter_metadata, expected)


async def test_a_date_with_nanoseconds_is_read_up_to_microseconds(store):
    if isinstance(store, QdrantStore):
        pytest.skip("Qdrant's in-memory mode reads six fraction digits at most; the server is not available here")
    documents = {"nanos": {"d": "2024-01-01T00:00:00.123456999Z"}}

    await _assert_selects_everywhere(store, documents, {"d": {"$lte": "2024-01-01T00:00:00.123456Z"}}, {"nanos"})


async def test_a_numeric_range_matches_numbers_only_instead_of_failing(store):
    documents = {
        "small": {"x": 1}, "big": {"x": 9}, "list": {"x": [1, 9]}, "text": {"x": "many"}, "digits": {"x": "9"},
        "missing": {},
    }

    await _assert_selects_everywhere(store, documents, {"x": {"$gt": 5}}, {"big", "list"})


# ---------------------------------------------------------------- what the model and the user are told


async def test_only_values_of_documents_the_fixed_filter_allows_are_shown(db, fake_app, store, request):
    backend = request.node.callspec.params["store"]
    silo = make_silo(db, fake_app, "Cases", {"region": "str", "topic": "str", "opened": "date"},
                     vector_db_type=backend)
    fixed = [{"field": "region", "op": "$eq", "value": "eu"},
             {"field": "opened", "op": "$gte", "value": "2024-01-01"}]
    agent = make_agent(db, fake_app, "Scoped", silo, rag_fixed_filters=fixed, exposed_chat_filters=["topic"])
    agent_id, collection = agent.agent_id, f"silo_{silo.silo_id}"
    store.delete_collection(collection)  # the vector tables outlive the test schema
    _index(store, collection, {
        "allowed": {"region": "eu", "topic": "billing", "opened": "2024-03-01"},
        "other-region": {"region": "us", "topic": "merger-secret", "opened": "2024-05-05"},
        "too-old": {"region": "eu", "topic": "layoffs-secret", "opened": "2020-01-01"},
    })

    with runtime(db, real_store=store) as rt:
        (tools,) = await build(db, rt, agent_id)
        (tool,) = search_tools(tools)
        described = tool.description + json.dumps(tool.args_schema.model_json_schema())
        assert "billing" in described and "2024-03-01" in described
        assert "secret" not in described and "2020-01-01" not in described and "2024-05-05" not in described

        content, documents = await search(tool, topic="nothing")  # nothing found: searched again, with a notice
        assert content.startswith("[notice]") and "billing" in content
        assert "secret" not in content
        assert [document.page_content for document in documents] == ["allowed"]

        assert AgentService().get_chat_filter_field_values(db, db.get(Agent, agent_id), "topic") == ["billing"]
    store.delete_collection(collection)
