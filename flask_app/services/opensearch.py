"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    OpenSearch client. Handles BM25 search, vector search, document indexing,
    and index management (wipe, delete by nickname).

    Index schema:
        url             keyword     source URL
        port            integer     source port
        text            text        chunk content (BM25 target)
        embedding       knn_vector  cosine similarity; null if deferred
        title           text        page title from Nutch
        crawled_at      date        last time the crawler visited this URL (updated every crawl)
        last_changed_at date        last time the chunk content actually changed (null until first change)
        service_nickname keyword    user-defined label
        content_type    keyword     MIME type
        page_url        keyword     parent page URL when this document is a page asset (image)
        vectorized      boolean     false until LLM API processes the chunk
        source_type     keyword     ingest method (nutch, oai-pmh, rss, api-push)
        content_hash    keyword     sha256 of chunk text; used for idempotent upsert

    Chunk size: 800 words (tiktoken-checked against a 1600-token safety cap)
    Embedding model: qwen3-vl-embedding-2b (2048 dimensions, MRL 64-2048)
"""
# Imports
import logging
import math
import os
import threading
import tiktoken
from opensearchpy import OpenSearch, RequestsHttpConnection


# Globals
logger = logging.getLogger(__name__)
INDEX_NAME = "shse_pages"
EMBEDDING_DIM = 2048

# Lazily-built, process-wide OpenSearch client. The opensearchpy client (and its
# underlying urllib3 connection pool) is thread-safe for concurrent requests and
# transparently reconnects after a node restart, so a single long-lived instance
# is reused across every request and Huey task instead of rebuilding the TLS
# pool on every call.
_client = None
_client_lock = threading.Lock()

# Set once create_index() has confirmed the index exists with the correct
# settings applied, so later calls in the same process skip the redundant
# put_settings PUT. index_pending calls create_index once per target. Reset
# per-process only. A fresh process re-verifies once, same as _client above.
_index_settings_verified = False
_index_settings_lock = threading.Lock()
_enc = tiktoken.get_encoding("cl100k_base")
_SAFE_EMBED_TOKENS = 1600  # conservative guard under nomic-embed-text's 2048-token limit

# Increment when _chunk_text algorithm changes (overlap, size, tokenizer).
# Stored on every chunk so stale chunks from old algorithms are detectable.
CHUNK_ALGO_VERSION = 2  # v1=non-overlapping 800w, v2=800w/50w-overlap+tiktoken

INDEX_BODY = {
    "settings": {
        "index": {
            "knn": True,
            "number_of_shards": 1,
            "number_of_replicas": 0,
            "max_result_window": 100000,
        }
    },
    "mappings": {
        "properties": {
            "url":              {"type": "keyword"},
            "port":             {"type": "integer"},
            "text":             {"type": "text"},
            "embedding":        {"type": "knn_vector", "dimension": EMBEDDING_DIM},
            "title":            {"type": "text"},
            "crawled_at":       {"type": "date"},
            "last_changed_at":  {"type": "date"},
            "service_nickname": {"type": "keyword"},
            "content_type":     {"type": "keyword"},
            "page_url":         {"type": "keyword"},
            "vectorized":       {"type": "boolean"},
            "source_type":      {"type": "keyword"},
            "content_hash":     {"type": "keyword"},
            "chunk_algo":       {"type": "short"},
        }
    },
}

# Functions
def _tls_kwargs():
    """
    Input: None (reads Config.INTERNAL_TLS_VERIFY and Config.INTERNAL_TLS_CA)
    Output: dict of OpenSearch TLS kwargs (verify_certs and optionally ca_certs)
    Details:
        Honours the INTERNAL_TLS_VERIFY knob, but only verifies when a CA bundle
        is also configured - without one, a self-signed internal cert cannot be
        validated, so verifying would break the connection. When verification is
        requested but no CA bundle is set, verification is disabled and a warning
        is logged so the misconfiguration is visible rather than silent.
    """
    from flask_app.config import Config
    if Config.INTERNAL_TLS_VERIFY and Config.INTERNAL_TLS_CA:
        return {"verify_certs": True, "ca_certs": Config.INTERNAL_TLS_CA}
    if Config.INTERNAL_TLS_VERIFY and not Config.INTERNAL_TLS_CA:
        logger.warning(
            "INTERNAL_TLS_VERIFY is set but no [tls] ca_cert is configured; "
            "OpenSearch certificate verification is disabled. Provide a CA bundle "
            "to enable verification of the internal TLS connection."
        )
    return {"verify_certs": False}


def get_client():
    """
    Input: None
    Output: OpenSearch client instance
    Details:
        Returns a lazily-constructed, process-wide singleton client. The first
        call builds it from Config; later calls reuse the same instance so the
        TLS handshake and connection pool are set up once, not per request or
        per indexed document. Thread-safe via double-checked locking. Callers
        that need a different client (tests) still pass one explicitly.
    """
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            from flask_app.config import Config
            _client = OpenSearch(
                hosts=[{"host": Config.OPENSEARCH_HOST, "port": Config.OPENSEARCH_PORT}],
                http_auth=(Config.OPENSEARCH_USER, Config.OPENSEARCH_PASSWORD),
                use_ssl=True,
                connection_class=RequestsHttpConnection,
                **_tls_kwargs(),
                # Fail fast instead of degrading slowly: a routable-but-dead node
                # (e.g. a powered-off VM whose subnet is still up) otherwise
                # triggers the default 4-attempt retry storm (~12s/call). One
                # attempt under the default 10s timeout keeps search responsive.
                # Transient crawl/index blips are covered by Huey task retries.
                max_retries=0,
                retry_on_timeout=False,
            )
    return _client


def create_index(client=None):
    """
    Input: client - optional OpenSearch client; creates one if not supplied
    Output: dict - OpenSearch API response body
    Details:
        Creates the shse_pages index with full knn_vector schema. If the index
        already exists, applies max_result_window when this process has not
        verified settings yet, then returns. wipe_index() drops the index and
        calls this to recreate it. After this process has confirmed
        max_result_window is applied, later calls skip re-applying it.
        index_pending calls this once per target; other pipelines call it at
        the start of their run.
    """
    global _index_settings_verified
    if client is None:
        client = get_client()

    if client.indices.exists(index=INDEX_NAME):
        if not _index_settings_verified:
            with _index_settings_lock:
                if not _index_settings_verified:
                    # Apply max_result_window even to pre-existing indexes. It is a
                    # dynamic setting so no rebuild is required.
                    client.indices.put_settings(
                        index=INDEX_NAME,
                        body={"index": {"max_result_window": 100000}},
                    )
                    _index_settings_verified = True
        return {"acknowledged": True, "index": INDEX_NAME, "already_exists": True}

    resp = client.indices.create(index=INDEX_NAME, body=INDEX_BODY)
    _index_settings_verified = True
    return resp


def _append_safe_chunks(word_list, out):
    """
    Input: word_list - list of whitespace-split words; out - list to append to
    Output: None (appends to out in place)
    Details:
        Recursively halves word_list at the midpoint until each piece is within
        _SAFE_EMBED_TOKENS. Preserves word boundaries; never cuts a word in half.
        Used as a failover inside _chunk_text for chunks that would otherwise
        exceed nomic-embed-text's 2048-token architectural limit.
    """
    if not word_list:
        return
    text = " ".join(word_list)
    if len(_enc.encode(text)) <= _SAFE_EMBED_TOKENS or len(word_list) == 1:
        if text:
            out.append(text)
        return
    mid = len(word_list) // 2
    _append_safe_chunks(word_list[:mid], out)
    _append_safe_chunks(word_list[mid:], out)


def _chunk_text(text, chunk_size=800, overlap=50):
    """
    Input: text - string to split;
           chunk_size - target words per chunk (default 800);
           overlap - words shared between adjacent chunks (default 50)
    Output: list of non-empty string chunks
    Details:
        Overlapping word-based chunking. Adjacent chunks share `overlap` words
        so context is not cut at chunk boundaries (improves RAG
        retrieval quality). Chunk identity depends only on position (chunk_index),
        not content, so the idempotent upsert in index_document works correctly.
        If any chunk exceeds _SAFE_EMBED_TOKENS (measured by tiktoken cl100k_base),
        it is recursively halved at word boundaries via _append_safe_chunks.
        This handles dense technical content (code, URLs, mixed special characters)
        whose word count is 800 but whose subword token count can exceed 2048.
    """
    words = text.split()
    if not words:
        return []
    step = max(1, chunk_size - overlap)
    result = []
    i = 0
    while i < len(words):
        chunk_words = words[i : i + chunk_size]
        if not chunk_words:
            break
        _append_safe_chunks(chunk_words, result)
        if i + len(chunk_words) >= len(words):
            break
        i += step
    return result


def _item_ok(item):
    """
    Input: item - dict, one element of an OpenSearch bulk response 'items' list
    Output: bool - True when the item's HTTP status is 2xx
    Details: Each item has exactly one key ('index', 'update', 'delete', ...)
        whose value carries the per-action result, including 'status'.
    """
    op = next(iter(item), None)
    if op is None:
        return False
    return 200 <= item[op].get("status", 0) < 300


def _bulk_with_retry(client, bulk_body, context, max_attempts=3, backoff_base=1.0):
    """
    Input:
        client       - OpenSearch client
        bulk_body    - list, alternating action-line/doc-line pairs for client.bulk()
        context      - str, human-readable label (source URL) used in log lines
        max_attempts - int, total bulk attempts including the first (default 3)
        backoff_base - float, seconds; attempt N sleeps backoff_base * 2**(N-1)
    Output: list of bulk response items, one per action in bulk_body, in original order
    Details:
        OpenSearch's bulk() call returns HTTP 200 with per-item status codes even when
        individual actions fail — e.g. status 429 when a node's bulk queue is full,
        which happens routinely when a large crawl (thousands of documents) submits
        one bulk request per page back-to-back. The opensearch-py client does not
        raise for this; only the top-level `errors` flag signals it, and the previous
        implementation never checked it, so rejected items were silently counted as
        indexed. The common case (errors=False) returns the API response's items
        list unchanged. Once `errors` is true, retries only the action/doc pairs that
        actually failed, with exponential backoff. Items still failing after
        max_attempts are logged at ERROR (not raised — one page's write failure must
        not abort a crawl of thousands of other pages) and returned as-is so the
        response accurately reflects what was actually written.
    """
    import time

    resp = client.bulk(body=bulk_body)
    if not resp.get("errors"):
        return resp.get("items", [])

    pair_count = len(bulk_body) // 2
    items = list(resp.get("items", []))
    while len(items) < pair_count:
        items.append({})
    body_pairs = [(bulk_body[2 * i], bulk_body[2 * i + 1]) for i in range(pair_count)]
    pending = [i for i in range(pair_count) if not _item_ok(items[i])]

    attempt = 1
    while pending and attempt < max_attempts:
        logger.warning(
            "index_document: %d bulk item(s) failed for %s (attempt %d/%d) — retrying",
            len(pending), context, attempt, max_attempts,
        )
        time.sleep(backoff_base * (2 ** (attempt - 1)))
        attempt += 1
        retry_body = []
        for i in pending:
            retry_body.extend(body_pairs[i])
        retry_items = client.bulk(body=retry_body).get("items", [])
        still_pending = []
        for slot, i in enumerate(pending):
            item = retry_items[slot] if slot < len(retry_items) else {}
            items[i] = item
            if not _item_ok(item):
                still_pending.append(i)
        pending = still_pending

    for i in pending:
        item = items[i] or {}
        op = next(iter(item), None)
        detail = item.get(op, {}) if op else {}
        logger.error(
            "index_document: bulk write permanently failed for %s (doc_id=%s) after %d attempt(s) — %s",
            context, detail.get("_id"), attempt, detail.get("error"),
        )
    return items


def index_document(url, port, title, crawled_at, service_nickname, content_type, text,
                   embeddings=None, chunk_size=800, overlap=50, source_type=None,
                   page_url=None, client=None, full_text=True):
    """
    Input: url, port, title, crawled_at, service_nickname, content_type - document metadata;
           text - full document text to chunk and index;
           embeddings - optional list of vectors, one per chunk; None triggers deferred path;
           chunk_size - target words per chunk (default 800);
           overlap - words shared between adjacent chunks (default 50);
           source_type - ingest method label (e.g. "nutch", "oai-pmh", "rss", "api-push");
           page_url - parent page URL when the document is a page asset (image);
           full_text - False for a links-only pass, where text is just the title;
           client - optional OpenSearch client
    Output: list of OpenSearch bulk response items, one per written chunk (skipped chunks
           absent); items that still failed after the retry-with-backoff attempts inside
           _bulk_with_retry are included as-is with their error detail
    Details:
        Splits text into overlapping word-based chunks via _chunk_text. Document ID is
        sha256(url + chunk_index), making every write an idempotent upsert. Uses mget to
        fetch all existing chunks in one round-trip, then bulk to write all changed chunks
        in one round-trip. Replaces the previous N+1 individual GET/index calls.
        If an existing document with the same content_hash is unchanged, only crawled_at
        is updated. When embeddings is provided, each chunk is stored with its vector and
        vectorized=true. When None (LLM API unavailable), chunks are stored with
        embedding=null and vectorized=false for deferred processing.
    """
    import hashlib

    if client is None:
        client = get_client()

    chunks = _chunk_text(text, chunk_size, overlap)
    if not chunks:
        return []

    # Build all IDs and hashes upfront
    doc_ids = [hashlib.sha256(f"{url}{i}".encode()).hexdigest() for i in range(len(chunks))]
    content_hashes = [hashlib.sha256(c.encode()).hexdigest() for c in chunks]

    # Single mget to fetch all existing chunks
    mget_resp = client.mget(index=INDEX_NAME, body={"ids": doc_ids})
    existing = {d["_id"]: d for d in mget_resp["docs"]}

    # Build bulk body
    bulk_body = []
    for i, (chunk, doc_id, content_hash) in enumerate(zip(chunks, doc_ids, content_hashes)):
        ex = existing.get(doc_id, {})
        if ex.get("found"):
            src = ex.get("_source", {})
            if (src.get("content_hash") == content_hash
                    and src.get("chunk_algo") == CHUNK_ALGO_VERSION):
                # Content unchanged. Bump crawled_at (and page_url when the
                # caller supplies one) via partial update.
                update_doc = {"crawled_at": crawled_at}
                if page_url is not None:
                    update_doc["page_url"] = page_url
                bulk_body.append({"update": {"_index": INDEX_NAME, "_id": doc_id}})
                bulk_body.append({"doc": update_doc})
                continue

        if embeddings is not None and i < len(embeddings):
            embedding = embeddings[i]
            vectorized = True
        else:
            embedding = None
            vectorized = False

        doc = {
            "url": url,
            "port": port,
            "title": title,
            "crawled_at": crawled_at,
            "last_changed_at": crawled_at,
            "service_nickname": service_nickname,
            "content_type": content_type,
            "page_url": page_url,
            "text": chunk,
            "full_text": full_text,
            "embedding": embedding,
            "vectorized": vectorized,
            "source_type": source_type,
            "content_hash": content_hash,
            "chunk_algo": CHUNK_ALGO_VERSION,
        }
        bulk_body.append({"index": {"_index": INDEX_NAME, "_id": doc_id}})
        bulk_body.append(doc)

    if not bulk_body:
        return []

    return _bulk_with_retry(client, bulk_body, context=url)


def vector_search(query_embedding, k=10, client=None, content_type_prefix=None):
    """
    Input: query_embedding - list of floats (length EMBEDDING_DIM);
           k - max results to return (default 10);
           client - optional OpenSearch client;
           content_type_prefix - optional str, restricts hits to documents whose
                                 content_type keyword starts with this prefix
    Output: list of hit dicts (each contains _source fields and _score)
    Details:
        Runs a k-NN query against the embedding field using cosine similarity.
        The index must have been created with knn=true and the embedding field
        typed as knn_vector. Only documents with vectorized=true will have a
        non-null embedding and participate in the ranking. When
        content_type_prefix is set (e.g. "image/"), the prefix filter runs as
        part of the k-NN clause so it does not change the k the engine returns.
    """
    if client is None:
        client = get_client()

    knn = {
        "embedding": {
            "vector": query_embedding,
            "k": k,
        }
    }
    if content_type_prefix:
        knn["filter"] = {"prefix": {"content_type": content_type_prefix}}

    body = {
        "size": k,
        "query": {"knn": knn},
    }

    response = client.search(index=INDEX_NAME, body=body)
    return response["hits"]["hits"]


def bm25_search(query, k=10, client=None, content_type=None):
    """
    Input: query - search string; k - max results to return (default 10);
           client - optional OpenSearch client;
           content_type - exact content_type to keep, or None for every document
    Output: list of hit dicts (each contains _source fields and _score)
    Details:
        Runs a multi_match best_fields query across `text` and `title` (title
        boosted 2x) with fuzziness=AUTO for typo tolerance. prefix_length=1
        prevents fuzzing the leading character to avoid overly broad matches.
        `collapse` on `url` returns at most one (the top-scoring) chunk per
        page. A long page is indexed as many chunks sharing one url.
        Without this every matching chunk would appear as its own result.
    """
    if client is None:
        client = get_client()

    body = {
        "size": k,
        "collapse": {"field": "url"},
        "query": {
            "bool": {
                "should": [
                    # Exact phrase in title scores highest. Prevents fuzzy tokens
                    # (e.g. "America") from floating unrelated pages above the target.
                    {
                        "match_phrase": {
                            "title": {"query": query, "boost": 4},
                        }
                    },
                    {
                        "multi_match": {
                            "query": query,
                            "fields": ["title^2", "text"],
                            "type": "best_fields",
                            "fuzziness": "AUTO",
                            "prefix_length": 1,
                        }
                    },
                ]
            }
        },
    }

    if content_type:
        body["query"]["bool"]["filter"] = [{"term": {"content_type": content_type}}]

    response = client.search(index=INDEX_NAME, body=body)
    return response["hits"]["hits"]


def execute_bm25(search_q, page, page_size=10, *,
                 highlight_tags=None, filter_services=None,
                 sort="relevance", client=None):
    """
    Input:
        search_q        - str, query to send to OpenSearch (already preprocessed)
        page            - int, 1-indexed page number
        page_size       - int, results per page (default 10)
        highlight_tags  - tuple (pre, post) or None for plain-text snippets
        filter_services - list[str] | None, service_nickname filter
        sort            - str, one of 'relevance', 'date_desc', 'date_asc'
        client          - optional OpenSearch client (injectable for tests)
    Output:
        tuple (took_ms, total, page_count, hits, sources)
            took_ms    - int, milliseconds reported by OpenSearch
            total      - int, distinct matching pages (post-collapse)
            page_count - int, number of pages
            hits       - list of raw OpenSearch hit dicts
            sources    - list of {name, n} service facet dicts
    Details:
        Builds the dork-aware BM25 body, runs it, and translates the response
        into the tuple search.execute_bm25 returns. Lives here so the service
        layer can delegate to the configured backend without knowing the query
        DSL. bm25_body_with_dorks is imported lazily: services/search.py imports
        the backend selector, and a module-level import would cycle.
    """
    from flask_app.services.search import bm25_body_with_dorks

    if client is None:
        client = get_client()

    body = bm25_body_with_dorks(
        search_q, page=page, page_size=page_size,
        highlight_tags=highlight_tags,
        filter_services=filter_services,
        sort=sort,
    )
    resp = client.search(index=INDEX_NAME, body=body)
    took_ms = resp.get("took", 0)
    # hits.total counts raw per-chunk matches, not the collapsed (distinct
    # url) result set _base_bm25_body `collapse` actually returns. The
    # distinct_urls cardinality agg gives the count that matches what
    # pagination will show. Falls back to the raw count when the agg is
    # absent (e.g. older/minimal test mocks) rather than crashing.
    total = resp.get("aggregations", {}).get("distinct_urls", {}).get("value")
    if total is None:
        total = resp["hits"]["total"]["value"]
    page_count = max(1, math.ceil(total / page_size))
    hits = resp["hits"]["hits"]
    buckets = resp.get("aggregations", {}).get("by_service", {}).get("buckets", [])
    # Same pre-/post-collapse mismatch as `total` above: doc_count is the raw
    # per-chunk count for that service, not the distinct-page count. Prefer
    # the nested distinct_urls cardinality sub-agg. Fall back to doc_count
    # when it is absent (older/minimal test mocks) rather than crashing.
    sources = [
        {"name": b["key"], "n": b.get("distinct_urls", {}).get("value", b["doc_count"])}
        for b in buckets
    ]
    return took_ms, total, page_count, hits, sources


def count_bm25(query, client=None, content_type=None):
    """
    Input: query - search string; client - optional OpenSearch client;
           content_type - exact content_type filter, or None for all
    Output: int - matching document count
    Details:
        Mirrors the Meili helper so the tab strip gets both totals from
        whichever backend is configured.
    """
    if client is None:
        client = get_client()
    bool_q = {
        "must": [{"multi_match": {"query": query, "fields": ["title^2", "text"]}}],
    }
    if content_type:
        bool_q["filter"] = [{"term": {"content_type": content_type}}]
    resp = client.count(index=INDEX_NAME, body={"query": {"bool": bool_q}})
    return int(resp.get("count", 0))


def get_unvectorized(search_after=None, page_size=100, client=None):
    """
    Input: search_after - sort value list from the last hit of the previous page
                          (None for the first page);
           page_size - documents per page (default 100);
           client - optional OpenSearch client
    Output: list of hit dicts (each contains _id, _source, and sort fields)
    Details:
        Returns a single page of documents where vectorized=false, ordered by
        _doc for stable cursor-based pagination. Callers pass hits[-1]["sort"]
        as search_after on the next call until an empty list is returned.
        Uses search_after instead of from/size to avoid the 10 000-document
        max_result_window limit.
    """
    if client is None:
        client = get_client()

    body = {
        "size": page_size,
        "query": {
            "term": {
                "vectorized": False,
            }
        },
        "sort": [{"_doc": "asc"}],
    }
    if search_after is not None:
        body["search_after"] = search_after

    response = client.search(index=INDEX_NAME, body=body)
    return response["hits"]["hits"]


def wipe_index(client=None):
    """
    Input: client - optional OpenSearch client
    Output: dict with 'deleted' (document count before the drop), 'recreated'
            (True), and 'index' (the create_index response)
    Details:
        Deletes the shse_pages index outright and recreates it from INDEX_BODY.
        Deleting the index, rather than a delete-by-query, is required when the
        mapping or the knn_vector dimension changes: those settings are fixed
        at creation time and removing documents leaves them untouched.
    """
    if client is None:
        client = get_client()

    deleted = 0
    try:
        deleted = client.count(index=INDEX_NAME).get("count", 0)
    except Exception:
        logger.warning(
            "wipe_index: could not count documents before dropping %s",
            INDEX_NAME, exc_info=True,
        )

    client.indices.delete(index=INDEX_NAME, ignore=[404])
    created = create_index(client=client)
    return {"deleted": deleted, "recreated": True, "index": created}


def delete_by_nickname(service_nickname, client=None):
    """
    Input: service_nickname - keyword value to match; client - optional OpenSearch client
    Output: dict - OpenSearch delete-by-query response (includes 'deleted' count)
    Details:
        Issues a delete-by-query against the term value of the service_nickname
        keyword field. Only documents whose service_nickname matches exactly are
        removed; all other documents are untouched.
    """
    if client is None:
        client = get_client()

    body = {
        "query": {
            "term": {
                "service_nickname": service_nickname,
            }
        }
    }

    return client.delete_by_query(index=INDEX_NAME, body=body, params={"conflicts": "proceed"})


def delete_urls(service_nickname, urls, client=None):
    """
    Input: service_nickname - keyword value identifying the target;
           urls - URL strings the caller proved gone;
           client - optional OpenSearch client
    Output: dict - delete-by-query response, or None for an empty list
    Details:
        Deletes only documents whose url is in the given list, so pages that
        were merely skipped (304 or unchanged) stay in the index.
    """
    urls = [u for u in urls if u]
    if not urls:
        return None
    if client is None:
        client = get_client()

    body = {
        "query": {
            "bool": {
                "must": [
                    {"term": {"service_nickname": service_nickname}},
                    {"terms": {"url": urls}},
                ]
            }
        }
    }

    return client.delete_by_query(index=INDEX_NAME, body=body, params={"conflicts": "proceed"})


def delete_stale(service_nickname, run_start, client=None):
    """
    Input: service_nickname - keyword value identifying the target;
           run_start - ISO 8601 timestamp string marking the beginning of the crawl run;
           client - optional OpenSearch client
    Output: dict - OpenSearch delete-by-query response (includes 'deleted' count)
    Details:
        Deletes all documents for a given service_nickname whose crawled_at timestamp
        is strictly before run_start. Call this at the end of a crawl run after all
        current pages have been upserted so that removed pages are purged from the index.
        Uses a bool/must query combining a term filter on service_nickname and a range
        filter on crawled_at.
    """
    if client is None:
        client = get_client()

    body = {
        "query": {
            "bool": {
                "must": [
                    {"term": {"service_nickname": service_nickname}},
                    {"range": {"crawled_at": {"lt": run_start}}},
                ]
            }
        }
    }

    return client.delete_by_query(index=INDEX_NAME, body=body, params={"conflicts": "proceed"})


if __name__ == "__main__":
    resp = create_index()
    print(resp)
