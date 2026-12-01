"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Meilisearch backend. Same surface as services/opensearch.py (see
    services/index_backend.py SearchBackend), implemented over Meilisearch's
    REST API with requests (already a dependency; no meilisearch client
    package).

    Index: shse_pages. Each document is a page chunk. Primary key `id` is
    sha256(url + chunk_index), the same value OpenSearch stores as _id, so a
    reindex maps one store onto the other.

    Settings: title and text are searchable; service_nickname, content_type,
    url, vectorized and crawled_ts are filterable; crawled_ts is sortable.
    crawled_at stays an ISO string for display. Meilisearch range filters
    compare numbers, so the crawl timestamp is also stored as epoch
    milliseconds in crawled_ts.
    Embeddings live in each document's `_vectors.default` under a
    `userProvided` embedder named `default` with EMBEDDING_DIM dimensions, so
    Meilisearch never needs an embedding model of its own and hybrid search
    reuses the same vectors as the OpenSearch backend.

    Chunking (_chunk_text, CHUNK_ALGO_VERSION) is imported from
    services/opensearch.py so both backends split text identically.
"""
# Imports
import hashlib
import json
import logging
import math
import threading
from datetime import datetime, timezone
import time

import requests

from flask_app.services.opensearch import CHUNK_ALGO_VERSION, EMBEDDING_DIM, _chunk_text

# Globals
logger = logging.getLogger(__name__)
INDEX_NAME = "shse_pages"
EMBEDDER_NAME = "default"
PRIMARY_KEY = "id"
REQUEST_TIMEOUT = 10

INDEX_SETTINGS = {
    "searchableAttributes": ["title", "text"],
    "filterableAttributes": [
        "service_nickname",
        "content_type",
        "url",
        "vectorized",
        "crawled_ts",
    ],
    "sortableAttributes": ["crawled_ts"],
    # Match OpenSearch's max_result_window so deep pagination does not hit
    # Meilisearch's 1000-hit default ceiling.
    "pagination": {"maxTotalHits": 100000},
    "embedders": {
        EMBEDDER_NAME: {
            "source": "userProvided",
            "dimensions": EMBEDDING_DIM,
        }
    },
}

# Lazily-built, process-wide client. requests.Session pools connections and is
# thread-safe for concurrent requests, so one instance serves every request and
# Huey task. Lazy so importing this module does not connect or read Config.
_client = None
_client_lock = threading.Lock()


# Functions
def _quote(value):
    """
    Input:  value - str to embed in a Meilisearch filter expression
    Output: str - double-quoted, JSON-escaped string literal
    Details:
        Meilisearch filters take a string literal in double quotes. json.dumps
        escapes embedded quotes and backslashes, so a user-supplied nickname or
        URL cannot break out of the literal and change the filter.
    """
    return json.dumps(str(value))


def _cursor_offset(search_after):
    """
    Input:  search_after - None, int offset, or list/tuple whose first element
                           is the offset (shape the vectorize task passes)
    Output: int - offset for the next page
    Details:
        Meilisearch has no search_after cursor, only offset/limit. The
        OpenSearch backend returns hits[-1]["sort"] (a list); here that list is
        [offset] and is read back into an int. Anything unparseable restarts at
        0 with a warning rather than crashing a vectorize run.
    """
    if search_after is None:
        return 0
    if isinstance(search_after, bool):
        logger.warning("meilisearch: unusable cursor %r; starting at offset 0", search_after)
        return 0
    if isinstance(search_after, int):
        return max(0, search_after)
    if isinstance(search_after, (list, tuple)) and search_after:
        try:
            return max(0, int(search_after[0]))
        except (TypeError, ValueError):
            logger.warning("meilisearch: unusable cursor %r; starting at offset 0", search_after)
            return 0
    logger.warning("meilisearch: unusable cursor %r; starting at offset 0", search_after)
    return 0


def _iso_to_ms(value):
    """
    Input: value - ISO 8601 string from the crawler, or None
    Output: int epoch milliseconds, or 0 when unparseable
    """
    if not value:
        return 0
    try:
        # Crawler timestamps are naive UTC (utcnow). Read a naive value as UTC;
        # local-time interpretation would shift the cutoff by the host offset.
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return int(stamp.timestamp() * 1000)
    except (TypeError, ValueError):
        logger.warning("meilisearch: unusable timestamp %r", value)
        return 0


def _to_hit(raw):
    """
    Input:  raw - one document dict from a Meilisearch search response
    Output: dict - OpenSearch-shaped hit {"_id", "_score", "_source", ["highlight"]}
    Details:
        Callers (routes/ui templates, services/search.py) read hits in the
        OpenSearch shape, so every Meilisearch hit is translated once here.
        Meilisearch metadata keys start with "_" and are dropped; the primary
        key becomes _id, and _rankingScore (present when showRankingScore is
        requested) becomes _score. A highlighted _formatted value is exposed
        under highlight with the same single-element list shape templates
        already consume.
    """
    source = {
        key: value
        for key, value in raw.items()
        if not key.startswith("_") and key != PRIMARY_KEY
    }
    hit = {
        "_id": raw.get(PRIMARY_KEY, ""),
        "_score": float(raw.get("_rankingScore") or 0.0),
        "_source": source,
    }
    formatted = raw.get("_formatted")
    if isinstance(formatted, dict):
        highlight = {
            field: [formatted[field]]
            for field in ("title", "text")
            if isinstance(formatted.get(field), str) and formatted[field]
        }
        if highlight:
            hit["highlight"] = highlight
    return hit


class MeiliClient:
    """
    Minimal Meilisearch HTTP client: connection-pooled session, JSON in/out,
    bearer auth, and raise_for_status so callers see failures as exceptions.
    """

    def __init__(self, base_url, api_key="", timeout=REQUEST_TIMEOUT):
        """
        Input:  base_url - e.g. "http://meilisearch:7700";
                api_key - master (or admin) key, "" when the server has none;
                timeout - per-request seconds
        Output: MeiliClient
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        if api_key:
            self.session.headers["Authorization"] = f"Bearer {api_key}"

    def request(self, method, path, json=None, params=None):
        """
        Input:  method - HTTP verb; path - path under base_url;
                json - request body; params - query string values
        Output: dict - decoded JSON response, or {} for an empty body
        Details:
            Raises requests.HTTPError on 4xx/5xx after logging the failure.
        """
        url = f"{self.base_url}{path}"
        try:
            resp = self.session.request(
                method, url, json=json, params=params, timeout=self.timeout,
            )
            resp.raise_for_status()
        except requests.RequestException:
            logger.exception("MeiliClient: %s %s failed", method, url)
            raise
        if not resp.content:
            return {}
        return resp.json()

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, json=None, params=None):
        return self.request("POST", path, json=json, params=params)

    def patch(self, path, json=None):
        return self.request("PATCH", path, json=json)

    def delete(self, path, json=None, params=None):
        return self.request("DELETE", path, json=json, params=params)

    def search(self, index, body):
        """
        Input:  index - index uid; body - Meilisearch search payload
        Output: dict - search response
        Details:
            Single entry point for reads, so a test or caller can substitute a
            client double with only this method (plus post/patch/delete).
        """
        return self.post(f"/indexes/{index}/search", json=body)

    def exists(self, index):
        """
        Input:  index - index uid
        Output: bool - True when the index is present
        Details:
            404 means "not there"; any other non-2xx raises, so a permission or
            transport failure is not mistaken for a missing index.
        """
        resp = self.session.request(
            "GET", f"{self.base_url}/indexes/{index}", timeout=self.timeout,
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return True


def get_client():
    """
    Input:  None (reads Config.MEILI_HOST, MEILI_PORT, MEILI_KEY)
    Output: MeiliClient - process-wide singleton
    Details:
        Built once, lazily, under a lock. Tests and callers that need a
        different server pass their own client explicitly.
    """
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is None:
            from flask_app.config import Config

            _client = MeiliClient(
                f"http://{Config.MEILI_HOST}:{Config.MEILI_PORT}",
                api_key=getattr(Config, "MEILI_KEY", ""),
            )
    return _client


def _wait_for_task(client, task_uid, timeout=10.0):
    """
    Input:  client - MeiliClient; task_uid - uid from an accepted write;
            timeout - seconds to wait before giving up
    Output: dict - final task record (or the last polled record on timeout)
    Details:
        Meilisearch processes writes asynchronously. Tasks run in submission
        order, so waiting for a delete to succeed before creating the index
        again is what keeps wipe_index deterministic.
    """
    deadline = time.monotonic() + timeout
    record = {}
    while time.monotonic() < deadline:
        record = client.get(f"/tasks/{task_uid}")
        if record.get("status") == "succeeded":
            return record
        if record.get("status") in ("failed", "canceled"):
            logger.warning(
                "meilisearch: task %s ended %s: %s",
                task_uid, record.get("status"), record.get("error"),
            )
            return record
        time.sleep(0.1)
    logger.warning("meilisearch: task %s did not finish within %.1fs", task_uid, timeout)
    return record


def create_index(client=None):
    """
    Input:  client - optional MeiliClient
    Output: dict - {"acknowledged": True, "index": INDEX_NAME, "already_exists": bool}
    Details:
        Creates the index with primaryKey `id` when absent, then PATCHes the
        full settings (searchable, filterable, sortable, embedders). The PATCH
        is idempotent and is applied on every call, so a settings change in
        INDEX_SETTINGS propagates on the next crawl without a manual wipe.
    """
    if client is None:
        client = get_client()
    try:
        client.patch("/experimental-features", json={"vectorStore": True})
    except requests.HTTPError:
        logger.warning("create_index: could not enable vectorStore", exc_info=True)


    already_exists = client.exists(INDEX_NAME)
    if not already_exists:
        try:
            client.post("/indexes", json={"uid": INDEX_NAME, "primaryKey": PRIMARY_KEY})
        except requests.HTTPError as exc:
            # Two crawl jobs can reach create_index together; the loser of the
            # race must not fail the crawl when the index now exists.
            if getattr(exc.response, "status_code", None) != 409:
                raise
            logger.warning("create_index: %s was created concurrently", INDEX_NAME)
    client.patch(f"/indexes/{INDEX_NAME}/settings", json=INDEX_SETTINGS)
    return {"acknowledged": True, "index": INDEX_NAME, "already_exists": already_exists}


def wipe_index(client=None):
    """
    Input:  client - optional MeiliClient
    Output: dict - {"deleted": doc count, "recreated": True, "index": create response}
    Details:
        Drops the index and recreates it with fresh settings. Required when the
        embedder dimensions or filterable attributes change, because those
        settings are fixed on the index rather than per document. Waits for the
        delete task so the recreate cannot race the still-existing index.
    """
    if client is None:
        client = get_client()

    deleted = 0
    if client.exists(INDEX_NAME):
        stats = client.get(f"/indexes/{INDEX_NAME}/stats")
        deleted = int(stats.get("numberOfDocuments", 0) or 0)
        task = client.delete(f"/indexes/{INDEX_NAME}")
        if task.get("taskUid") is not None:
            _wait_for_task(client, task["taskUid"])

    created = create_index(client=client)
    return {"deleted": deleted, "recreated": True, "index": created}


def index_document(url, port, title, crawled_at, service_nickname, content_type, text,
                   embeddings=None, chunk_size=800, overlap=50, source_type=None,
                   page_url=None, client=None, full_text=True):
    """
    Input:  url, port, title, crawled_at, service_nickname, content_type - metadata;
            text - full document text to chunk and index;
            embeddings - optional list of vectors, one per chunk;
            chunk_size - target words per chunk (default 800);
            overlap - words shared between adjacent chunks (default 50);
            source_type - ingest method label (nutch, oai-pmh, rss, api-push);
            page_url - parent page URL when the document is a page asset;
            full_text - False for a links-only pass, where text is just the title;
            client - optional MeiliClient
    Output: list of {"_id", "status", "taskUid"} - one entry per submitted chunk
    Details:
        Chunking is shared with the OpenSearch backend. The document id is
        sha256(url + chunk_index), so repeated crawls update the same documents
        instead of appending duplicates. Embeddings, when supplied for a chunk,
        are stored as `_vectors.default` and vectorized=true; a missing or None
        vector leaves the chunk unvectorized for the deferred Huey pass.
        Writes use POST /documents, which replaces each whole document, so a
        re-crawl without embeddings clears that chunk's old vectors and the
        deferred pass re-embeds it.
    """

    if client is None:
        client = get_client()

    chunks = _chunk_text(text, chunk_size, overlap)
    if not chunks:
        return []

    documents = []
    for index, chunk in enumerate(chunks):
        embedding = None
        if embeddings is not None and index < len(embeddings):
            embedding = embeddings[index]
        vectorized = embedding is not None
        document = {
            PRIMARY_KEY: hashlib.sha256(f"{url}{index}".encode()).hexdigest(),
            "url": url,
            "port": port,
            "title": title,
            "crawled_at": crawled_at,
            "crawled_ts": _iso_to_ms(crawled_at),
            "last_changed_at": crawled_at,
            "service_nickname": service_nickname,
            "content_type": content_type,
            "page_url": page_url,
            "text": chunk,
            "full_text": full_text,
            "vectorized": vectorized,
            "source_type": source_type,
            "content_hash": hashlib.sha256(chunk.encode()).hexdigest(),
            "chunk_algo": CHUNK_ALGO_VERSION,
        }
        if vectorized:
            document["_vectors"] = {EMBEDDER_NAME: [float(v) for v in embedding]}
        else:
            document["_vectors"] = {EMBEDDER_NAME: None}
        documents.append(document)

    resp = client.post(f"/indexes/{INDEX_NAME}/documents", json=documents)
    task_uid = resp.get("taskUid")
    if task_uid is not None and hasattr(client, "get"):
        record = _wait_for_task(client, task_uid)
        if record.get("status") == "failed":
            logger.warning(
                "index_document: Meilisearch task %s failed: %s",
                task_uid, record.get("error"),
            )
    return [
        {"_id": document[PRIMARY_KEY], "status": 202, "taskUid": task_uid}
        for document in documents
    ]


def apply_embeddings(id_to_vec, client=None):
    """
    Input:  id_to_vec - dict of document id to embedding list
            client - optional MeiliClient
    Output: int - documents written
    Details:
        Meilisearch POST /documents replaces the whole document. Fetch each
        id, merge _vectors and vectorized, then POST the batch.
    """
    if client is None:
        client = get_client()
    if not id_to_vec:
        return 0
    documents = []
    for doc_id, embedding in id_to_vec.items():
        if embedding is None:
            continue
        try:
            existing = client.get(f"/indexes/{INDEX_NAME}/documents/{doc_id}")
        except requests.HTTPError:
            logger.warning("apply_embeddings: skip missing id %s", doc_id, exc_info=True)
            continue
        existing["_vectors"] = {EMBEDDER_NAME: [float(v) for v in embedding]}
        existing["vectorized"] = True
        documents.append(existing)
    if not documents:
        return 0
    client.post(f"/indexes/{INDEX_NAME}/documents", json=documents)
    return len(documents)


def vector_search(query_embedding, k=10, client=None, content_type_prefix=None):
    """
    Input:  query_embedding - list of floats (length EMBEDDING_DIM);
            k - max results;
            client - optional MeiliClient;
            content_type_prefix - optional MIME prefix (e.g. "image/")
    Output: list of OpenSearch-shaped hits
    Details:
        Runs Meilisearch's hybrid endpoint with the vector and semanticRatio
        1.0, i.e. pure vector ranking against `_vectors.default`. With a
        content_type prefix the filter is part of the search, so the engine
        still returns k matching documents. Documents store one literal value
        per family ("image/*"), and this build rejects STARTS WITH, so a
        trailing slash is widened to that literal before the exact filter.
    """
    if client is None:
        client = get_client()

    body = {
        "vector": [float(v) for v in query_embedding],
        "hybrid": {"embedder": EMBEDDER_NAME, "semanticRatio": 1.0},
        "limit": k,
        "showRankingScore": True,
    }
    if content_type_prefix:
        exact = content_type_prefix + "*" if content_type_prefix.endswith("/") else content_type_prefix
        body["filter"] = f"content_type = {_quote(exact)}"

    resp = client.search(INDEX_NAME, body)
    return [_to_hit(raw) for raw in resp.get("hits", [])]


def bm25_search(query, k=10, client=None, content_type=None):
    """
    Input:  query - search string; k - max results; client - optional MeiliClient;
            content_type - exact content_type to keep, or None for every document
    Output: list of OpenSearch-shaped hits
    Details:
        Full-text q search. Meilisearch's typo tolerance and title/text
        relevance stand in for the OpenSearch multi_match + collapse query;
        Meilisearch ranks chunks, so a long page can contribute several hits
        where OpenSearch collapses on url. content_type is how the image tab
        keeps image documents and drops page text.
    """
    if client is None:
        client = get_client()

    body = {"q": query, "limit": k, "showRankingScore": True}
    if content_type:
        body["filter"] = f"content_type = {_quote(content_type)}"
    resp = client.search(INDEX_NAME, body)
    return [_to_hit(raw) for raw in resp.get("hits", [])]


def count_bm25(query, client=None, content_type=None):
    """
    Input:  query - search string; client - optional MeiliClient;
            content_type - exact content_type filter, or None for all
    Output: int - estimated matching documents
    Details:
        The tab strip needs both totals on every tab. limit 0 makes Meili
        return only the estimate, so this stays one small request.
    """
    if client is None:
        client = get_client()
    body = {"q": query, "limit": 0}
    if content_type:
        body["filter"] = f"content_type = {_quote(content_type)}"
    return int(client.search(INDEX_NAME, body).get("estimatedTotalHits") or 0)


def get_unvectorized(search_after=None, page_size=100, client=None):
    """
    Input:  search_after - None (first page) or the offset cursor returned in
                           the previous page's hits;
            page_size - documents per page;
            client - optional MeiliClient
    Output: list of OpenSearch-shaped hits, each carrying hit["sort"] = [offset]
    Details:
        Returns documents with vectorized=false for the deferred embedding
        pass. Meilisearch paginates by offset; hit["sort"] carries the offset
        position so a caller can feed hits[-1]["sort"] back in, matching the
        OpenSearch search_after contract. Because documents leave the
        vectorized=false filter set as they are embedded, a shrinking set shifts
        positions and a single drain can skip some documents. Skipped documents
        stay unvectorized and a later run starting at offset 0 picks them up.
    """
    if client is None:
        client = get_client()

    offset = _cursor_offset(search_after)
    resp = client.search(INDEX_NAME, {
        "filter": "vectorized = false",
        "limit": page_size,
        "offset": offset,
    })
    hits = []
    for position, raw in enumerate(resp.get("hits", [])):
        hit = _to_hit(raw)
        hit["sort"] = [offset + position]
        hits.append(hit)
    return hits


def delete_by_nickname(service_nickname, client=None):
    """
    Input:  service_nickname - exact service_nickname value; client - optional client
    Output: dict - Meilisearch task record
    Details:
        Deletes every chunk whose service_nickname equals the value and leaves
        every other service untouched.
    """
    if client is None:
        client = get_client()

    body = {"filter": f"service_nickname = {_quote(service_nickname)}"}
    return client.post(f"/indexes/{INDEX_NAME}/documents/delete", json=body)


def delete_urls(service_nickname, urls, client=None):
    """
    Input:  service_nickname - exact facet value; urls - URL strings to drop;
            client - optional MeiliClient
    Output: list of task records, one per batch
    Details:
        Deletes documents only for URLs the caller proved gone. URLs go in
        batches of 100 to keep each request small. An empty list is a no-op.
    """
    if client is None:
        client = get_client()

    tasks = []
    urls = [u for u in urls if u]
    for start in range(0, len(urls), 100):
        batch = urls[start:start + 100]
        quoted = ", ".join(_quote(u) for u in batch)
        body = {
            "filter": (
                f"service_nickname = {_quote(service_nickname)}"
                f" AND url IN [{quoted}]"
            ),
        }
        tasks.append(client.post(f"/indexes/{INDEX_NAME}/documents/delete", json=body))
    return tasks


def delete_stale(service_nickname, run_start, client=None):
    """
    Input:  service_nickname - exact service_nickname value;
            run_start - ISO 8601 start of the crawl run;
            client - optional MeiliClient
    Output: dict - Meilisearch task record
    Details:
        Removes documents for one service whose crawl time is strictly before
        run_start, i.e. pages the just-finished crawl did not re-visit.
        Meilisearch range filters compare numbers, so the cutoff is
        run_start converted to epoch milliseconds and matched against
        crawled_ts. Comparing the ISO string directly is rejected.
    """
    if client is None:
        client = get_client()

    body = {
        "filter": (
            f"service_nickname = {_quote(service_nickname)}"
            f" AND crawled_ts < {_iso_to_ms(run_start)}"
        ),
    }
    return client.post(f"/indexes/{INDEX_NAME}/documents/delete", json=body)


def execute_bm25(search_q, page, page_size=10, *,
                 highlight_tags=None, filter_services=None,
                 sort="relevance", client=None):
    """
    Input:  search_q - query string (dorks are not translated; plain q);
            page - 1-indexed page number;
            page_size - results per page;
            highlight_tags - (pre, post) tag tuple or None;
            filter_services - list[str] service_nickname values to keep;
            sort - "relevance", "date_desc" or "date_asc";
            client - optional MeiliClient
    Output: tuple (took_ms, total, page_count, hits, sources)
    Details:
        Mirrors search.execute_bm25's contract so the service layer can delegate
        to whichever backend Config.SEARCH_BACKEND names. total is
        Meilisearch's estimatedTotalHits; sources come from a
        service_nickname facet distribution. Hits cover chunks, not pages
        (Meilisearch cannot collapse on url), so total counts chunks.
    """
    if client is None:
        client = get_client()

    body = {
        "q": search_q,
        "limit": page_size,
        "offset": (page - 1) * page_size,
        "showRankingScore": True,
        "facets": ["service_nickname"],
    }
    if filter_services:
        values = ", ".join(_quote(value) for value in filter_services)
        body["filter"] = f"service_nickname IN [{values}]"
    if highlight_tags:
        body["attributesToHighlight"] = ["title", "text"]
        body["attributesToCrop"] = ["text"]
        body["cropLength"] = 30
        body["highlightPreTag"], body["highlightPostTag"] = highlight_tags
    if sort == "date_desc":
        body["sort"] = ["crawled_ts:desc"]
    elif sort == "date_asc":
        body["sort"] = ["crawled_ts:asc"]

    resp = client.search(INDEX_NAME, body)
    hits = [_to_hit(raw) for raw in resp.get("hits", [])]
    total = int(resp.get("estimatedTotalHits", len(hits)))
    page_count = max(1, math.ceil(total / page_size))
    distribution = (resp.get("facetDistribution") or {}).get("service_nickname") or {}
    sources = [{"name": name, "n": count} for name, count in distribution.items()]
    return int(resp.get("processingTimeMs", 0)), total, page_count, hits, sources


if __name__ == "__main__":
    print(create_index())
