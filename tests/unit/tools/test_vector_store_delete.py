"""Unit tests for vector store delete_documents with metadata filters."""

from unittest.mock import MagicMock, call, patch

import pytest


class TestQdrantStoreDeleteByFilter:
    """QdrantStore.delete_documents with a metadata-filter dict."""

    def _make_store(self):
        with patch("qdrant_client.QdrantClient"), patch("langchain_qdrant.QdrantVectorStore"):
            from tools.vector_stores.qdrant_store import QdrantStore

            store = QdrantStore.__new__(QdrantStore)
            store.url = "http://localhost:6333"
            store.api_key = None
            store.prefer_grpc = False
            store._QdrantVectorStore = MagicMock()

            mock_client = MagicMock()
            store.client = mock_client

            return store, mock_client

    def test_delete_uses_filter_selector_not_scroll(self):
        """delete_documents calls client.delete with a FilterSelector, not scroll."""
        store, mock_client = self._make_store()

        pgvector_filter = {"resource_id": {"$eq": 42}}
        store.delete_documents("silo_1", ids=pgvector_filter)

        mock_client.scroll.assert_not_called()
        mock_client.delete.assert_called_once()
        call_kwargs = mock_client.delete.call_args
        assert call_kwargs.kwargs.get("collection_name") == "silo_1" or call_kwargs.args[0] == "silo_1"

        from qdrant_client.models import FilterSelector

        points_selector = (
            call_kwargs.kwargs.get("points_selector")
            or (call_kwargs.args[1] if len(call_kwargs.args) > 1 else None)
        )
        assert isinstance(points_selector, FilterSelector), (
            f"Expected FilterSelector, got {type(points_selector)}"
        )

    def test_delete_by_id_list_uses_point_ids_without_building_the_embedding_store(self):
        """Id deletes use the raw client: building the LangChain store embeds a dummy text."""
        from qdrant_client.models import PointIdsList

        store, mock_client = self._make_store()

        with patch.object(store, "_get_vector_store") as get_store:
            store.delete_documents("silo_1", ids=["id-1", "id-2"])

        get_store.assert_not_called()
        selector = mock_client.delete.call_args.kwargs["points_selector"]
        assert isinstance(selector, PointIdsList)
        assert list(selector.points) == ["id-1", "id-2"]

    def test_delete_skips_on_none_filter(self):
        """None filter must not trigger any client call."""
        store, mock_client = self._make_store()

        store.delete_documents("silo_1", ids=None)

        mock_client.delete.assert_not_called()
        mock_client.scroll.assert_not_called()

    def test_delete_excluding_adds_must_not_on_fresh_batch(self):
        """delete_documents_excluding deletes the resource's chunks except the fresh batch."""
        store, mock_client = self._make_store()

        store.delete_documents_excluding(
            "silo_1",
            filter_metadata={"resource_id": {"$eq": 7}},
            exclude={"index_batch": "abc123"},
        )

        mock_client.delete.assert_called_once()
        from qdrant_client.models import FilterSelector

        selector = mock_client.delete.call_args.kwargs["points_selector"]
        assert isinstance(selector, FilterSelector)
        must_not = selector.filter.must_not
        assert any(
            getattr(c, "key", None) == "metadata.index_batch"
            and getattr(getattr(c, "match", None), "value", None) == "abc123"
            for c in must_not
        )


class TestPGVectorStoreDeleteByFilter:
    """PGVectorStore.delete_documents with a metadata-filter dict (native SQL DELETE)."""

    def _make_store(self):
        from tools.vector_stores.pgvector_store import PGVectorStore

        store = PGVectorStore.__new__(PGVectorStore)
        store.db = MagicMock()
        store.async_engine = None

        # engine.begin() context manager yielding a connection that records execute().
        self.mock_conn = MagicMock()
        mock_engine = MagicMock()
        mock_engine.begin.return_value.__enter__.return_value = self.mock_conn
        mock_engine.begin.return_value.__exit__.return_value = False
        store.engine = mock_engine
        return store

    def test_delete_by_filter_issues_single_native_delete(self):
        """A metadata-filter dict runs one DELETE, never an embedding/similarity_search loop."""
        store = self._make_store()

        with patch.object(store, "_get_vector_store") as mock_get_vs:
            store.delete_documents("silo_1", ids={"resource_id": {"$eq": 7}})

        mock_get_vs.assert_not_called()  # no embedding model is built for deletes
        self.mock_conn.execute.assert_called_once()
        sql_arg, params = self.mock_conn.execute.call_args.args
        assert "DELETE FROM langchain_pg_embedding" in str(sql_arg)
        assert params["name"] == "silo_1"
        assert ['7', '"7"', '"7.0"'] in params.values()

    def test_delete_skips_on_empty_filter(self):
        """An empty/None filter must not issue any SQL."""
        store = self._make_store()
        store.delete_documents("silo_1", ids={})
        store.delete_documents("silo_1", ids=None)
        self.mock_conn.execute.assert_not_called()

    def test_delete_by_id_list_uses_langchain_store(self):
        """Direct list deletion still goes through the LangChain wrapper, not SQL."""
        store = self._make_store()
        mock_vs = MagicMock()

        with patch.object(store, "_get_vector_store", return_value=mock_vs):
            store.delete_documents("silo_1", ids=["id-1", "id-2"])

        mock_vs.delete.assert_called_once_with(ids=["id-1", "id-2"])
        self.mock_conn.execute.assert_not_called()

    def test_delete_excluding_keeps_fresh_batch(self):
        """delete_documents_excluding builds an IS DISTINCT FROM guard for the kept batch."""
        store = self._make_store()

        store.delete_documents_excluding(
            "silo_1",
            filter_metadata={"resource_id": {"$eq": 7}},
            exclude={"index_batch": "abc123"},
        )

        self.mock_conn.execute.assert_called_once()
        sql_arg, params = self.mock_conn.execute.call_args.args
        sql = str(sql_arg)
        assert "DELETE FROM langchain_pg_embedding" in sql
        assert "IS DISTINCT FROM" in sql
        assert params["exf0"] == "index_batch"
        assert params["exv0"] == "abc123"

    def test_delete_excluding_requires_filter(self):
        """An empty candidate filter is rejected (would delete the whole collection)."""
        store = self._make_store()
        with pytest.raises(ValueError, match="filter_metadata is required"):
            store.delete_documents_excluding("silo_1", filter_metadata={}, exclude={"index_batch": "x"})


class TestFiltersWithNumbersThatAreNotFinite:
    """Nothing equals them, so ``$ne`` would select every document that has the field."""

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    @pytest.mark.parametrize("condition", [
        lambda v: v, lambda v: {"$eq": v}, lambda v: {"$ne": v}, lambda v: {"$in": [1, v]}, lambda v: {"$gt": v},
    ], ids=["plain", "eq", "ne", "in", "gt"])
    def test_refused_before_deleting_or_updating(self, value, condition):
        from tools.vector_stores.vector_store_interface import check_filter_is_complete

        with pytest.raises(ValueError, match="finite number"):
            check_filter_is_complete({"x": condition(value)})

    def test_text_that_only_looks_like_one_is_still_text(self):
        from tools.vector_stores.vector_store_interface import check_filter_is_complete

        check_filter_is_complete({"name": {"$eq": "nan"}, "unit": {"$in": ["infinity"]}, "code": "1e999"})


class TestPGVectorStoreStrForJsonb:
    """PGVectorStore._str_for_jsonb produces lowercase 'true'/'false' for booleans.

    PostgreSQL's ``->>`` returns JSON booleans as lowercase literals; ``str(True)``
    yields ``'True'`` which would never match.
    """

    def setup_method(self):
        from tools.vector_stores.pgvector_store import PGVectorStore

        self.fn = PGVectorStore._str_for_jsonb

    def test_true_produces_lowercase(self):
        assert self.fn(True) == "true"

    def test_false_produces_lowercase(self):
        assert self.fn(False) == "false"

    def test_integer_unchanged(self):
        assert self.fn(42) == "42"

    def test_string_unchanged(self):
        assert self.fn("hello") == "hello"

    def test_none_produces_none_string(self):
        # None should produce "None" — callers guard against None upstream
        assert self.fn(None) == "None"

    @pytest.mark.parametrize("condition, bound", [
        ({"$eq": False}, ['false', '"false"', '"False"']),
        ({"$ne": True}, ['true', '"true"', '"True"']),
        ({"$in": [True, False]}, ['true', '"true"', '"True"', 'false', '"false"', '"False"']),
    ])
    def test_booleans_bind_as_json_and_as_lowercase_text(self, condition, bound):
        """The filter SQL must bind 'false', never only Python's 'False'."""
        from tools.vector_stores.pgvector_store import PGVectorStore

        params: dict = {}
        PGVectorStore._build_filter_sql({"active": condition}, params)
        assert bound in params.values()


class TestPGVectorStoreDistinctMetadataValues:
    """PGVectorStore.get_distinct_metadata_values with a metadata filter.

    This is the enumeration path that replaced a top-k similarity search for
    "what does this target already hold?". Two things have to hold: the filter
    reaches the SQL, and the embedding table keeps the alias `_build_filter_sql`
    emits (`e`) — a mismatch there produces a SQL error at runtime only.
    """

    def _make_store(self):
        from tools.vector_stores.pgvector_store import PGVectorStore

        store = PGVectorStore.__new__(PGVectorStore)
        store.db = MagicMock()
        store.async_engine = None

        # Reads use engine.connect(), not engine.begin().
        self.mock_conn = MagicMock()
        self.mock_conn.execute.return_value = [("https://wiki/A",), ("https://wiki/B",)]
        mock_engine = MagicMock()
        mock_engine.connect.return_value.__enter__.return_value = self.mock_conn
        mock_engine.connect.return_value.__exit__.return_value = False
        store.engine = mock_engine
        return store

    def test_filter_reaches_the_sql_with_the_expected_alias(self):
        store = self._make_store()

        values = store.get_distinct_metadata_values(
            "silo_3",
            "source_url",
            limit=1000,
            filter_metadata={"categoria": {"$eq": "LS5000"}},
        )

        assert values == ["https://wiki/A", "https://wiki/B"]
        sql_arg, params = self.mock_conn.execute.call_args.args
        sql = str(sql_arg)
        assert "SELECT DISTINCT e.cmetadata->>:field" in sql
        assert "FROM langchain_pg_embedding e" in sql
        # _build_filter_sql always prefixes with `e.`; the join alias must match.
        assert "e.cmetadata -> CAST(:f" in sql
        assert "categoria" in params.values() and ['"LS5000"'] in params.values()

    def test_without_a_filter_the_where_stays_unchanged(self):
        store = self._make_store()

        store.get_distinct_metadata_values("silo_3", "source_url", limit=100)

        sql = str(self.mock_conn.execute.call_args.args[0])
        assert "jsonb_array_elements" not in sql

    def test_contains_binds_an_escaped_substring_pattern(self):
        store = self._make_store()

        store.get_distinct_metadata_values("silo_3", "machine_model", contains="50%_x")

        sql_arg, params = self.mock_conn.execute.call_args.args
        assert "ILIKE :contains_pattern" in str(sql_arg)
        assert params["contains"] == "50%_x"
        assert params["contains_pattern"] == "%50\\%\\_x%"

    def test_without_contains_the_pattern_params_are_null(self):
        store = self._make_store()

        store.get_distinct_metadata_values("silo_3", "machine_model")

        params = self.mock_conn.execute.call_args.args[1]
        assert params["contains"] is None
        assert params["contains_pattern"] is None

    def test_failure_returns_empty_instead_of_raising(self):
        store = self._make_store()
        self.mock_conn.execute.side_effect = RuntimeError("boom")

        assert store.get_distinct_metadata_values("silo_3", "source_url") == []

    def test_failure_raises_when_asked_to(self):
        store = self._make_store()
        self.mock_conn.execute.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError):
            store.get_distinct_metadata_values("silo_3", "ticket_id", raise_errors=True)

    def test_without_after_the_sql_has_no_cursor(self):
        store = self._make_store()

        store.get_distinct_metadata_values("silo_3", "ticket_id", limit=5000)

        sql_arg, params = self.mock_conn.execute.call_args.args
        assert ":after" not in str(sql_arg)
        assert "after" not in params

    def test_after_adds_a_keyset_condition_before_the_order_by(self):
        store = self._make_store()

        store.get_distinct_metadata_values("silo_3", "ticket_id", limit=5000, after="kj8awv5r")

        sql_arg, params = self.mock_conn.execute.call_args.args
        sql = str(sql_arg)
        assert "AND e.cmetadata->>:field > :after" in sql
        assert sql.index(":after") < sql.index("ORDER BY val")
        assert params["after"] == "kj8awv5r"


class TestQdrantStoreDistinctMetadataValues:
    """QdrantStore.get_distinct_metadata_values paging and error modes.

    The store scrolls in batches of 200 and treats a shorter batch as the end.
    """

    def _make_store(self, pages):
        from tools.vector_stores.qdrant_store import QdrantStore

        store = QdrantStore.__new__(QdrantStore)
        store.client = MagicMock()
        store.client.scroll.side_effect = pages
        return store

    @staticmethod
    def _points(start, stop):
        return [MagicMock(payload={"metadata": {"ticket_id": f"v{i:03d}"}}) for i in range(start, stop)]

    def _two_pages(self):
        # Scroll order is not value order: the alphabetically first values come last.
        return [(self._points(100, 300), "next"), (self._points(0, 100), None)]

    def test_without_after_it_still_stops_once_the_limit_is_reached(self):
        # Unchanged behaviour for the UI callers: no full scan when not paging.
        store = self._make_store(self._two_pages())

        values = store.get_distinct_metadata_values("silo_1", "ticket_id", limit=50)

        assert values == [f"v{i:03d}" for i in range(100, 150)]
        assert store.client.scroll.call_count == 1

    def test_after_scans_the_whole_scope_and_returns_the_next_sorted_page(self):
        store = self._make_store(self._two_pages())

        values = store.get_distinct_metadata_values(
            "silo_1", "ticket_id", limit=50, after="v049"
        )

        assert values == [f"v{i:03d}" for i in range(50, 100)]
        assert store.client.scroll.call_count == 2

    def test_failure_returns_partial_results_by_default(self):
        store = self._make_store([(self._points(0, 200), "next"), RuntimeError("boom")])

        values = store.get_distinct_metadata_values("silo_1", "ticket_id", limit=500)

        assert len(values) == 200

    def test_failure_raises_when_asked_to(self):
        store = self._make_store([(self._points(0, 200), "next"), RuntimeError("boom")])

        with pytest.raises(RuntimeError):
            store.get_distinct_metadata_values(
                "silo_1", "ticket_id", limit=500, raise_errors=True
            )
