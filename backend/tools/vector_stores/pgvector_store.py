"""
PGVector implementation of the vector store interface.

This module provides a PGVector-specific implementation of VectorStoreBase,
wrapping LangChain's PGVector functionality while conforming to our abstract interface.
"""

import json
import logging
import threading
import numpy as np
from typing import Callable, List, Optional, Dict, Any
from sqlalchemy import Boolean, and_, bindparam, false, func, text
from langchain_core.documents import Document
from langchain_core.vectorstores.base import VectorStoreRetriever
from langchain_postgres.vectorstores import PGVector as LangChainPGVector, _get_embedding_collection_store
from sqlalchemy.exc import DBAPIError

from tools.vector_stores.metadata_filters import (
    ISO_AWARE_PATTERN,
    ISO_NAIVE_PATTERN,
    equivalent_values,
    parse_iso_datetime,
)
from tools.vector_stores.vector_store_interface import VectorStoreInterface, check_filter_is_complete
from tools.embeddingTools import get_embeddings_model
from utils.db_errors import DUPLICATE_TABLE, UNDEFINED_TABLE, is_unique_violation, sqlstate

logger = logging.getLogger(__name__)

# The library declares its two tables on first use, in a module global without a lock: two threads doing it
# at once fail with "Table is already defined".
_CLASS_SETUP_LOCK = threading.Lock()


# PGVector-style range operator -> SQL comparison
_PG_RANGE_OPS = {"$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<="}

# Python drops fraction digits beyond microseconds; PostgreSQL would round them, so they are cut off first.
_EXTRA_FRACTION_PATTERN = r"(\.[0-9]{6})[0-9]+"
_EXTRA_FRACTION_KEPT = r"\1"


def _any_item_sql(column: str, field: str, condition: str, bind: Callable[[Any], str]) -> str:
    """``condition`` holds for the field's value (``item.value``) or, for a list, for one of its elements."""
    stored = f"{column} -> CAST({bind(field)} AS text)"
    return (
        "(EXISTS (SELECT 1 FROM jsonb_array_elements("
        f"CASE jsonb_typeof({stored}) WHEN 'array' THEN {stored} ELSE jsonb_build_array({stored}) END"
        f") AS item(value) WHERE {condition}))"
    )


def _stored_values(value: Any, excluding: bool) -> List[str]:
    """``equivalent_values`` as JSON, plus how a large whole number is written when stored as a float.

    From 2^53 on a float may be written with fewer digits than it has (``int(7.3e+19)`` is not always 73 and zeros),
    and JSONB tells both apart. ``excluding`` also leaves that form out for an integer, which may hide a neighbour.
    """
    same = equivalent_values(value, excluding=excluding)
    written = [json.dumps(item) for item in same]
    if excluding or isinstance(value, float):
        written += [
            json.dumps(float(item)) for item in same
            if isinstance(item, int) and 2 ** 53 <= abs(item) < 2 ** 1023
        ]
    return written


def _equals_sql(
    column: str, field: str, values: List[Any], bind: Callable[[Any], str], excluding: bool = False
) -> str:
    """The field holds one of ``values`` (``equivalent_values``), by itself or as an element of a list.

    The values are one array parameter: a deletion can name more ids than a statement takes parameters, and each
    row is looked up in it instead of being compared with the values one by one.
    """
    wanted = [same for value in values for same in _stored_values(value, excluding)]
    if not wanted:
        return "false"
    stored = f"{column} -> CAST({bind(field)} AS text)"
    one_of = f"= ANY(CAST({bind(wanted)} AS jsonb[]))"
    return (
        f"(CASE WHEN jsonb_typeof({stored}) = 'array' "
        f"THEN EXISTS (SELECT 1 FROM jsonb_array_elements({stored}) AS item(value) WHERE item.value {one_of}) "
        f"ELSE coalesce({stored} {one_of}, false) END)"
    )


def _has_no_nested_value_sql(column: str, field: str, bind: Callable[[Any], str]) -> str:
    """The field is not an object, nor a list holding objects or lists: values nothing can be compared with."""
    stored = f"{column} -> CAST({bind(field)} AS text)"
    return (
        f"(CASE jsonb_typeof({stored}) WHEN 'object' THEN false WHEN 'array' THEN NOT EXISTS "
        f"(SELECT 1 FROM jsonb_array_elements({stored}) AS item(value) "
        f"WHERE jsonb_typeof(item.value) IN ('object', 'array')) ELSE true END)"
    )


def _range_sql(column: str, field: str, op: str, bound: Any, bind: Callable[[Any], str]) -> str:
    """The field, or an element of its list, is a number (or an ISO 8601 date, for a date bound) within the range.

    CASE: a stored value that cannot be compared does not match instead of failing the statement.
    """
    as_text = "(item.value #>> '{}')"
    moment = parse_iso_datetime(bound)
    if moment is None:
        compared = f"CASE WHEN jsonb_typeof(item.value) = 'number' THEN {as_text}::numeric END"
        limit = f"CAST({bind(bound)} AS numeric)"
    else:
        instant = f"regexp_replace({as_text}, {bind(_EXTRA_FRACTION_PATTERN)}, {bind(_EXTRA_FRACTION_KEPT)})"
        compared = (
            f"CASE WHEN {as_text} ~ {bind(ISO_AWARE_PATTERN)} THEN {instant}::timestamptz "
            f"WHEN {as_text} ~ {bind(ISO_NAIVE_PATTERN)} THEN {instant}::timestamp AT TIME ZONE 'UTC' END"
        )
        limit = f"CAST({bind(moment)} AS timestamptz)"
    return _any_item_sql(column, field, f"{compared} {_PG_RANGE_OPS[op]} {limit}", bind)


def _condition_sql(column: str, field: str, op: str, value: Any, bind: Callable[[Any], str]) -> Optional[str]:
    """One condition on a metadata field. Searches, counts, listings, updates and deletions all use this meaning.

    ``bind`` registers a parameter and returns its placeholder. None for an operator that is not supported here.
    """
    if op == "$eq":
        return _equals_sql(column, field, [value], bind)
    if op == "$in":
        return _equals_sql(column, field, value if isinstance(value, list) else [], bind)
    if op == "$ne":
        if isinstance(value, (list, dict)):
            return "false"  # it would exclude nothing
        key = f"CAST({bind(field)} AS text)"
        # A missing field, a null and an empty list hold no value, so they do not match either.
        present = f"{column} ->> {key} IS NOT NULL AND {column} -> {key} <> CAST('[]' AS jsonb)"
        # What cannot be compared is not known to differ, so it does not match.
        comparable = _has_no_nested_value_sql(column, field, bind)
        equals = _equals_sql(column, field, [value], bind, excluding=True)
        return f"({present} AND {comparable} AND NOT {equals})"
    if op in _PG_RANGE_OPS:
        return _range_sql(column, field, op, value, bind)
    return None


class PGVector(LangChainPGVector):
    """LangChain's PGVector with the filter meaning of ``_condition_sql``.

    Its own operators tell 1 from "1", compare dates as text and take one operator per field. What
    ``_condition_sql`` does not define (``$like``, ranges over plain text) is still LangChain's.
    """

    def _handle_field_filter(self, field: str, value: Any):
        conditions = value if isinstance(value, dict) else {"$eq": value}
        if len(conditions) > 1:
            return and_(*(self._handle_field_filter(field, {op: bound}) for op, bound in conditions.items()))
        for op, bound in conditions.items():
            is_number = isinstance(bound, (int, float)) and not isinstance(bound, bool)
            if op in ("$eq", "$ne", "$in") or (
                op in _PG_RANGE_OPS and (is_number or parse_iso_datetime(bound) is not None)
            ):
                params = []

                def bind(parameter: Any) -> str:
                    params.append(bindparam(f"mf{len(params)}", parameter, unique=True))
                    return f":mf{len(params) - 1}"

                column = f"{self.EmbeddingStore.__tablename__}.cmetadata"
                sql = _condition_sql(column, field, op, bound, bind)
                # Wrapped because LangChain negates a clause for ``$not``, which a text clause does not support.
                return func.coalesce(text(sql).bindparams(*params), false(), type_=Boolean)
        return super()._handle_field_filter(field, value)


class PGVectorStore(VectorStoreInterface):
    """
    PGVector implementation of the vector store interface.
    
    This class uses PostgreSQL with the pgvector extension as the vector database.
    It wraps LangChain's PGVector class to provide a consistent interface.
    
    Attributes:
        engine: SQLAlchemy engine for database connections
        async_engine: Optional async SQLAlchemy engine for async operations
    """
    
    def __init__(self, db):
        """
        Initialize PGVector store with database connection.
        
        Args:
            db: Database object with engine and optional _async_engine attributes
        """
        self.db = db
        self.engine = db.engine
        self.async_engine = getattr(db, '_async_engine', None)

    def ensure_backend_ready(self) -> None:
        """
        Ensure the PGVector backend has created its required tables.

        This is best-effort: first try to call a library-provided collection
        creation API (if present). If that doesn't exist, fall back to
        adding a tiny dummy document to a temporary collection which forces
        the LangChain/pgvector library to create the underlying tables,
        then delete that collection.
        """
        tmp_collection = "__aict_init__"
        try:
            vs = self._get_vector_store(tmp_collection)
        except Exception as exc:
            logger.debug("PGVector ensure_backend_ready: cannot instantiate PGVector: %s", exc)
            return

        # Prefer a library API if available
        try:
            create_fn = getattr(vs, "create_collection", None)
            if callable(create_fn):
                try:
                    create_fn()
                    logger.info("PGVector: created placeholder collection '%s' via create_collection()", tmp_collection)
                    try:
                        # cleanup
                        delete_fn = getattr(vs, "delete_collection", None)
                        if callable(delete_fn):
                            delete_fn()
                    except Exception:
                        pass
                    return
                except Exception as exc:
                    logger.debug("PGVector create_collection() failed: %s", exc)

            # Fallback: add a tiny document to force table creation, then remove the collection
            try:
                from langchain_core.documents import Document

                dummy = Document(page_content="__aict_init__", metadata={"_init": True})
                vs.add_documents([dummy])
                logger.info("PGVector: forced backend init by adding dummy document to '%s'", tmp_collection)
                try:
                    vs.delete_collection()
                except Exception:
                    pass
            except Exception as exc:
                logger.debug("PGVector fallback init failed: %s", exc)
        except Exception as exc:
            logger.debug("PGVector ensure_backend_ready unexpected error: %s", exc)
    
    def _get_vector_store(
        self, 
        collection_name: str, 
        embedding_service=None,
        use_async: bool = False
    ) -> PGVector:
        """
        Internal method to create a PGVector instance.
        
        Args:
            collection_name: Name of the collection
            embedding_service: Embedding service to use
            use_async: Whether to use async engine
            
        Returns:
            Configured PGVector instance
        """
        connection = self.async_engine if (use_async and self.async_engine) else self.engine
        
        options = {
            "embeddings": get_embeddings_model(embedding_service),
            "collection_name": collection_name,
            "connection": connection,
            "use_jsonb": True,
        }
        with _CLASS_SETUP_LOCK:
            _get_embedding_collection_store()
        try:
            return PGVector(**options)
        except DBAPIError as exc:
            # The constructor creates the tables and the collection row after checking they are missing.
            # Losing that race to another thread or process is fine: they exist now.
            if not is_unique_violation(exc) and sqlstate(exc) != DUPLICATE_TABLE:
                raise
            return PGVector(**options)
    
    def index_documents(
        self, 
        collection_name: str, 
        documents: List[Document], 
        embedding_service=None
    ) -> None:
        """
        Index documents into PGVector collection.
        
        Args:
            collection_name: Name of the collection to store documents
            documents: List of LangChain Document objects to index
            embedding_service: Service to generate embeddings
        """
        if not documents:
            return
            
        vector_store = self._get_vector_store(collection_name, embedding_service)
        vector_store.add_documents(documents)
    
    def delete_documents(
        self, 
        collection_name: str, 
        ids, 
        embedding_service=None
    ) -> None:
        """
        Delete documents from PGVector collection.
        
        Args:
            collection_name: Name of the collection
            ids: Document IDs to delete (list) or metadata filter (dict)
            embedding_service: Service used for embeddings
        """
        if isinstance(ids, list):
            vector_store = self._get_vector_store(collection_name, embedding_service)
            vector_store.delete(ids=ids)
        else:
            # Native SQL delete-by-filter: single statement, no embedding model and no
            # collection-size cap (the old similarity_search loop embedded an empty query
            # just to enumerate ids — a dead/rotated embedding key blocked deletes).
            if not ids:
                logger.warning("No metadata filter provided for PGVector deletion; skipping")
                return
            check_filter_is_complete(ids)
            params: Dict[str, Any] = {"name": collection_name}
            where_extra = self._build_filter_sql(ids, params)
            self._execute_filtered_delete(collection_name, where_extra, params)

    def delete_documents_excluding(
        self,
        collection_name: str,
        filter_metadata: Dict[str, Any],
        exclude: Dict[str, Any],
        embedding_service=None,
    ) -> None:
        if not filter_metadata:
            raise ValueError("filter_metadata is required for delete_documents_excluding")
        check_filter_is_complete(filter_metadata)

        params: Dict[str, Any] = {"name": collection_name}
        where_extra = self._build_filter_sql(filter_metadata, params)
        # Preserve rows that match every exclude (field, value). `IS DISTINCT FROM`
        # treats a missing field as not-matching, so legacy chunks without the marker
        # are still deleted.
        for i, (field, value) in enumerate(exclude.items()):
            params[f"exf{i}"] = field
            params[f"exv{i}"] = self._str_for_jsonb(value)
            where_extra += f" AND (e.cmetadata ->> :exf{i}) IS DISTINCT FROM :exv{i}"
        self._execute_filtered_delete(collection_name, where_extra, params)

    def _execute_filtered_delete(
        self, collection_name: str, where_extra: str, params: Dict[str, Any]
    ) -> None:
        """Run a DELETE on langchain_pg_embedding scoped to one collection + WHERE fragment."""
        sql = text(
            "DELETE FROM langchain_pg_embedding AS e "
            "WHERE e.collection_id = (SELECT uuid FROM langchain_pg_collection WHERE name = :name)"
            f"{where_extra}"
        )
        try:
            with self.engine.begin() as connection:
                result = connection.execute(sql, params)
                logger.debug(
                    "PGVector filtered delete on %s removed %s rows", collection_name, result.rowcount
                )
        except Exception as exc:
            if isinstance(exc, DBAPIError) and sqlstate(exc) == UNDEFINED_TABLE:
                return  # nothing was ever indexed in this database
            logger.error("PGVector delete_documents error: %s", exc)
            raise

    def delete_collection(
        self, 
        collection_name: str, 
        embedding_service=None
    ) -> None:
        """
        Delete an entire collection from PGVector. One that does not exist is not an error.
        
        Args:
            collection_name: Name of the collection to delete
            embedding_service: Not used: a deletion must not depend on the embedding provider
        """
        try:
            with self.engine.begin() as connection:
                # Its chunks go with it (ON DELETE CASCADE).
                connection.execute(
                    text("DELETE FROM langchain_pg_collection WHERE name = :name"), {"name": collection_name}
                )
        except DBAPIError as exc:
            if sqlstate(exc) == UNDEFINED_TABLE:
                return  # nothing was ever indexed in this database
            raise
    
    def search_similar_documents(
        self,
        collection_name: str,
        query: str,
        embedding_service=None,
        filter_metadata: Optional[Dict[str, Any]] = None,
        k: int = 5,
        search_type: str = "similarity",
        score_threshold: Optional[float] = None,
        fetch_k: Optional[int] = None,
        lambda_mult: Optional[float] = None,
    ) -> List[Document]:
        """
        Search for similar documents in PGVector collection.

        Args:
            collection_name: Name of the collection to search
            query: Query string or embedding vector
            embedding_service: Service to generate query embeddings
            filter_metadata: Optional metadata filters
            k: Number of results to return
            search_type: Search strategy — "similarity" (default),
                "similarity_score_threshold", or "mmr".
            score_threshold: Minimum relevance score for
                "similarity_score_threshold" search.
            fetch_k: Candidate pool size before MMR re-ranking (default: k*4).
            lambda_mult: MMR diversity factor 0..1 (default: 0.5).

        Returns:
            List of Document objects with similarity scores and IDs in metadata
            (_score=None for MMR results).
        """
        vector_store = self._get_vector_store(collection_name, embedding_service)

        # Handle empty queries and direct embedding vectors — always use similarity path
        if not query or (isinstance(query, str) and not query.strip()):
            results_with_scores = vector_store.similarity_search_with_score(
                " ",
                k=k,
                filter=filter_metadata
            )
            return [
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, '_score': score, '_id': doc.id},
                )
                for doc, score in results_with_scores
            ]

        if isinstance(query, (list, np.ndarray)):
            results_with_scores = vector_store.similarity_search_with_score_by_vector(
                embedding=query,
                k=k,
                filter=filter_metadata
            )
            return [
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, '_score': score, '_id': doc.id},
                )
                for doc, score in results_with_scores
            ]

        # Dispatch on search_type for normal text queries
        if search_type == "mmr":
            docs = vector_store.max_marginal_relevance_search(
                query,
                k=k,
                filter=filter_metadata,
                fetch_k=fetch_k if fetch_k else k * 4,
                lambda_mult=lambda_mult if lambda_mult is not None else 0.5,
            )
            return [
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, '_score': None, '_id': doc.id if doc.id else None},
                )
                for doc in docs
            ]

        if search_type == "similarity_score_threshold" and score_threshold is not None:
            results_with_scores = vector_store.similarity_search_with_relevance_scores(
                query,
                k=k,
                filter=filter_metadata,
                score_threshold=score_threshold,
            )
            return [
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, '_score': score, '_id': doc.id},
                )
                for doc, score in results_with_scores
            ]

        # Default: plain similarity search
        results_with_scores = vector_store.similarity_search_with_score(
            query,
            k=k,
            filter=filter_metadata
        )
        return [
            Document(
                page_content=doc.page_content,
                metadata={**doc.metadata, '_score': score, '_id': doc.id},
            )
            for doc, score in results_with_scores
        ]
    
    def get_retriever(
        self,
        collection_name: str,
        embedding_service=None,
        search_params: Optional[Dict[str, Any]] = None,
        use_async: bool = False,
        search_type: str = "similarity",
        **kwargs
    ) -> VectorStoreRetriever:
        """
        Get a LangChain retriever for PGVector collection.

        Args:
            collection_name: Name of the collection
            embedding_service: Service to generate embeddings
            search_params: Optional search parameters (filters, k, etc.)
            use_async: If True, uses async engine for async operations (e.g., in LangGraph)
            search_type: LangChain retriever search strategy — "similarity"
                (default), "similarity_score_threshold", or "mmr".
            **kwargs: Additional arguments to pass to as_retriever

        Returns:
            VectorStoreRetriever instance configured for this collection
        """
        vector_store = self._get_vector_store(collection_name, embedding_service, use_async)

        if search_params is not None:
            return vector_store.as_retriever(
                search_type=search_type,
                search_kwargs=search_params,
                **kwargs
            )
        return vector_store.as_retriever(search_type=search_type, **kwargs)

    def collection_exists(self, collection_name: str) -> bool:
        try:
            with self.engine.connect() as connection:
                result = connection.execute(
                    text("SELECT 1 FROM langchain_pg_collection WHERE name = :name LIMIT 1"),
                    {"name": collection_name}
                )
                return result.scalar() is not None
        except DBAPIError as exc:
            if sqlstate(exc) == UNDEFINED_TABLE:
                return False  # nothing was ever indexed in this database
            raise

    def count_documents(
        self,
        collection_name: str,
        filter_metadata: Optional[Dict[str, Any]] = None,
        min_content_length: Optional[int] = None,
        max_content_length: Optional[int] = None,
    ) -> int:
        params: Dict[str, Any] = {"name": collection_name}
        where_extra = self._build_filter_sql(filter_metadata, params) if filter_metadata else ""

        if min_content_length is not None:
            where_extra += " AND LENGTH(e.document) >= :min_content_length"
            params["min_content_length"] = min_content_length
        if max_content_length is not None:
            where_extra += " AND LENGTH(e.document) <= :max_content_length"
            params["max_content_length"] = max_content_length

        sql = text(
            "SELECT COUNT(*) FROM langchain_pg_embedding e "
            "JOIN langchain_pg_collection c ON e.collection_id = c.uuid "
            f"WHERE c.name = :name{where_extra}"
        )

        try:
            with self.engine.connect() as connection:
                row = connection.execute(sql, params).fetchone()
                return int(row[0]) if row else 0
        except DBAPIError as exc:
            if sqlstate(exc) == UNDEFINED_TABLE:
                return 0  # nothing was ever indexed in this database
            raise

    def update_documents_metadata(
        self,
        collection_name: str,
        filter_metadata: Dict[str, Any],
        metadata_updates: Dict[str, Any],
        replace: bool = False,
    ) -> int:
        if not filter_metadata:
            raise ValueError("filter_metadata is required for update_documents_metadata")
        check_filter_is_complete(filter_metadata)

        params: Dict[str, Any] = {
            "name": collection_name,
            "metadata": json.dumps(metadata_updates),
        }
        where_extra = self._build_filter_sql(filter_metadata, params)

        if replace:
            set_clause = "cmetadata = CAST(:metadata AS jsonb)"
        else:
            set_clause = "cmetadata = cmetadata || CAST(:metadata AS jsonb)"

        sql = text(
            f"UPDATE langchain_pg_embedding AS e SET {set_clause} "
            "WHERE e.collection_id = (SELECT uuid FROM langchain_pg_collection WHERE name = :name)"
            f"{where_extra}"
        )

        try:
            with self.engine.begin() as connection:
                result = connection.execute(sql, params)
                return int(result.rowcount or 0)
        except Exception as exc:
            if isinstance(exc, DBAPIError) and sqlstate(exc) == UNDEFINED_TABLE:
                return 0  # nothing was ever indexed in this database
            logger.error("PGVector update_documents_metadata error: %s", exc)
            raise

    def get_distinct_metadata_values(
        self,
        collection_name: str,
        field: str,
        prefix: Optional[str] = None,
        limit: int = 100,
        filter_metadata: Optional[Dict[str, Any]] = None,
        contains: Optional[str] = None,
        after: Optional[str] = None,
        raise_errors: bool = False,
    ) -> List[str]:
        # The embedding table is aliased ``e`` because _build_filter_sql always
        # emits fragments prefixed with it.
        params: Dict[str, Any] = {
            "field": field,
            "collection_name": collection_name,
            "prefix_pattern": (prefix + "%") if prefix else None,
            "prefix": prefix if prefix else None,
            "contains": contains if contains else None,
            "contains_pattern": f"%{self._escape_like(contains)}%" if contains else None,
            "limit": limit,
        }
        # Keyset cursor: ``>`` uses the same collation as the ORDER BY below.
        after_sql = ""
        if after is not None:
            after_sql = "AND e.cmetadata->>:field > :after"
            params["after"] = after
        where_extra = self._build_filter_sql(filter_metadata, params) if filter_metadata else ""

        sql = text(
            f"""
            SELECT DISTINCT e.cmetadata->>:field AS val
            FROM langchain_pg_embedding e
            JOIN langchain_pg_collection c ON e.collection_id = c.uuid
            WHERE c.name = :collection_name
              AND e.cmetadata->>:field IS NOT NULL
              AND e.cmetadata->>:field != ''
              AND (:prefix IS NULL OR LOWER(e.cmetadata->>:field) LIKE LOWER(:prefix_pattern))
              AND (:contains IS NULL OR e.cmetadata->>:field ILIKE :contains_pattern ESCAPE '\\')
              {after_sql}
              {where_extra}
            ORDER BY val
            LIMIT :limit
            """
        )

        try:
            with self.engine.connect() as connection:
                result = connection.execute(sql, params)
                return [str(row[0]) for row in result if row[0] is not None]
        except Exception as exc:
            # Not the message: it quotes the statement's parameters, which may be values of an agent's fixed filter.
            logger.error(
                "PGVector get_distinct_metadata_values failed: %s (SQLSTATE %s)", type(exc).__name__, sqlstate(exc)
            )
            if raise_errors:
                raise
            return []

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _build_filter_sql(filter_metadata: Dict[str, Any], params: Dict[str, Any]) -> str:
        """
        Translate a PGVector-style metadata filter into an SQL WHERE fragment
        targeting the ``e.cmetadata`` JSONB column. Populates ``params`` with
        the bind values. Returns a string starting with ``" AND "`` or empty.

        Supported operators: $eq, $ne, $gt, $gte, $lt, $lte, $in.
        Plain values (e.g. ``{"field": "value"}``) are treated as ``$eq``.
        """
        if not filter_metadata:
            return ""

        def bind(value: Any) -> str:
            name = f"f{len(params)}"
            params[name] = value
            return f":{name}"

        conditions: List[str] = []
        for field, spec in filter_metadata.items():
            for op, value in (spec if isinstance(spec, dict) else {"$eq": spec}).items():
                condition = _condition_sql("e.cmetadata", field, op, value, bind)
                if condition is None:
                    logger.warning("Unsupported PGVector filter operator '%s' for field '%s'; ignoring", op, field)
                    continue
                conditions.append(condition)

        return (" AND " + " AND ".join(conditions)) if conditions else ""

    @staticmethod
    def _str_for_jsonb(val: Any) -> str:
        """Convert *val* to the JSONB string representation.

        PostgreSQL's ``->>`` returns boolean literals as lowercase ``"true"`` /
        ``"false"``.  Python's ``str(True)`` yields ``"True"`` (title-case) which
        would never match, so booleans are explicitly lowercased here.
        """
        if isinstance(val, bool):
            return str(val).lower()
        return str(val)
