"""Unit tests for QdrantStore._translate_pgvector_filter_to_qdrant.

Covers the $in → MatchAny translation and regression guards for pre-existing
operators. All tests are pure-Python — no Qdrant server, no I/O.
"""

import logging
import math
from unittest.mock import MagicMock, patch

import pytest


TRANSLATOR_LOGGER = "tools.vector_stores.qdrant_store"


def _make_store():
    with patch("qdrant_client.QdrantClient"), patch("langchain_qdrant.QdrantVectorStore"):
        from tools.vector_stores.qdrant_store import QdrantStore

        store = QdrantStore.__new__(QdrantStore)
        store.url = "http://localhost:6333"
        store.api_key = None
        store.prefer_grpc = False
        store._QdrantVectorStore = MagicMock()
        store.client = MagicMock()
        return store


class TestTranslatePGVectorFilterToQdrant:

    def setup_method(self):
        self.store = _make_store()

    def test_in_produces_must_with_match_any(self):
        """$in translates to a must clause with match.any."""
        result = self.store._translate_pgvector_filter_to_qdrant(
            {"campo": {"$in": ["a", "b"]}}
        )
        assert "must" in result
        assert len(result["must"]) == 1
        condition = result["must"][0]
        assert condition["key"] == "metadata.campo"
        assert condition["match"] == {"any": ["a", "b"]}

    def test_in_empty_list_matches_nothing_with_warning(self, caplog):
        """Nothing is in an empty $in list; a WARNING is logged."""
        with caplog.at_level(logging.WARNING, logger=TRANSLATOR_LOGGER):
            result = self.store._translate_pgvector_filter_to_qdrant(
                {"campo": {"$in": []}}
            )
        assert result == {"must": [{"has_id": []}]}
        assert any("campo" in r.message for r in caplog.records)

    def test_in_combined_with_eq(self):
        """$in and $eq in the same filter are both translated."""
        result = self.store._translate_pgvector_filter_to_qdrant(
            {
                "category": {"$in": ["tech", "science"]},
                "active": {"$eq": True},
            }
        )
        assert "must" in result
        must = result["must"]

        # Locate each condition by key; a boolean is also matched as stored text
        by_key = {c["key"]: c for c in must if "key" in c}
        assert by_key["metadata.category"]["match"] == {"any": ["tech", "science"]}

        (either,) = [c["should"] for c in must if "should" in c]
        assert {c["key"] for c in either} == {"metadata.active"}
        assert [c["match"] for c in either] == [{"value": True}, {"any": ["true", "True"]}]

    def test_in_condition_goes_into_must_and_not_must_not(self):
        """$in is placed in must (not must_not)."""
        result = self.store._translate_pgvector_filter_to_qdrant(
            {"tag": {"$in": ["x"]}}
        )
        assert len(result.get("must", [])) == 1
        assert result.get("must_not", []) == []

    def test_in_non_list_value_matches_nothing_with_warning(self, caplog):
        """$in with a non-list value matches nothing; a WARNING is logged."""
        with caplog.at_level(logging.WARNING, logger=TRANSLATOR_LOGGER):
            result = self.store._translate_pgvector_filter_to_qdrant(
                {"campo": {"$in": "not_a_list"}}
            )
        assert result == {"must": [{"has_id": []}]}
        assert any("campo" in r.message for r in caplog.records)

    def test_eq_still_produces_match_value(self):
        result = self.store._translate_pgvector_filter_to_qdrant(
            {"status": {"$eq": "published"}}
        )
        assert result["must"][0] == {
            "key": "metadata.status",
            "match": {"value": "published"},
        }

    def test_ne_produces_must_not_match_value(self):
        result = self.store._translate_pgvector_filter_to_qdrant(
            {"status": {"$ne": "draft"}}
        )
        assert result.get("must", []) == []
        assert result["must_not"][0] == {
            "key": "metadata.status",
            "match": {"value": "draft"},
        }

    def test_range_operator_gte_unaffected(self):
        result = self.store._translate_pgvector_filter_to_qdrant(
            {"year": {"$gte": 2020}}
        )
        assert result["must"][0] == {
            "key": "metadata.year",
            "range": {"gte": 2020},
        }

    def test_plain_equality_shorthand_unaffected(self):
        """{"field": value} shorthand without operator dict still works."""
        result = self.store._translate_pgvector_filter_to_qdrant({"type": "article"})
        assert result["must"][0] == {
            "key": "metadata.type",
            "match": {"value": "article"},
        }

    def test_unknown_operator_skipped_with_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger=TRANSLATOR_LOGGER):
            result = self.store._translate_pgvector_filter_to_qdrant(
                {"field": {"$regex": ".*"}}
            )
        assert result.get("must", []) == []
        assert any("$regex" in r.message for r in caplog.records)


class TestBuildQdrantFilterWithIn:

    def setup_method(self):
        self.store = _make_store()

    def test_in_filter_produces_filter_object_with_match_any(self):
        from qdrant_client.models import FieldCondition, Filter, MatchAny

        qdrant_filter = self.store._build_qdrant_filter(
            {"category": {"$in": ["news", "blog"]}}
        )

        assert isinstance(qdrant_filter, Filter)
        assert len(qdrant_filter.must) == 1

        condition = qdrant_filter.must[0]
        assert isinstance(condition, FieldCondition)
        assert condition.key == "metadata.category"
        assert isinstance(condition.match, MatchAny)
        assert set(condition.match.any) == {"news", "blog"}

    def test_empty_in_filter_matches_nothing(self, caplog):
        """An empty $in list must not turn into no filter at all."""
        with caplog.at_level(logging.WARNING, logger=TRANSLATOR_LOGGER):
            qdrant_filter = self.store._build_qdrant_filter(
                {"category": {"$in": []}}
            )
        (condition,) = qdrant_filter.must
        assert condition.has_id == []
        assert any("category" in r.message for r in caplog.records)


def _leaves(translated):
    """Every field condition of a translated filter, however it is nested."""
    for clause in ("must", "must_not", "should"):
        for condition in translated.get(clause, []):
            yield from (_leaves(condition) if "should" in condition else [condition])


class TestNumberListsStayCheap:
    """A range is evaluated per point and per number, so only short lists may have them."""

    def setup_method(self):
        from tools.vector_stores.qdrant_store import QdrantStore

        self.store = QdrantStore.__new__(QdrantStore)

    def _translate(self, condition):
        return list(_leaves(self.store._translate_pgvector_filter_to_qdrant({"resource_id": condition})))

    @pytest.mark.parametrize("values", [list(range(1000)), [str(n) for n in range(1000)]], ids=["ints", "texts"])
    def test_a_long_list_yields_two_conditions(self, values):
        conditions = self._translate({"$in": values})

        texts, integers = [c["match"]["any"] for c in conditions]
        assert len(conditions) == 2 and integers == list(range(1000))
        assert {"0", "999"} <= set(texts) and len(texts) <= 2000

    def test_a_repeated_value_is_not_repeated(self):
        assert len(self._translate({"$in": [True, 2.5] * 500})) == 3  # a range, a boolean and the texts

    def test_a_short_list_also_finds_whole_numbers_stored_as_floats(self):
        conditions = self._translate({"$in": list(range(10))})

        assert [c["range"]["gte"] for c in conditions if "range" in c] == list(range(10))
        assert list(range(10)) in [c["match"].get("any") for c in conditions if "match" in c]

    @pytest.mark.parametrize("size, ranges", [(11, 11), (50, 50), (51, 0)])
    def test_float_values_keep_their_ranges_in_longer_lists(self, size, ranges):
        """Values of a float field are stored as floats, which ``match`` cannot find."""
        conditions = self._translate({"$in": [float(n) for n in range(size)]})

        assert [c["range"]["gte"] for c in conditions if "range" in c] == list(range(ranges))
        assert len([c for c in conditions if "match" in c]) == 2  # the texts and the integers

    def test_integers_stop_at_ten_even_among_floats(self):
        conditions = self._translate({"$in": [1.0, *range(100, 111)]})

        assert [c["range"]["gte"] for c in conditions if "range" in c] == [1]

    @pytest.mark.parametrize("value", [5, "5", 2 ** 60, 8876115489197783])
    def test_an_excluded_integer_has_its_match_and_its_range(self, value):
        conditions = self._translate({"$ne": value})
        number = int(value)

        (excluded,) = [c["range"] for c in conditions if "range" in c]
        if abs(number) <= 2 ** 53 // 10:
            assert excluded == {"gte": number, "lte": number}
        else:  # the server may read such a limit, or the stored float, a little off
            margin = 8 * math.ulp(number)
            assert excluded == {"gte": number - margin, "lte": number + margin}
            assert excluded["gte"] < excluded["lte"]
        assert number in [c["match"].get("value") for c in conditions if "match" in c]

    @pytest.mark.parametrize("value", [8876115489197783, 8606967349890028, 2 ** 53 // 10 + 1, 2 ** 53, -(2 ** 60)])
    @pytest.mark.parametrize("op", ["$eq", "$in"])
    def test_a_large_integer_is_only_matched_exactly(self, op, value):
        """A range around it could reach its neighbour, which the server would then return or delete."""
        conditions = self._translate({op: [value] if op == "$in" else value})

        assert not any("range" in c for c in conditions)
        assert {"key": "metadata.resource_id", "match": {"value": value}} in conditions

    @pytest.mark.parametrize("value", [12345, 2 ** 53 // 10, -(2 ** 53 // 10)])
    def test_a_smaller_integer_also_has_its_range(self, value):
        conditions = self._translate({"$eq": value})

        assert {"key": "metadata.resource_id", "range": {"gte": value, "lte": value}} in conditions
        assert {"key": "metadata.resource_id", "match": {"value": value}} in conditions

    @pytest.mark.parametrize("value", [2.5, 5.5219107082226114e-09, 3.1499214762227436e-09, -0.1])
    def test_only_an_excluded_decimal_has_a_wider_range(self, value):
        (found,) = [c["range"] for c in self._translate({"$eq": value}) if "range" in c]
        (excluded,) = [c["range"] for c in self._translate({"$ne": value}) if "range" in c]

        assert found == {"gte": value, "lte": value}
        assert excluded["gte"] < value < excluded["lte"]
        assert excluded["lte"] - excluded["gte"] <= 16 * math.ulp(value)

    def test_an_integer_the_server_cannot_match_is_not_sent_to_match(self):
        assert not any(isinstance(c.get("match", {}).get("value"), int) for c in self._translate({"$ne": 10 ** 20}))
        assert not any(isinstance(c.get("match", {}).get("value"), int) for c in self._translate({"$eq": 10 ** 20}))


class TestSearchSimilarDocumentsFilterTranslation:
    """search_similar_documents translates filter dicts to models.Filter before calling the store."""

    def setup_method(self):
        self.store = _make_store()

    def _make_vector_store_mock(self):
        vs_mock = MagicMock()
        self.store._get_vector_store = MagicMock(return_value=vs_mock)
        return vs_mock

    def test_similarity_search_passes_filter_object_for_in(self):
        """similarity search branch: filter= receives a models.Filter, not a dict."""
        from qdrant_client.models import Filter

        vs_mock = self._make_vector_store_mock()
        vs_mock.similarity_search_with_score.return_value = []

        self.store.search_similar_documents(
            collection_name="test_col",
            query="hello",
            filter_metadata={"tag": {"$in": ["a", "b"]}},
            k=3,
            search_type="similarity",
        )

        call_kwargs = vs_mock.similarity_search_with_score.call_args
        passed_filter = call_kwargs.kwargs.get("filter") or call_kwargs.args[2] if call_kwargs.args and len(call_kwargs.args) > 2 else call_kwargs.kwargs.get("filter")
        assert isinstance(passed_filter, Filter), (
            f"Expected models.Filter, got {type(passed_filter)}"
        )

    def test_similarity_score_threshold_passes_filter_object(self):
        """similarity_score_threshold branch also receives a models.Filter."""
        from qdrant_client.models import Filter

        vs_mock = self._make_vector_store_mock()
        vs_mock.similarity_search_with_relevance_scores.return_value = []

        self.store.search_similar_documents(
            collection_name="test_col",
            query="hello",
            filter_metadata={"tag": {"$in": ["a", "b"]}},
            k=3,
            search_type="similarity_score_threshold",
            score_threshold=0.7,
        )

        call_kwargs = vs_mock.similarity_search_with_relevance_scores.call_args
        passed_filter = call_kwargs.kwargs.get("filter")
        assert isinstance(passed_filter, Filter), (
            f"Expected models.Filter, got {type(passed_filter)}"
        )

    def test_mmr_search_passes_filter_object(self):
        """MMR branch also receives a models.Filter."""
        from qdrant_client.models import Filter

        vs_mock = self._make_vector_store_mock()
        vs_mock.max_marginal_relevance_search.return_value = []

        self.store.search_similar_documents(
            collection_name="test_col",
            query="hello",
            filter_metadata={"tag": {"$in": ["a", "b"]}},
            k=3,
            search_type="mmr",
        )

        call_kwargs = vs_mock.max_marginal_relevance_search.call_args
        passed_filter = call_kwargs.kwargs.get("filter")
        assert isinstance(passed_filter, Filter), (
            f"Expected models.Filter, got {type(passed_filter)}"
        )

    def test_none_filter_passes_through_as_none(self):
        """When filter_metadata is None, None is forwarded (no crash)."""
        vs_mock = self._make_vector_store_mock()
        vs_mock.similarity_search_with_score.return_value = []

        self.store.search_similar_documents(
            collection_name="test_col",
            query="hello",
            filter_metadata=None,
            k=3,
        )

        call_kwargs = vs_mock.similarity_search_with_score.call_args
        passed_filter = call_kwargs.kwargs.get("filter")
        assert passed_filter is None


class TestGetRetrieverFilterTranslation:
    """get_retriever must translate a dict filter in search_params before as_retriever."""

    def setup_method(self):
        self.store = _make_store()

    def _make_vector_store_mock(self):
        vs_mock = MagicMock()
        self.store._get_vector_store = MagicMock(return_value=vs_mock)
        return vs_mock

    def test_retriever_translates_filter_dict_in_search_params(self):
        """as_retriever must receive search_kwargs with a models.Filter, not a raw dict."""
        from qdrant_client.models import Filter

        vs_mock = self._make_vector_store_mock()
        vs_mock.as_retriever.return_value = MagicMock()

        self.store.get_retriever(
            collection_name="test_col",
            search_params={"k": 4, "filter": {"tag": {"$in": ["x", "y"]}}},
        )

        call_kwargs = vs_mock.as_retriever.call_args
        search_kwargs = call_kwargs.kwargs.get("search_kwargs") or {}
        passed_filter = search_kwargs.get("filter")
        assert isinstance(passed_filter, Filter), (
            f"Expected models.Filter in search_kwargs['filter'], got {type(passed_filter)}"
        )

    def test_retriever_no_filter_in_search_params_passes_unchanged(self):
        """search_params without a filter key are forwarded as-is."""
        vs_mock = self._make_vector_store_mock()
        vs_mock.as_retriever.return_value = MagicMock()

        self.store.get_retriever(
            collection_name="test_col",
            search_params={"k": 5},
        )

        call_kwargs = vs_mock.as_retriever.call_args
        search_kwargs = call_kwargs.kwargs.get("search_kwargs") or {}
        assert search_kwargs.get("k") == 5
        assert "filter" not in search_kwargs

    def test_retriever_none_search_params_uses_default_as_retriever(self):
        """When search_params is None, as_retriever is called without search_kwargs."""
        vs_mock = self._make_vector_store_mock()
        vs_mock.as_retriever.return_value = MagicMock()

        self.store.get_retriever(collection_name="test_col", search_params=None)

        call_kwargs = vs_mock.as_retriever.call_args
        assert "search_kwargs" not in call_kwargs.kwargs


class TestNativeFilterOfDeletionsIsComplete:
    """A native filter whose conditions came out null or empty must not delete by the other clauses alone."""

    CONDITION = {"key": "metadata.owner", "match": {"value": "x"}}

    @pytest.mark.parametrize("native", [
        {"must": [], "must_not": [CONDITION]},
        {"must": [CONDITION], "should": None},
        {"must": [CONDITION, None]},
        {"must": [{"must": []}], "must_not": [CONDITION]},
    ])
    def test_refused(self, native):
        with pytest.raises(ValueError):
            _make_store()._build_complete_filter(native)

    def test_a_complete_one_is_built(self):
        assert _make_store()._build_complete_filter({"must": [self.CONDITION], "should": []}).must
