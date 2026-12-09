from typing import Dict, Optional

from tools.retrieval.retrieval_component import SearchMethod
from utils.logger import get_logger

logger = get_logger(__name__)

DEFAULT_SEARCH_METHOD = "dense"


class SearchMethodFactory:

    # Search methods a caller can request. "hybrid" (dense + lexical, RRF fusion) is a single-value
    # override used by the Silo Playground.
    IMPLEMENTED_SEARCH_METHODS = ("dense", "bm25", "hybrid")

    # Atomic methods selectable in an agent's multiselect rag_search_method list.
    # "hybrid" is excluded here: combining dense+bm25 is expressed by selecting both atomic
    # methods (RetrievalPipeline fuses them via RRF), not by the "hybrid" string.
    MULTISELECT_SEARCH_METHODS = tuple(m for m in IMPLEMENTED_SEARCH_METHODS if m != "hybrid")

    _instances: Dict[str, SearchMethod] = {}

    @staticmethod
    def get_search_method(search_method_name: Optional[str] = None) -> SearchMethod:
        """Return a cached search method instance for the requested name."""

        resolved_name = (search_method_name or DEFAULT_SEARCH_METHOD).lower()

        if resolved_name not in SearchMethodFactory.IMPLEMENTED_SEARCH_METHODS:
            supported = ", ".join(SearchMethodFactory.IMPLEMENTED_SEARCH_METHODS)
            raise ValueError(
                f"Unsupported retrieval search method: {resolved_name}. Supported search methods: {supported}"
            )

        if resolved_name in SearchMethodFactory._instances:
            return SearchMethodFactory._instances[resolved_name]

        logger.info("Initializing retrieval search method: %s", resolved_name)

        # Imported lazily, as before.
        if resolved_name == "dense":
            from tools.retrieval.search_methods.dense_search_method import DenseSearchMethod
            instance = DenseSearchMethod()
        elif resolved_name == "bm25":
            from tools.retrieval.search_methods.bm25_search_method import BM25SearchMethod
            instance = BM25SearchMethod()
        else:
            from tools.retrieval.search_methods.hybrid_search_method import HybridSearchMethod
            instance = HybridSearchMethod()

        SearchMethodFactory._instances[resolved_name] = instance
        return instance
