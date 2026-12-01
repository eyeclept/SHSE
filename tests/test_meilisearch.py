"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for the Meilisearch backend (flask_app/services/meilisearch.py).
    HTTP is mocked at requests.Session.request, so no live Meilisearch
    instance is needed. Covers index creation and settings, chunked document
    indexing with and without vectors, search-hit translation, the
    execute_bm25 delegation path, cursor paging, and filtered deletes.
"""
# Imports
import hashlib
import json

import requests
import pytest

from flask_app.config import Config
from flask_app.services import meilisearch
from flask_app.services import search as search_service
from flask_app.services.opensearch import CHUNK_ALGO_VERSION


# ── Doubles ──────────────────────────────────────────────────────────────────

class _FakeResponse:
    """
    Minimal stand-in for requests.Response: status, body bytes, json(), and
    raise_for_status() raising requests.HTTPError for 4xx/5xx.
    """

    def __init__(self, payload=None, status=200):
        self.status_code = status
        self._payload = payload
        self.content = b"" if payload is None else json.dumps(payload).encode()

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


class _FakeClient:
    """
    Client double for the paths that call search/post directly.
    Records every call so tests can assert the request payload.
    """

    def __init__(self, search_response=None, post_response=None):
        self.search_response = search_response or {"hits": []}
        self.post_response = post_response or {"taskUid": 9}
        self.search_calls = []
        self.post_calls = []

    def search(self, index, body):
        self.search_calls.append({"index": index, "body": body})
        return self.search_response

    def post(self, path, json=None, params=None):
        self.post_calls.append({"path": path, "json": json})
        return self.post_response


def _install_session(monkeypatch, responses):
    """
    Input:  monkeypatch - pytest fixture; responses - list of _FakeResponse
    Output: list of recorded request dicts
    Details:
        Replaces requests.Session.request, the single call MeiliClient makes,
        so the module's real URL building and payloads are exercised.
    """
    calls = []

    def fake_request(self, method, url, json=None, params=None, timeout=None):
        if url.rstrip("/").endswith("/experimental-features"):
            return _FakeResponse({"vectorStore": True}, status=200)
        calls.append({"method": method, "url": url, "json": json, "params": params})
        if not responses:
            raise AssertionError(f"unexpected Meilisearch request: {method} {url}")
        return responses.pop(0)

    monkeypatch.setattr(requests.Session, "request", fake_request)
    return calls


# ── Client and index management ──────────────────────────────────────────────

def test_get_client_uses_meili_config(monkeypatch):
    """
    Input:  Config.MEILI_HOST/PORT/KEY patched
    Output: singleton client points at that host, sends the master key
    """
    monkeypatch.setattr(Config, "MEILI_HOST", "meili.example")
    monkeypatch.setattr(Config, "MEILI_PORT", 7711)
    monkeypatch.setattr(Config, "MEILI_KEY", "secret-key")
    monkeypatch.setattr(meilisearch, "_client", None)

    client = meilisearch.get_client()

    assert client.base_url == "http://meili.example:7711"
    assert client.session.headers["Authorization"] == "Bearer secret-key"


def test_create_index_creates_then_applies_settings(monkeypatch):
    """
    Input:  index absent (404), then accepted create and settings tasks
    Output: POST /indexes with uid+primaryKey, PATCH settings with the full
            schema, response reports the index as new
    """
    calls = _install_session(monkeypatch, [
        _FakeResponse(None, status=404),
        _FakeResponse({"taskUid": 1, "status": "enqueued"}, status=202),
        _FakeResponse({"taskUid": 2, "status": "enqueued"}, status=202),
    ])


    resp = meilisearch.create_index(client=meilisearch.MeiliClient("http://meili:7700"))

    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("/indexes/shse_pages")
    assert calls[1]["method"] == "POST"
    assert calls[1]["url"].endswith("/indexes")
    assert calls[1]["json"] == {"uid": "shse_pages", "primaryKey": "id"}
    assert calls[2]["method"] == "PATCH"
    assert calls[2]["url"].endswith("/indexes/shse_pages/settings")
    assert calls[2]["json"] == meilisearch.INDEX_SETTINGS
    assert resp == {"acknowledged": True, "index": "shse_pages", "already_exists": False}


def test_create_index_settings_schema():
    """
    Input:  INDEX_SETTINGS
    Output: searchable title/text; filterable fields; sortable crawled_ts;
            userProvided 2048-d embedder named default
    """
    settings = meilisearch.INDEX_SETTINGS

    assert settings["searchableAttributes"] == ["title", "text"]
    assert set(settings["filterableAttributes"]) == {
        "service_nickname", "content_type", "url", "vectorized", "crawled_ts",
    }
    assert settings["sortableAttributes"] == ["crawled_ts"]
    assert settings["pagination"] == {"maxTotalHits": 100000}
    assert settings["embedders"] == {
        "default": {"source": "userProvided", "dimensions": 2048},
    }


def test_create_index_skips_create_when_present(monkeypatch):
    """
    Input:  index already exists (200)
    Output: no POST /indexes, settings still applied
    """
    calls = _install_session(monkeypatch, [
        _FakeResponse({"uid": "shse_pages"}, status=200),
        _FakeResponse({"taskUid": 3, "status": "enqueued"}, status=202),
    ])

    resp = meilisearch.create_index(client=meilisearch.MeiliClient("http://meili:7700"))

    assert [call["method"] for call in calls] == ["GET", "PATCH"]
    assert resp["already_exists"] is True


def test_create_index_tolerates_concurrent_creation(monkeypatch):
    """
    Input:  index absent on the check, then 409 on POST /indexes
    Output: settings are still applied and the crawl is not failed
    Details:
        Two crawl jobs can call create_index at once; only the loser sees 409.
    """
    _install_session(monkeypatch, [
        _FakeResponse(None, status=404),
        _FakeResponse({"code": "index_already_exists"}, status=409),
        _FakeResponse({"taskUid": 5, "status": "enqueued"}, status=202),
    ])

    resp = meilisearch.create_index(client=meilisearch.MeiliClient("http://meili:7700"))

    assert resp == {"acknowledged": True, "index": "shse_pages", "already_exists": False}


def test_wipe_index_waits_for_delete_then_recreates(monkeypatch):
    """
    Input:  populated index: stats, delete task, succeeded task, absent index
    Output: deleted count, delete completes before recreate, new index created
    """
    calls = _install_session(monkeypatch, [
        _FakeResponse({"uid": "shse_pages"}, status=200),
        _FakeResponse({"numberOfDocuments": 7}, status=200),
        _FakeResponse({"taskUid": 42, "status": "enqueued"}, status=202),
        _FakeResponse({"uid": 42, "status": "succeeded"}, status=200),
        _FakeResponse(None, status=404),
        _FakeResponse({"taskUid": 43, "status": "enqueued"}, status=202),
        _FakeResponse({"taskUid": 44, "status": "enqueued"}, status=202),
    ])

    resp = meilisearch.wipe_index(client=meilisearch.MeiliClient("http://meili:7700"))

    assert resp["deleted"] == 7
    assert resp["recreated"] is True
    assert [call["method"] for call in calls] == [
        "GET", "GET", "DELETE", "GET", "GET", "POST", "PATCH",
    ]
    assert calls[2]["url"].endswith("/indexes/shse_pages")
    assert calls[3]["url"].endswith("/tasks/42")
    assert calls[-1]["json"] == meilisearch.INDEX_SETTINGS


# ── Indexing ─────────────────────────────────────────────────────────────────

def test_index_document_stores_vectors_and_ids():
    """
    Input:  15-word text, chunk_size 10, overlap 0, two embeddings
    Output: two documents, sha256 ids, _vectors.default per chunk,
            vectorized true, shared chunk_algo version
    """
    client = _FakeClient()

    result = meilisearch.index_document(
        "http://host/page", 80, "Title", "2026-05-01T00:00:00", "svc", "text/html",
        " ".join(f"w{i}" for i in range(15)),
        embeddings=[[0.5] * 4, [0.25] * 4],
        chunk_size=10, overlap=0, source_type="nutch", page_url="http://host/",
        client=client,
    )

    assert client.post_calls[0]["path"] == "/indexes/shse_pages/documents"
    documents = client.post_calls[0]["json"]
    assert len(documents) == 2
    assert documents[0]["id"] == hashlib.sha256(b"http://host/page0").hexdigest()
    assert documents[1]["id"] == hashlib.sha256(b"http://host/page1").hexdigest()
    assert documents[0]["_vectors"] == {"default": [0.5] * 4}
    assert documents[0]["vectorized"] is True
    assert documents[0]["chunk_algo"] == CHUNK_ALGO_VERSION
    assert documents[0]["content_hash"] == hashlib.sha256(documents[0]["text"].encode()).hexdigest()
    assert documents[0]["page_url"] == "http://host/"
    assert documents[0]["source_type"] == "nutch"
    assert [item["_id"] for item in result] == [documents[0]["id"], documents[1]["id"]]


def test_index_document_without_embeddings_defers_vectors():
    """
    Input:  text and no embeddings
    Output: vectorized=false and _vectors.default null (userProvided opt-out)
    """
    client = _FakeClient()

    meilisearch.index_document(
        "http://host/page", 80, "Title", "2026-05-01T00:00:00", "svc", "text/html",
        "short body", client=client,
    )

    document = client.post_calls[0]["json"][0]
    assert document["_vectors"] == {"default": None}
    assert document["vectorized"] is False
    assert document["last_changed_at"] == "2026-05-01T00:00:00"


def test_index_document_empty_text_writes_nothing():
    """
    Input:  text with no words
    Output: no request, empty result
    """
    client = _FakeClient()

    assert meilisearch.index_document(
        "http://host/page", 80, "T", "2026-05-01T00:00:00", "svc", "text/html",
        "   ", client=client,
    ) == []
    assert client.post_calls == []


# ── Search ───────────────────────────────────────────────────────────────────

def test_vector_search_sends_vector_and_translates_hits():
    """
    Input:  embedding, k, content_type prefix
    Output: hybrid body with embedder default and an exact image filter; hits in
            OpenSearch shape (_id/_score/_source/highlight, no id in _source)
    """
    client = _FakeClient(search_response={"hits": [{
        "id": "abc",
        "url": "http://host/img.png",
        "title": "Picture",
        "text": "image text",
        "_rankingScore": 0.75,
        "_formatted": {"title": "<em>Picture</em>"},
    }]})

    hits = meilisearch.vector_search(
        [0.1, 0.2], k=3, client=client, content_type_prefix="image/",
    )

    body = client.search_calls[0]["body"]
    assert body["vector"] == [0.1, 0.2]
    assert body["hybrid"] == {"embedder": "default", "semanticRatio": 1.0}
    assert body["limit"] == 3
    assert body["showRankingScore"] is True
    assert body["filter"] == 'content_type = "image/*"'
    assert hits == [{
        "_id": "abc",
        "_score": 0.75,
        "_source": {"url": "http://host/img.png", "title": "Picture", "text": "image text"},
        "highlight": {"title": ["<em>Picture</em>"]},
    }]


def test_vector_search_without_prefix_has_no_filter():
    """
    Input:  vector_search with no content_type_prefix
    Output: request carries no filter key
    """
    client = _FakeClient()

    meilisearch.vector_search([0.1] * 4, client=client)

    assert "filter" not in client.search_calls[0]["body"]


def test_bm25_search_returns_os_shaped_hits():
    """
    Input:  plain query
    Output: q+limit request; hit translated without Meili metadata
    """
    client = _FakeClient(search_response={"hits": [
        {"id": "d1", "url": "u", "text": "t", "_rankingScore": 0.4},
    ]})

    hits = meilisearch.bm25_search("dns", k=5, client=client)

    assert client.search_calls[0]["body"] == {
        "q": "dns", "limit": 5, "showRankingScore": True,
    }
    assert hits[0]["_id"] == "d1"
    assert hits[0]["_score"] == 0.4
    assert "_rankingScore" not in hits[0]["_source"]


def test_execute_bm25_via_search_service_meili_path(monkeypatch):
    """
    Input:  Config.SEARCH_BACKEND=meilisearch; page 2, filter, date sort
    Output: search.execute_bm25 delegates to the Meili backend, which sends
            q/offset/limit/IN-filter/sort and returns the 5-tuple
    """
    monkeypatch.setattr(Config, "SEARCH_BACKEND", "meilisearch")
    client = _FakeClient(search_response={
        "hits": [{"id": "d1", "url": "u", "title": "T", "text": "t", "_rankingScore": 1.0}],
        "estimatedTotalHits": 12,
        "processingTimeMs": 3,
        "facetDistribution": {"service_nickname": {"kiwix": 4}},
    })

    took_ms, total, page_count, hits, sources = search_service.execute_bm25(
        "human anatomy", page=2, page_size=5,
        filter_services=["kiwix"], sort="date_desc", client=client,
    )

    body = client.search_calls[0]["body"]
    assert body["q"] == "human anatomy"
    assert body["offset"] == 5
    assert body["limit"] == 5
    assert body["filter"] == 'service_nickname IN ["kiwix"]'
    assert body["sort"] == ["crawled_ts:desc"]
    assert (took_ms, total, page_count) == (3, 12, 3)
    assert hits[0]["_id"] == "d1"
    assert sources == [{"name": "kiwix", "n": 4}]


def test_execute_bm25_relevance_sort_sends_no_sort_key(monkeypatch):
    """
    Input:  sort=relevance (default)
    Output: no sort key; highlight tags applied when supplied
    """
    client = _FakeClient(search_response={"hits": [], "estimatedTotalHits": 0})

    _, total, page_count, hits, sources = meilisearch.execute_bm25(
        "q", page=1, highlight_tags=("<em>", "</em>"), client=client,
    )

    body = client.search_calls[0]["body"]
    assert "sort" not in body
    assert body["attributesToHighlight"] == ["title", "text"]
    assert body["attributesToCrop"] == ["text"]
    assert body["cropLength"] == 30
    assert body["highlightPreTag"] == "<em>"
    assert body["highlightPostTag"] == "</em>"
    assert (total, page_count, hits, sources) == (0, 1, [], [])


def test_get_unvectorized_pages_by_offset():
    """
    Input:  cursor [10] from a previous page
    Output: filter on vectorized=false, offset 10, hit["sort"] continues cursor
    """
    client = _FakeClient(search_response={"hits": [
        {"id": "a", "url": "u1"},
        {"id": "b", "url": "u2"},
    ]})

    hits = meilisearch.get_unvectorized(search_after=[10], page_size=2, client=client)

    body = client.search_calls[0]["body"]
    assert body["filter"] == "vectorized = false"
    assert body["offset"] == 10
    assert body["limit"] == 2
    assert [hit["sort"] for hit in hits] == [[10], [11]]
    assert [hit["_id"] for hit in hits] == ["a", "b"]


def test_get_unvectorized_starts_at_zero_without_cursor():
    """
    Input:  no cursor
    Output: offset 0
    """
    client = _FakeClient()

    meilisearch.get_unvectorized(page_size=50, client=client)

    assert client.search_calls[0]["body"]["offset"] == 0


# ── Deletes ──────────────────────────────────────────────────────────────────

def test_delete_by_nickname_uses_equality_filter():
    """
    Input:  nickname containing a quote
    Output: delete-by-filter with a safely quoted literal
    """
    client = _FakeClient()
    nickname = 'target "x"'

    meilisearch.delete_by_nickname(nickname, client=client)

    call = client.post_calls[0]
    assert call["path"] == "/indexes/shse_pages/documents/delete"
    assert call["json"]["filter"] == f"service_nickname = {json.dumps(nickname)}"


def test_delete_urls_filters_by_nickname_and_url():
    """
    Input:  two gone URLs
    Output: one delete call filtered on the nickname and both URLs
    """
    client = _FakeClient()

    meilisearch.delete_urls("svc", ["http://a/", "http://b/"], client=client)

    call = client.post_calls[0]
    assert call["path"] == "/indexes/shse_pages/documents/delete"
    assert call["json"]["filter"] == (
        'service_nickname = "svc" AND url IN ["http://a/", "http://b/"]'
    )


def test_delete_urls_batches_at_hundred():
    """
    Input:  250 gone URLs
    Output: three delete calls with batches of 100, 100, and 50
    """
    client = _FakeClient()
    urls = [f"http://svc/{i}" for i in range(250)]

    meilisearch.delete_urls("svc", urls, client=client)

    assert [c["json"]["filter"].count('"http') for c in client.post_calls] == [100, 100, 50]
    assert '"http://svc/0"' in client.post_calls[0]["json"]["filter"]
    assert '"http://svc/249"' in client.post_calls[2]["json"]["filter"]


@pytest.mark.xfail(strict=True, reason="documents carry no target id; identical nicknames collide")
def test_delete_urls_accepts_a_target_scope():
    """
    Input:  inspect the deletion signature
    Output: a target scope parameter exists, so a deletion cannot cross targets

    Details:
        CrawlerTarget.nickname has no unique constraint. Two targets sharing a
        nickname and a URL would delete each other's documents, because the
        filter only names the nickname.
    """
    import inspect

    assert "target_key" in inspect.signature(meilisearch.delete_urls).parameters


def test_delete_urls_escapes_urls():
    """
    Input:  a URL containing a quote and a backslash
    Output: the filter carries the JSON-escaped form, so the query stays valid
    """
    client = _FakeClient()

    meilisearch.delete_urls("svc", ['http://a/"weird\\'], client=client)

    assert json.dumps('http://a/"weird\\') in client.post_calls[0]["json"]["filter"]


def test_delete_urls_empty_list_is_noop():
    """
    Input:  no URLs
    Output: no request and no task records
    """
    client = _FakeClient()

    assert meilisearch.delete_urls("svc", [], client=client) == []
    assert client.post_calls == []


def test_delete_stale_uses_numeric_cutoff():
    """
    Input:  ISO 8601 run start (the crawler's utcnow format)
    Output: filter on nickname AND crawled_ts < that instant in epoch ms
    Details:
        Meilisearch rejects a quoted string in a range comparison, so the
        cutoff must be numeric.
    """
    from datetime import datetime, timezone

    client = _FakeClient()
    expected = int(
        datetime.fromisoformat("2026-01-01T00:00:00")
        .replace(tzinfo=timezone.utc)
        .timestamp() * 1000
    )

    meilisearch.delete_stale("svc", "2026-01-01T00:00:00", client=client)

    assert client.post_calls[0]["path"] == "/indexes/shse_pages/documents/delete"
    assert client.post_calls[0]["json"]["filter"] == (
        f'service_nickname = "svc" AND crawled_ts < {expected}'
    )
