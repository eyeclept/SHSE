"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Search backend selector. Config.SEARCH_BACKEND names the implementation
    ("opensearch" by default). Callers obtain the module with get_backend()
    and use the SearchBackend methods below, so swapping the backend is one
    config key ([search] backend).

    Both OpenSearch (services/opensearch.py) and Meilisearch
    (services/meilisearch.py) are implemented and expose the same surface.
    There is no plugin registry: two backends, two branches.
"""
# Imports
import logging
from typing import Any, Protocol, runtime_checkable

# Globals
logger = logging.getLogger(__name__)


@runtime_checkable
class SearchBackend(Protocol):
    """
    Input: implementation module (services/opensearch.py,
           services/meilisearch.py)
    Output: structural type for the search/index operations callers use
    Details:
        Signatures mirror services/opensearch.py; the client keyword is
        injectable so tests can pass a stub. Implementations raise on
        backend failure; callers decide whether to fail closed.
    """

    def get_client(self) -> Any: ...

    def create_index(self, client=None) -> dict: ...

    def wipe_index(self, client=None) -> dict: ...

    def index_document(self, url, port, title, crawled_at, service_nickname,
                       content_type, text, embeddings=None, chunk_size=800,
                       overlap=50, source_type=None, page_url=None,
                       client=None, full_text=True) -> list: ...

    def vector_search(self, query_embedding, k=10, client=None,
                      content_type_prefix=None) -> list: ...
    def bm25_search(self, query, k=10, client=None,
                    content_type=None) -> list: ...
    def count_bm25(self, query, client=None, content_type=None) -> int: ...

    def execute_bm25(self, search_q, page, page_size=10, *, highlight_tags=None,
                     filter_services=None, sort="relevance", client=None) -> tuple: ...

    def get_unvectorized(self, search_after=None, page_size=100, client=None) -> list: ...

    def delete_urls(self, service_nickname, urls, client=None) -> Any: ...

    def delete_stale(self, service_nickname, run_start, client=None) -> dict: ...

    def delete_by_nickname(self, service_nickname, client=None) -> dict: ...


# Functions
def get_backend() -> Any:
    """
    Input: None (reads Config.SEARCH_BACKEND)
    Output: module implementing SearchBackend
    Details:
        "opensearch" returns services/opensearch.py itself, so existing
        patch points and the client cache stay put. "meilisearch" returns
        services/meilisearch.py, which speaks Meilisearch's REST API.
        Any other value is a configuration error and raises ValueError.
    """
    from flask_app.config import Config

    name = (getattr(Config, "SEARCH_BACKEND", "") or "opensearch").strip().lower()
    if name == "opensearch":
        from flask_app.services import opensearch

        return opensearch
    if name == "meilisearch":
        from flask_app.services import meilisearch

        return meilisearch
    logger.error("get_backend: unknown SEARCH_BACKEND %r", name)
    raise ValueError(
        f"unknown SEARCH_BACKEND {name!r}; set [search] backend to 'opensearch'"
    )


if __name__ == "__main__":
    pass
