"""
Qdrant implementation of the vector store interface.

This module provides a Qdrant-specific implementation of VectorStoreBase,
using LangChain's Qdrant integration.

Note: Requires qdrant-client package to be installed:
    pip install qdrant-client
"""

import math
import logging
import re
from typing import List, Optional, Dict, Any
from langchain_core.documents import Document
from langchain_core.vectorstores.base import VectorStoreRetriever

from tools.vector_stores.metadata_filters import (
    MAX_FLAT_FILTER_IN_VALUES,
    QDRANT_CLAUSE_NAMES,
    equivalent_values,
)
from tools.vector_stores.vector_store_interface import VectorStoreInterface, check_filter_is_complete
from tools.embeddingTools import get_embeddings_model

logger = logging.getLogger(__name__)

# Up to here a range around an integer cannot reach its neighbour. Its limits go as floats, which the server reads
# back inexactly from about 16 digits on (seen on 1.19.1).
_MAX_RANGE_INTEGER = 2 ** 53 // 10
# The server reads some decimals, stored values and limits alike, up to two floats off (seen on 1.19.1, where one
# step on each side still let a few excluded values through).
_EXCLUSION_MARGIN_ULPS = 8
# A range is one condition per number, each checked against every point: only short lists get them.
_MAX_RANGED_VALUES = 10
# What ``match`` takes; the server refuses the whole request for a larger integer.
_MIN_MATCH_INTEGER, _MAX_MATCH_INTEGER = -2 ** 63, 2 ** 63 - 1
# Matches no point.
_NOTHING = {'has_id': []}


def _payload_key(field: str) -> str:
    """Payload path of a metadata field. ``.`` and ``[]`` keep meaning nested values; other names Qdrant cannot
    read as they are get quoted."""
    if re.fullmatch(r'[\w-]+', field) or any(char in field for char in '.[]"'):
        return f'metadata.{field}'
    return f'metadata."{field}"'


def _number_range(key: str, number: float, widen: bool) -> Dict[str, Any]:
    """The range holding ``number`` alone or, with ``widen``, also the floats next to it."""
    margin = _EXCLUSION_MARGIN_ULPS * math.ulp(number) if widen else 0
    return {'key': key, 'range': {'gte': number - margin, 'lte': number + margin}}


def _equality_conditions(key: str, values: List[Any], excluding: bool = False) -> List[Dict[str, Any]]:
    """Conditions of which any one means: the field holds one of ``values`` (``equivalent_values``), by itself or
    as an element of a list. ``excluding`` says the caller negates them (``$ne``).

    Texts and integers go as one ``match any`` each, which is exact and tells 5 from 5.0. A range per number also
    finds it stored as a float, in a list of up to ``_MAX_RANGED_VALUES`` values (``MAX_FLAT_FILTER_IN_VALUES`` for
    float values, which are likely stored so) and, for an integer, up to ``_MAX_RANGE_INTEGER``; otherwise it is
    missed. A number with decimals has only its range.

    A miss only ever finds less. A negation must not miss, so it always has its ranges, and a slightly wider one
    around a number with decimals and an integer above ``_MAX_RANGE_INTEGER``, as the server may read its limits
    inexactly: matching a neighbour then leaves more out instead of letting more in.
    """
    texts: Dict[str, None] = {}  # dicts keep the order without repeating a value
    booleans: Dict[bool, None] = {}
    integers: Dict[int, None] = {}
    numbers: Dict[float, None] = {}
    for value in values:
        ranged = len(values) <= (MAX_FLAT_FILTER_IN_VALUES if isinstance(value, float) else _MAX_RANGED_VALUES)
        for same in equivalent_values(value, excluding=excluding):
            if isinstance(same, str):
                texts[same] = None
            elif isinstance(same, bool):
                booleans[same] = None
            elif isinstance(same, float):
                numbers[same] = None  # not a whole number: only a range can find it
            else:
                if _MIN_MATCH_INTEGER <= same <= _MAX_MATCH_INTEGER:
                    integers[same] = None
                if excluding or (ranged and abs(same) <= _MAX_RANGE_INTEGER):
                    numbers[same] = None

    conditions: List[Dict[str, Any]] = [
        _number_range(key, n, widen=excluding and (isinstance(n, float) or abs(n) > _MAX_RANGE_INTEGER))
        for n in numbers
    ]
    conditions += [{'key': key, 'match': {'value': b}} for b in booleans]
    for matched in (list(texts), list(integers)):
        if matched:
            match = {'value': matched[0]} if len(matched) == 1 else {'any': matched}
            conditions.append({'key': key, 'match': match})
    return conditions


class QdrantStore(VectorStoreInterface):
    """
    Qdrant implementation of the vector store interface.
    
    This class uses Qdrant as the vector database backend. It can connect
    to Qdrant Cloud or a self-hosted Qdrant instance.
    
    Attributes:
        db: Database object (kept for API consistency, may not be used)
        url: Qdrant server URL
        api_key: Optional API key for Qdrant Cloud
        prefer_grpc: Whether to use gRPC protocol (faster)
        client: Qdrant client instance
    """
    
    def __init__(self, db, url: str, api_key: Optional[str] = None, prefer_grpc: bool = False):
        """
        Initialize Qdrant store with connection details.
        
        Args:
            db: Database object (kept for API consistency with PGVectorStore)
            url: Qdrant server URL (e.g., 'http://localhost:6333' or Qdrant Cloud URL)
            api_key: Optional API key for authentication (required for Qdrant Cloud)
            prefer_grpc: Whether to use gRPC protocol instead of REST
            
        Raises:
            ImportError: If qdrant-client package is not installed
            
        Note:
            Unlike PGVectorStore, Qdrant is a separate service and doesn't use
            the PostgreSQL connection. The db parameter is accepted for API
            consistency but may not be actively used.
        """
        try:
            from qdrant_client import QdrantClient
            from langchain_qdrant import QdrantVectorStore
        except ImportError:
            raise ImportError(
                "qdrant-client package is required for Qdrant support. "
                "Install it with: pip install qdrant-client langchain-qdrant"
            )
        
        self.db = db  # Store for potential future use (metadata queries, etc.)
        self.url = url
        self.api_key = api_key
        self.prefer_grpc = prefer_grpc
        
        # Initialize Qdrant client
        self.client = QdrantClient(
            url=url,
            api_key=api_key,
            prefer_grpc=prefer_grpc,
            timeout=60,
        )
        
        self._QdrantVectorStore = QdrantVectorStore
    
    def _get_vector_store(
        self, 
        collection_name: str, 
        embedding_service=None
    ):
        """
        Internal method to create a QdrantVectorStore instance.
        
        Args:
            collection_name: Name of the collection
            embedding_service: Embedding service to use
            
        Returns:
            Configured QdrantVectorStore instance
        """
        embeddings = get_embeddings_model(embedding_service)
        
        return self._QdrantVectorStore(
            client=self.client,
            collection_name=collection_name,
            embedding=embeddings
        )
    
    def index_documents(
        self, 
        collection_name: str, 
        documents: List[Document], 
        embedding_service=None
    ) -> None:
        """
        Index documents into Qdrant collection.
        
        Creates the collection if it doesn't exist.
        
        Args:
            collection_name: Name of the collection to store documents
            documents: List of LangChain Document objects to index
            embedding_service: Service to generate embeddings
        """
        if not documents:
            return
        
        logger.info(f"Indexing {len(documents)} documents to collection {collection_name}")
        
        embeddings = get_embeddings_model(embedding_service)
        
        # Check if collection exists, create if it doesn't
        collection_exists = False
        try:
            self.client.get_collection(collection_name)
            collection_exists = True
            logger.info(f"Collection {collection_name} already exists")
        except Exception:
            logger.info(f"Collection {collection_name} doesn't exist, will create it")
        
        if not collection_exists:
            # Get embedding dimension from the embedding model
            test_embedding = embeddings.embed_query("test")
            vector_size = len(test_embedding)
            
            from qdrant_client.models import Distance, VectorParams
            
            try:
                self.client.create_collection(
                    collection_name=collection_name,
                    vectors_config=VectorParams(
                        size=vector_size,
                        distance=Distance.COSINE
                    )
                )
                logger.info(f"Created collection {collection_name} with vector size {vector_size}")
            except Exception:
                # Another upload may have created it between the check and here.
                if not self.collection_exists(collection_name):
                    raise
        
        # Always use the same method to get vector store
        vector_store = self._get_vector_store(collection_name, embedding_service)
        
        # Add documents - this will generate embeddings automatically
        ids = vector_store.add_documents(documents)
        logger.info(f"Successfully added {len(ids)} documents with embeddings to collection {collection_name}")
    
    _RANGE_OPERATORS: Dict[str, str] = {'$gt': 'gt', '$gte': 'gte', '$lt': 'lt', '$lte': 'lte'}

    _QDRANT_METADATA_PREFIX = 'metadata.'

    def _is_qdrant_native_filter(self, filter_dict: Dict[str, Any]) -> bool:
        """
        Return True if filter_dict is already in Qdrant native format.

        Qdrant native filters use only the clause keys: must, should, must_not, min_should.
        PGVector-style filters use field names as keys with operator dicts as values.
        """
        return bool(filter_dict) and all(key in QDRANT_CLAUSE_NAMES for key in filter_dict)

    def _translate_pgvector_filter_to_qdrant(self, filter_dict: Dict[str, Any]) -> Dict[str, Any]:
        """
        Translate a PGVector-style filter dict to Qdrant native filter format.

        PGVector format:  {"field": {"$op": value}, ...}
        Qdrant format:    {"must": [...], "must_not": [...]}

        Supported operators: $eq, $ne, $gt, $gte, $lt, $lte, $in. They mean what they do in PGVector: values are
        compared as ``equivalent_values`` says, and ``$ne`` does not match a point without a value in the field.
        One difference: Qdrant has no condition on the type of a value, so ``$ne`` also matches a point whose field
        holds an object or a nested list, which PGVector leaves out.
        """
        must: List[Dict[str, Any]] = []
        must_not: List[Dict[str, Any]] = []

        def require_one_of(conditions: List[Dict[str, Any]]) -> None:
            if not conditions:
                must.append(_NOTHING)
            else:
                must.append(conditions[0] if len(conditions) == 1 else {'should': conditions})

        for field_name, condition in filter_dict.items():
            key = _payload_key(field_name)
            if not isinstance(condition, dict):
                # Plain equality shorthand: {"field": value}
                require_one_of(_equality_conditions(key, [condition]))
                continue

            for operator, value in condition.items():
                if operator == '$eq':
                    require_one_of(_equality_conditions(key, [value]))
                elif operator == '$in':
                    if not isinstance(value, list) or not value:
                        logger.warning(
                            "Qdrant filter: $in value for field '%s' is empty or not a list; it matches nothing",
                            field_name,
                        )
                        value = []
                    require_one_of(_equality_conditions(key, value))
                elif operator == '$ne':
                    if isinstance(value, (list, dict)):
                        must.append(_NOTHING)  # it would exclude nothing
                        continue
                    must_not.extend(_equality_conditions(key, [value], excluding=True))
                    must_not.append({'is_empty': {'key': key}})  # missing, null or empty list
                elif operator in self._RANGE_OPERATORS:
                    must.append({'key': key, 'range': {self._RANGE_OPERATORS[operator]: value}})
                else:
                    logger.warning(f"Unknown filter operator '{operator}' for Qdrant; skipping field '{field_name}'")

        qdrant_filter: Dict[str, Any] = {}
        if must:
            qdrant_filter['must'] = must
        if must_not:
            qdrant_filter['must_not'] = must_not

        return qdrant_filter

    def delete_documents(
        self, 
        collection_name: str, 
        ids, 
        embedding_service=None
    ) -> None:
        """
        Delete documents from Qdrant collection.

        Args:
            collection_name: Name of the collection
            ids: Document IDs to delete (list) or metadata filter (dict)
            embedding_service: Service used for embeddings (only required for
                list-based deletion via the LangChain vector-store wrapper;
                filter-based deletion uses the raw client and does not need it).

        Note:
            When ``ids`` is a dict (metadata filter), Qdrant's native
            filter-based delete is used — no embedding service is required and
            all matching points are removed regardless of collection size.
        """
        if isinstance(ids, list):
            # Raw client: building a QdrantVectorStore embeds a dummy text to validate the
            # collection, which would call a retired/dead embedding provider just to delete.
            from qdrant_client.models import PointIdsList

            if ids:
                self.client.delete(collection_name=collection_name, points_selector=PointIdsList(points=ids))
        else:
            # Native filter-based delete removes all matching points atomically
            # regardless of collection size (no scroll/page-size limit).
            if not ids:
                logger.warning("No valid metadata filter provided for Qdrant deletion; skipping")
                return

            qdrant_filter = self._build_complete_filter(ids)

            from qdrant_client.models import FilterSelector

            try:
                self.client.delete(
                    collection_name=collection_name,
                    points_selector=FilterSelector(filter=qdrant_filter),
                )
            except Exception:
                # A collection that does not exist holds nothing.
                if self.collection_exists(collection_name):
                    raise
                return
            logger.debug(
                "Qdrant delete_documents: issued filter-based delete on collection %s",
                collection_name,
            )
    
    def delete_documents_excluding(
        self,
        collection_name: str,
        filter_metadata: Dict[str, Any],
        exclude: Dict[str, Any],
        embedding_service=None,
    ) -> None:
        if not filter_metadata:
            raise ValueError("filter_metadata is required for delete_documents_excluding")

        from qdrant_client.models import Filter, FieldCondition, MatchValue, FilterSelector

        base = self._build_complete_filter(filter_metadata)

        # must_not on the fresh-batch marker preserves the just-written chunks; points
        # lacking the field do not match must_not and are deleted (legacy chunks included).
        must_not = [
            FieldCondition(key=f'{self._QDRANT_METADATA_PREFIX}{f}', match=MatchValue(value=v))
            for f, v in exclude.items()
        ]
        combined = Filter(must=[base], must_not=must_not)
        self.client.delete(
            collection_name=collection_name,
            points_selector=FilterSelector(filter=combined),
        )

    def delete_collection(
        self,
        collection_name: str,
        embedding_service=None
    ) -> None:
        """
        Delete an entire collection from Qdrant.
        
        Args:
            collection_name: Name of the collection to delete
            embedding_service: Service used for embeddings (not used in Qdrant)
        """
        self.client.delete_collection(collection_name=collection_name)
    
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
        Search for similar documents in Qdrant collection.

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
            List of Document objects with similarity scores in metadata
            (_score=None for MMR results).
        """
        vector_store = self._get_vector_store(collection_name, embedding_service)

        # Translate PGVector-style filter dict to a qdrant_client.models.Filter object
        # once before dispatching.  QdrantVectorStore.filter= expects models.Filter | None
        # (not a raw dict) — passing a dict is silently mishandled or raises at runtime.
        qdrant_filter = self._build_qdrant_filter(filter_metadata) if filter_metadata else None

        if not query or (isinstance(query, str) and not query.strip()):
            query = " "

        if search_type == "mmr":
            docs = vector_store.max_marginal_relevance_search(
                query,
                k=k,
                filter=qdrant_filter,
                fetch_k=fetch_k if fetch_k else k * 4,
                lambda_mult=lambda_mult if lambda_mult is not None else 0.5,
            )
            return [
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, '_score': None},
                )
                for doc in docs
            ]

        if search_type == "similarity_score_threshold" and score_threshold is not None:
            results_with_scores = vector_store.similarity_search_with_relevance_scores(
                query,
                k=k,
                filter=qdrant_filter,
                score_threshold=score_threshold,
            )
            return [
                Document(
                    page_content=doc.page_content,
                    metadata={**doc.metadata, '_score': score},
                )
                for doc, score in results_with_scores
            ]

        # Default: similarity search
        results_with_scores = vector_store.similarity_search_with_score(
            query,
            k=k,
            filter=qdrant_filter
        )
        return [
            Document(
                page_content=doc.page_content,
                metadata={**doc.metadata, '_score': score},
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
        Get a LangChain retriever for Qdrant collection.

        Args:
            collection_name: Name of the collection
            embedding_service: Service to generate embeddings
            search_params: Optional search parameters (filters, k, etc.)
            use_async: Whether to use async operations (note: may not be fully supported)
            search_type: LangChain retriever search strategy — "similarity"
                (default), "similarity_score_threshold", or "mmr".
            **kwargs: Additional arguments for retriever configuration

        Returns:
            VectorStoreRetriever instance configured for this collection
        """
        vector_store = self._get_vector_store(collection_name, embedding_service)

        if search_params is not None:
            # as_retriever forwards search_kwargs verbatim; the underlying search
            # expects models.Filter | None, not a raw dict.
            translated_params = dict(search_params)
            if "filter" in translated_params and isinstance(translated_params["filter"], dict):
                translated_params["filter"] = self._build_qdrant_filter(translated_params["filter"])
            return vector_store.as_retriever(
                search_type=search_type,
                search_kwargs=translated_params,
                **kwargs
            )
        return vector_store.as_retriever(search_type=search_type, **kwargs)

    def collection_exists(self, collection_name: str) -> bool:
        return self.client.collection_exists(collection_name)

    def count_documents(
        self,
        collection_name: str,
        filter_metadata: Optional[Dict[str, Any]] = None,
        min_content_length: Optional[int] = None,
        max_content_length: Optional[int] = None,
    ) -> int:
        qdrant_filter = self._build_qdrant_filter(filter_metadata)

        # Content-length filtering must be done in-memory (no native operator).
        if min_content_length is not None or max_content_length is not None:
            return self._count_with_content_length_filter(
                collection_name, qdrant_filter, min_content_length, max_content_length
            )

        response = self.client.count(
            collection_name=collection_name,
            count_filter=qdrant_filter,
            exact=True,
        )
        return int(response.count)

    def update_documents_metadata(
        self,
        collection_name: str,
        filter_metadata: Dict[str, Any],
        metadata_updates: Dict[str, Any],
        replace: bool = False,
    ) -> int:
        if not filter_metadata:
            raise ValueError("filter_metadata is required for update_documents_metadata")

        qdrant_filter = self._build_complete_filter(filter_metadata)

        updated = 0
        try:
            for batch in self._iter_filtered_points(collection_name, qdrant_filter):
                updated += self._apply_metadata_updates(
                    collection_name, batch, metadata_updates, replace
                )
        except Exception:
            # A collection that does not exist holds nothing. An unreachable server raises here too.
            if self.collection_exists(collection_name):
                raise
            return 0
        return updated

    def _iter_filtered_points(self, collection_name: str, qdrant_filter, batch_size: int = 200):
        """Yield successive batches of points matching ``qdrant_filter``."""
        offset = None
        while True:
            results, next_offset = self.client.scroll(
                collection_name=collection_name,
                scroll_filter=qdrant_filter,
                limit=batch_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            if not results:
                return
            yield results
            if next_offset is None or len(results) < batch_size:
                return
            offset = next_offset

    def _apply_metadata_updates(
        self,
        collection_name: str,
        points,
        metadata_updates: Dict[str, Any],
        replace: bool,
    ) -> int:
        """Apply metadata updates to a batch of points; return number updated."""
        for point in points:
            if replace:
                new_metadata = dict(metadata_updates)
            else:
                payload = point.payload or {}
                existing = payload.get("metadata", {}) if isinstance(payload, dict) else {}
                new_metadata = {**existing, **metadata_updates}

            self.client.set_payload(
                collection_name=collection_name,
                payload={"metadata": new_metadata},
                points=[point.id],
            )
        return len(points)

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
        seen: set = set()
        offset = None
        batch_size = 200
        scroll_filter = self._build_qdrant_filter(filter_metadata) if filter_metadata else None

        try:
            # Stopping early is only sound without a cursor: a page after ``after``
            # needs every value of the scope to know which ones sort first.
            while after is not None or len(seen) < limit:
                results, next_offset = self.client.scroll(
                    collection_name=collection_name,
                    scroll_filter=scroll_filter,
                    limit=batch_size,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                self._collect_metadata_values(results, field, prefix, seen, contains)
                if next_offset is None or len(results) < batch_size:
                    break
                offset = next_offset
        except Exception as exc:
            logger.warning(
                # Not the message: it may quote values of an agent's fixed filter.
                "Qdrant get_distinct_metadata_values for %s.%s failed (%s); partial results",
                collection_name, field, type(exc).__name__,
            )
            if raise_errors:
                raise

        if after is not None:
            return sorted(v for v in seen if v > after)[:limit]
        return sorted(seen)[:limit]

    @staticmethod
    def _collect_metadata_values(
        points, field: str, prefix: Optional[str], seen: set, contains: Optional[str] = None
    ) -> None:
        """Collect matching metadata values from a batch of points into ``seen``."""
        for point in points:
            payload = point.payload or {}
            metadata = payload.get("metadata", payload) if isinstance(payload, dict) else {}
            val = metadata.get(field) if isinstance(metadata, dict) else None
            if val is None:
                continue
            str_val = str(val)
            if prefix and not str_val.lower().startswith(prefix.lower()):
                continue
            if contains and contains.lower() not in str_val.lower():
                continue
            seen.add(str_val)

    def check_deletion_filter(self, filter_metadata: Dict[str, Any]) -> None:
        self._build_complete_filter(filter_metadata)

    def _build_complete_filter(self, filter_metadata: Dict[str, Any]):
        """``_build_qdrant_filter`` for deletions and updates, which must not ignore any condition.

        Raises:
            ValueError: A condition would be ignored.
        """
        if self._is_qdrant_native_filter(filter_metadata):
            self._check_no_null_or_empty_must(filter_metadata)
        else:
            check_filter_is_complete(filter_metadata)
        try:
            qdrant_filter = self._build_qdrant_filter(filter_metadata)
        except ValueError as exc:  # pydantic's message is long and technical
            raise ValueError("The metadata filter is not a valid Qdrant filter") from exc
        self._check_native_filter_is_complete(qdrant_filter.model_dump(exclude_none=True))
        return qdrant_filter

    @classmethod
    def _check_no_null_or_empty_must(cls, node: Any) -> None:
        """Refuse, in a native filter as sent, an explicit null or an empty ``must``.

        Both are dropped when the filter is built, leaving only the other clauses: a list of conditions that came
        out empty would then delete far more than meant.
        """
        if node is None:
            raise ValueError("The metadata filter has a null condition")
        if isinstance(node, dict):
            if node.get("must") == []:
                raise ValueError("The metadata filter has an empty condition")
            node = list(node.values())
        if isinstance(node, list):
            for item in node:
                cls._check_no_null_or_empty_must(item)

    @classmethod
    def _check_native_filter_is_complete(cls, node: Any) -> None:
        """Refuse an empty condition at any depth: Qdrant takes it as "matches everything".

        Empty clause lists next to other clauses (``{"must": [...], "should": []}``) are harmless.
        """
        if isinstance(node, list):
            for item in node:
                cls._check_native_filter_is_complete(item)
        elif isinstance(node, float) and not math.isfinite(node):
            raise ValueError("The metadata filter needs finite numbers")  # sent to the server as null
        elif isinstance(node, dict):
            present = {key: value for key, value in node.items() if value != []}
            if not present or present.get("min_count", 1) < 1:
                raise ValueError("The metadata filter has an empty condition")
            for key, value in present.items():
                conditions = value if isinstance(value, list) else [value]
                if key in QDRANT_CLAUSE_NAMES | {"conditions"} and any(
                    isinstance(c, dict) and c.keys() == {"key"} for c in conditions
                ):
                    raise ValueError("The metadata filter has a field without a condition")
                cls._check_native_filter_is_complete(value)

    def _build_qdrant_filter(self, filter_metadata: Optional[Dict[str, Any]]):
        """
        Build a Qdrant native ``Filter`` object from a PGVector-style filter dict.
        Returns ``None`` when no filter is provided.
        """
        if not filter_metadata:
            return None

        try:
            from qdrant_client.models import Filter
        except ImportError:
            raise ImportError("qdrant-client is required for Qdrant filter building")

        if self._is_qdrant_native_filter(filter_metadata):
            native_dict = filter_metadata
        else:
            native_dict = self._translate_pgvector_filter_to_qdrant(filter_metadata)

        if not native_dict:
            return None

        return Filter(**native_dict)

    def _count_with_content_length_filter(
        self,
        collection_name: str,
        qdrant_filter,
        min_content_length: Optional[int],
        max_content_length: Optional[int],
    ) -> int:
        """In-memory content-length filtering via scroll (capped at 10k points)."""
        try:
            all_docs, _ = self.client.scroll(
                collection_name=collection_name,
                scroll_filter=qdrant_filter,
                with_payload=True,
                with_vectors=False,
                limit=10000,
            )
            if len(all_docs) == 10000:
                logger.warning(
                    "Qdrant count_documents: hit scroll cap of 10000; count may be underestimated"
                )
            count = 0
            for point in all_docs:
                content = (point.payload or {}).get("page_content", "")
                length = len(content)
                if min_content_length is not None and length < min_content_length:
                    continue
                if max_content_length is not None and length > max_content_length:
                    continue
                count += 1
            return count
        except Exception as exc:
            logger.error("Qdrant content-length count error: %s", exc)
            return 0
