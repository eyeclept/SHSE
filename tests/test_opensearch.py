"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for Epic 5 (OpenSearch Integration): index creation, BM25 search,
    document chunking, deferred indexing, vector search, delete, wipe, and
    paginated unvectorized query.
"""
# Imports
import hashlib
from unittest.mock import MagicMock, patch, call
import pytest
from opensearchpy.exceptions import NotFoundError

from flask_app.services.opensearch import (
    INDEX_NAME,
    INDEX_BODY,
    EMBEDDING_DIM,
    create_index,
    bm25_search,
    vector_search,
    index_document,
    _chunk_text,
    delete_by_nickname,
    delete_stale,
    delete_urls,
    wipe_index,
    get_unvectorized,
)

# Globals

# Functions
@pytest.fixture
def mock_client():
    """
    Input: None
    Output: MagicMock standing in for an OpenSearch client
    Details:
        Provides a client double so tests never hit a live OpenSearch node.
    """
    return MagicMock()


@pytest.fixture(autouse=True)
def _reset_index_settings_verified(monkeypatch):
    """
    Input: monkeypatch fixture
    Output: None
    Details:
        create_index() caches "settings verified" on a module-level flag.
        Repeated calls in one process skip a redundant put_settings PUT.
        Reset the flag before every test so cached state does not leak.
    """
    import flask_app.services.opensearch as _os_mod
    monkeypatch.setattr(_os_mod, "_index_settings_verified", False)


def test_index_created(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        create_index sends the correct mapping body and returns an
        acknowledged response when the index does not yet exist.
    """
    mock_client.indices.exists.return_value = False
    mock_client.indices.create.return_value = {
        "acknowledged": True,
        "shards_acknowledged": True,
        "index": INDEX_NAME,
    }

    resp = create_index(client=mock_client)

    mock_client.indices.exists.assert_called_once_with(index=INDEX_NAME)
    mock_client.indices.create.assert_called_once_with(index=INDEX_NAME, body=INDEX_BODY)
    assert resp["acknowledged"] is True
    assert resp["index"] == INDEX_NAME


def test_index_already_exists_is_noop(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        create_index skips the create call and returns a stable
        response when the index already exists.
    """
    mock_client.indices.exists.return_value = True

    resp = create_index(client=mock_client)

    mock_client.indices.create.assert_not_called()
    assert resp["acknowledged"] is True


def test_index_already_exists_applies_settings_once_per_process(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        put_settings used to run on every create_index() call.
        This app never deletes the index and the setting never changes.
        The first call (index exists) applies it once.
        A second call in the same process must not repeat the PUT.
    """
    mock_client.indices.exists.return_value = True

    create_index(client=mock_client)
    create_index(client=mock_client)

    mock_client.indices.put_settings.assert_called_once_with(
        index=INDEX_NAME, body={"index": {"max_result_window": 100000}},
    )


def test_index_schema_fields():
    """
    Input: None
    Output: None
    Details:
        The mapping constant has all twelve required fields with
        the correct types, including source_type and content_hash.
        This test does not use a network connection.
    """
    props = INDEX_BODY["mappings"]["properties"]

    assert props["url"]["type"] == "keyword"
    assert props["port"]["type"] == "integer"
    assert props["text"]["type"] == "text"
    assert props["embedding"]["type"] == "knn_vector"
    assert props["embedding"]["dimension"] == EMBEDDING_DIM
    assert props["title"]["type"] == "text"
    assert props["crawled_at"]["type"] == "date"
    assert props["last_changed_at"]["type"] == "date"
    assert props["service_nickname"]["type"] == "keyword"
    assert props["content_type"]["type"] == "keyword"
    assert props["vectorized"]["type"] == "boolean"
    assert props["source_type"]["type"] == "keyword"
    assert props["content_hash"]["type"] == "keyword"


def test_bm25(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        bm25_search sends a bool/should query with a match_phrase
        boost on title and a multi_match best_fields on text and title
        (title boosted 2x) with fuzziness=AUTO and prefix_length=1.
    """
    fake_hits = [
        {"_score": 1.5, "_source": {"text": "hello world", "url": "http://a"}},
        {"_score": 0.9, "_source": {"text": "hello there", "url": "http://b"}},
    ]
    mock_client.search.return_value = {"hits": {"hits": fake_hits}}

    results = bm25_search("hello", k=5, client=mock_client)

    call_args = mock_client.search.call_args
    body = call_args.kwargs.get("body") or call_args.kwargs["body"]
    assert body["size"] == 5
    should = body["query"]["bool"]["should"]
    phrase_clause = next(c for c in should if "match_phrase" in c)
    assert phrase_clause["match_phrase"]["title"]["query"] == "hello"
    assert phrase_clause["match_phrase"]["title"]["boost"] == 4
    mmq_clause = next(c for c in should if "multi_match" in c)
    mmq = mmq_clause["multi_match"]
    assert mmq["query"] == "hello"
    assert "title^2" in mmq["fields"]
    assert "text" in mmq["fields"]
    assert mmq["fuzziness"] == "AUTO"
    assert mmq["prefix_length"] == 1
    assert mmq["type"] == "best_fields"
    assert results == fake_hits
    assert body["collapse"] == {"field": "url"}


def test_bm25_returns_empty_on_no_hits(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        bm25_search returns an empty list when OpenSearch returns
        zero hits.
    """
    mock_client.search.return_value = {"hits": {"hits": []}}

    results = bm25_search("nonexistent", client=mock_client)

    assert results == []


def test_chunk_text_splits_at_boundary():
    """
    Input: None
    Output: None
    Details:
        _chunk_text splits a word list at exactly the given boundary
        with overlap=0 (no overlap). Word counts and chunk count match the
        original non-overlapping behaviour.
    """
    words = ["word"] * 1700
    text = " ".join(words)
    chunks = _chunk_text(text, chunk_size=800, overlap=0)

    assert len(chunks) == 3                          # 800 + 800 + 100
    assert len(chunks[0].split()) == 800
    assert len(chunks[1].split()) == 800
    assert len(chunks[2].split()) == 100
    total = sum(len(c.split()) for c in chunks)
    assert total == 1700


def test_chunk_text_empty_string():
    """
    Input: None
    Output: None
    Details:
        _chunk_text returns an empty list for an empty input string.
    """
    assert _chunk_text("") == []


def test_chunk_text_overlap(monkeypatch):
    """
    Input: None
    Output: None
    Details:
        Adjacent chunks share exactly `overlap` words.
        Monkeypatches _enc so the token-count failover never fires.
        That isolates the overlap logic from the token-limit path.
    """
    from flask_app.services import opensearch as os_mod

    # Disable token failover for this test
    monkeypatch.setattr(os_mod, "_enc", type("FakeEnc", (), {
        "encode": staticmethod(lambda text: [0])   # always 1 token. Failover never runs.
    })())

    overlap = 50
    words = list(range(1700))           # unique integers as "words" for positional checks
    text = " ".join(str(w) for w in words)
    chunks = _chunk_text(text, chunk_size=800, overlap=overlap)

    # 3 chunks: words[0:800], words[750:1550], words[1500:1700]
    assert len(chunks) == 3

    # Last `overlap` words of chunk 0 must equal first `overlap` words of chunk 1
    end_of_0 = list(map(int, chunks[0].split()))[-overlap:]
    start_of_1 = list(map(int, chunks[1].split()))[:overlap]
    assert end_of_0 == start_of_1

    # Last `overlap` words of chunk 1 must equal first `overlap` words of chunk 2
    end_of_1 = list(map(int, chunks[1].split()))[-overlap:]
    start_of_2 = list(map(int, chunks[2].split()))[:overlap]
    assert end_of_1 == start_of_2

    # Every original word present in at least one chunk
    all_words_in_chunks = set()
    for c in chunks:
        all_words_in_chunks.update(map(int, c.split()))
    assert all_words_in_chunks == set(words)


def test_chunk_text_token_failover(monkeypatch):
    """
    Input: None
    Output: None
    Details:
        When a chunk exceeds _SAFE_EMBED_TOKENS, _append_safe_chunks recursively
        halves it. Monkeypatches _enc.encode to simulate a token-dense chunk
        (3 tokens per word) so the failover fires without real dense content.
    """
    from flask_app.services import opensearch as os_mod

    # Simulate 3 tokens per word so 800-word chunks = 2400 tokens, over 1600
    monkeypatch.setattr(os_mod, "_enc", type("FakeEnc", (), {
        "encode": staticmethod(lambda text: list(range(len(text.split()) * 3)))
    })())

    words = ["word"] * 1600
    text = " ".join(words)
    chunks = _chunk_text(text, chunk_size=800, overlap=0)

    # Each 800-word chunk tokenises to 2400 (> 1600) so it is halved:
    # 800 becomes two 400-word pieces. Each is 1200 tokens (< 1600). No more split.
    # Two original chunks times 2 halves = 4 chunks total
    assert len(chunks) == 4
    assert all(len(c.split()) == 400 for c in chunks)


def test_index_doc(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        index_document splits text into 800-word chunks, issues one
        mget and one bulk call, and stores vectorized=false and embedding=null
        on every chunk. mget returns found=False to simulate new documents.
    """
    mock_client.mget.return_value = {"docs": [{"_id": "x", "found": False}, {"_id": "y", "found": False}]}
    mock_client.bulk.return_value = {"items": [{"index": {"_id": "a"}}, {"index": {"_id": "b"}}], "errors": False}

    words = ["token"] * 1600
    text = " ".join(words)

    responses = index_document(
        url="http://host/page",
        port=80,
        title="Test Page",
        crawled_at="2026-04-20T00:00:00",
        service_nickname="test-svc",
        content_type="text/html",
        text=text,
        chunk_size=800,
        overlap=0,
        client=mock_client,
    )

    # two chunks of 800 words each; one mget + one bulk call
    assert mock_client.mget.call_count == 1
    assert mock_client.bulk.call_count == 1
    assert len(responses) == 2

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    # bulk body alternates action / doc; extract the "index" docs
    index_docs = [bulk_body[i + 1] for i in range(0, len(bulk_body), 2) if "index" in bulk_body[i]]
    assert len(index_docs) == 2
    for doc in index_docs:
        assert doc["vectorized"] is False
        assert doc["embedding"] is None
        assert doc["url"] == "http://host/page"
        assert doc["service_nickname"] == "test-svc"
        assert len(doc["text"].split()) == 800
        assert "content_hash" in doc
        assert len(doc["content_hash"]) == 64


def test_deferred_index(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        When embeddings=None (LLM API unavailable), index_document
        stores the chunk with vectorized=false and embedding=null via a single
        bulk call. mget returns found=False to simulate a new document.
    """
    mock_client.mget.return_value = {"docs": [{"_id": "x", "found": False}]}
    mock_client.bulk.return_value = {"items": [{"index": {"_id": "xyz"}}], "errors": False}

    words = ["word"] * 800
    text = " ".join(words)

    responses = index_document(
        url="http://host/page",
        port=443,
        title="Deferred Page",
        crawled_at="2026-04-20T00:00:00",
        service_nickname="svc",
        content_type="text/html",
        text=text,
        embeddings=None,
        client=mock_client,
    )

    assert mock_client.bulk.call_count == 1
    assert len(responses) == 1

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    doc = bulk_body[1]  # action at [0], doc at [1]
    assert doc["vectorized"] is False
    assert doc["embedding"] is None
    assert "content_hash" in doc
    assert len(doc["content_hash"]) == 64


def test_index_doc_with_embeddings(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        When embeddings are supplied, the chunk is stored with
        vectorized=true and the correct embedding vector via bulk.
        mget returns found=False to simulate a new document.
    """
    mock_client.mget.return_value = {"docs": [{"_id": "x", "found": False}]}
    mock_client.bulk.return_value = {"items": [{"index": {"_id": "xyz"}}], "errors": False}

    fake_embedding = [0.1] * EMBEDDING_DIM
    words = ["word"] * 800
    text = " ".join(words)

    index_document(
        url="http://host/page",
        port=80,
        title="Vectorized Page",
        crawled_at="2026-04-20T00:00:00",
        service_nickname="svc",
        content_type="text/html",
        text=text,
        embeddings=[fake_embedding],
        client=mock_client,
    )

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    doc = bulk_body[1]
    assert doc["vectorized"] is True
    assert doc["embedding"] == fake_embedding


def test_idempotent_upsert(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        Three cases via mget + bulk:
        1. Matching content_hash: bulk update with crawled_at only, no last_changed_at.
        2. Stale content_hash: bulk index with full doc including last_changed_at.
        3. New document (found=False): bulk index with full doc including last_changed_at.
    """
    from flask_app.services.opensearch import CHUNK_ALGO_VERSION

    chunk_text = "word " * 10
    chunk_text = chunk_text.strip()
    expected_hash = hashlib.sha256(chunk_text.encode()).hexdigest()
    doc_id = hashlib.sha256("http://host/page0".encode()).hexdigest()

    def _call_index_doc():
        return index_document(
            url="http://host/page",
            port=80,
            title="Test",
            crawled_at="2026-04-23T00:00:00",
            service_nickname="svc",
            content_type="text/html",
            text=chunk_text,
            chunk_size=800,
            client=mock_client,
        )

    # ── Case 1: matching hash: crawled_at update only ──────────────────────
    mock_client.mget.return_value = {"docs": [
        {"_id": doc_id, "found": True,
         "_source": {"content_hash": expected_hash, "chunk_algo": CHUNK_ALGO_VERSION}},
    ]}
    mock_client.bulk.return_value = {"items": [], "errors": False}

    responses = _call_index_doc()

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    action = bulk_body[0]
    update_doc = bulk_body[1]
    assert "update" in action
    assert action["update"]["_id"] == doc_id
    assert update_doc["doc"]["crawled_at"] == "2026-04-23T00:00:00"
    assert "last_changed_at" not in update_doc["doc"]
    assert responses == []

    # ── Case 2: stale hash: full re-index with both timestamps ─────────────
    mock_client.reset_mock()
    mock_client.mget.return_value = {"docs": [
        {"_id": doc_id, "found": True, "_source": {"content_hash": "stale_hash"}},
    ]}
    mock_client.bulk.return_value = {"items": [{"index": {"_id": doc_id}}], "errors": False}

    responses = _call_index_doc()

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    assert "index" in bulk_body[0]
    assert bulk_body[0]["index"]["_id"] == doc_id
    written_doc = bulk_body[1]
    assert written_doc["content_hash"] == expected_hash
    assert written_doc["last_changed_at"] == "2026-04-23T00:00:00"
    assert len(responses) == 1

    # ── Case 3: new document (found=False): full index with both timestamps ─
    mock_client.reset_mock()
    mock_client.mget.return_value = {"docs": [{"_id": doc_id, "found": False}]}
    mock_client.bulk.return_value = {"items": [{"index": {"_id": doc_id}}], "errors": False}

    responses = _call_index_doc()

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    new_doc = bulk_body[1]
    assert new_doc["last_changed_at"] == "2026-04-23T00:00:00"
    assert len(responses) == 1


def test_vector_search(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        vector_search sends a knn query against the embedding field
        with the correct vector and k, and returns the hits list.
    """
    fake_hits = [
        {"_score": 0.98, "_source": {"text": "relevant chunk", "url": "http://a"}},
        {"_score": 0.85, "_source": {"text": "somewhat relevant", "url": "http://b"}},
    ]
    mock_client.search.return_value = {"hits": {"hits": fake_hits}}

    query_vec = [0.1] * EMBEDDING_DIM
    results = vector_search(query_vec, k=5, client=mock_client)

    call_args = mock_client.search.call_args
    body = call_args.kwargs.get("body") or call_args.args[0]
    assert body["size"] == 5
    assert body["query"]["knn"]["embedding"]["vector"] == query_vec
    assert body["query"]["knn"]["embedding"]["k"] == 5
    assert results == fake_hits


def test_paginate_unvectorized(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        get_unvectorized sends a term query for vectorized=false using
        search_after cursor pagination (no from/size), and returns the hits list.
        search_after is omitted on the first call and included on later calls.
        An empty list is returned when no hits remain.
    """
    fake_hits = [
        {"_id": "1", "_source": {"text": "chunk one", "vectorized": False}, "sort": [1]},
        {"_id": "2", "_source": {"text": "chunk two", "vectorized": False}, "sort": [2]},
    ]
    mock_client.search.return_value = {"hits": {"hits": fake_hits}}

    # first page: no search_after in body
    results = get_unvectorized(search_after=None, page_size=2, client=mock_client)
    body = mock_client.search.call_args.kwargs.get("body") or mock_client.search.call_args.args[0]
    assert "from" not in body
    assert "search_after" not in body
    assert body["size"] == 2
    assert body["query"]["term"]["vectorized"] is False
    assert results == fake_hits

    # second page: search_after passed through
    get_unvectorized(search_after=[2], page_size=2, client=mock_client)
    body = mock_client.search.call_args.kwargs.get("body") or mock_client.search.call_args.args[0]
    assert body.get("search_after") == [2]
    assert "from" not in body

    # empty page
    mock_client.search.return_value = {"hits": {"hits": []}}
    assert get_unvectorized(search_after=[99], page_size=2, client=mock_client) == []


def test_wipe_index(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        wipe_index counts the documents, deletes the whole index, then
        recreates it from INDEX_BODY so the 2048-d knn mapping applies.
        It must not fall back to delete-by-query, which leaves a stale mapping.
    """
    mock_client.count.return_value = {"count": 42}
    mock_client.indices.exists.return_value = False
    mock_client.indices.create.return_value = {"acknowledged": True}

    result = wipe_index(client=mock_client)

    mock_client.indices.delete.assert_called_once_with(index=INDEX_NAME, ignore=[404])
    mock_client.indices.create.assert_called_once()
    create_kwargs = mock_client.indices.create.call_args.kwargs
    assert create_kwargs["index"] == INDEX_NAME
    assert create_kwargs["body"]["mappings"]["properties"]["embedding"]["dimension"] == EMBEDDING_DIM
    assert result["deleted"] == 42
    assert result["recreated"] is True
    mock_client.delete_by_query.assert_not_called()


def test_wipe_index_survives_count_failure(mock_client):
    """
    Input: count raises (index already missing)
    Output: wipe still deletes and recreates; deleted count is 0
    """
    mock_client.count.side_effect = Exception("index missing")
    mock_client.indices.exists.return_value = False
    mock_client.indices.create.return_value = {"acknowledged": True}

    result = wipe_index(client=mock_client)

    mock_client.indices.delete.assert_called_once_with(index=INDEX_NAME, ignore=[404])
    mock_client.indices.create.assert_called_once()
    assert result["deleted"] == 0


def test_index_body_maps_page_url_and_knn_dimension():
    """
    Input: INDEX_BODY mapping
    Output: page_url is a keyword field and the knn dimension matches EMBEDDING_DIM
    """
    props = INDEX_BODY["mappings"]["properties"]
    assert props["page_url"] == {"type": "keyword"}
    assert props["embedding"] == {"type": "knn_vector", "dimension": EMBEDDING_DIM}


def test_index_document_stores_page_url(mock_client):
    """
    Input: index_document with page_url set
    Output: the indexed document carries page_url next to its own url
    """
    mock_client.mget.return_value = {"docs": [{"_id": "x", "found": False}]}
    mock_client.bulk.return_value = {"items": [{"index": {"_id": "x"}}], "errors": False}

    index_document(
        url="http://host/img.png",
        port=80,
        title="Alt text",
        crawled_at="2026-04-20T00:00:00",
        service_nickname="svc",
        content_type="image/*",
        text="Alt text",
        page_url="http://host/page",
        client=mock_client,
    )

    bulk_body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    doc = bulk_body[1]
    assert doc["url"] == "http://host/img.png"
    assert doc["page_url"] == "http://host/page"
    assert doc["content_type"] == "image/*"


def test_vector_search_with_content_type_prefix(mock_client):
    """
    Input: vector_search(..., content_type_prefix="image/")
    Output: the knn clause carries a prefix filter on content_type
    """
    mock_client.search.return_value = {"hits": {"hits": []}}

    vector_search([0.1] * EMBEDDING_DIM, k=7, client=mock_client,
                  content_type_prefix="image/")

    body = mock_client.search.call_args.kwargs.get("body") or mock_client.search.call_args.args[0]
    assert body["query"]["knn"]["filter"] == {"prefix": {"content_type": "image/"}}
    assert body["query"]["knn"]["embedding"]["k"] == 7


def test_vector_search_without_prefix_has_no_filter(mock_client):
    """
    Input: vector_search with no content_type_prefix
    Output: no filter key in the knn clause
    """
    mock_client.search.return_value = {"hits": {"hits": []}}

    vector_search([0.1] * EMBEDDING_DIM, k=3, client=mock_client)

    body = mock_client.search.call_args.kwargs.get("body") or mock_client.search.call_args.args[0]
    assert "filter" not in body["query"]["knn"]


def test_delete_by_nickname(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        delete_by_nickname sends a term query on service_nickname.
        Only documents matching that exact value would be deleted.
        The test inspects the query body passed to delete_by_query.
    """
    mock_client.delete_by_query.return_value = {"deleted": 3, "failures": []}

    result = delete_by_nickname("my-service", client=mock_client)

    call_args = mock_client.delete_by_query.call_args
    body = call_args.kwargs.get("body") or call_args.args[1]
    assert call_args.kwargs.get("index") == INDEX_NAME or call_args.args[0] == INDEX_NAME
    assert body["query"]["term"]["service_nickname"] == "my-service"
    assert result["deleted"] == 3
    assert result["failures"] == []


def test_delete_urls_uses_terms_filter(mock_client):
    """
    Input: mock_client fixture and one gone URL
    Output: None
    Details:
        delete_urls scopes the deletion to the nickname and a terms clause on
        url, so unchanged pages outside the list survive.
    """
    mock_client.delete_by_query.return_value = {"deleted": 1, "failures": []}

    delete_urls("my-svc", ["http://gone/"], client=mock_client)

    body = mock_client.delete_by_query.call_args.kwargs.get("body")
    must = body["query"]["bool"]["must"]
    assert {"term": {"service_nickname": "my-svc"}} in must
    assert {"terms": {"url": ["http://gone/"]}} in must


def test_delete_urls_empty_list_skips_request(mock_client):
    """
    Input: mock_client fixture and no URLs
    Output: None

    Details:
        An empty deletion set must not issue a match-all delete.
    """
    assert delete_urls("my-svc", [], client=mock_client) is None
    mock_client.delete_by_query.assert_not_called()


def test_stale_removal(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        delete_stale sends a bool/must query combining a term filter on
        service_nickname and a range filter on crawled_at lt run_start.
        The query targets the correct index. The deleted count is returned.
    """
    run_start = "2026-04-23T10:00:00"
    mock_client.delete_by_query.return_value = {"deleted": 5, "failures": []}

    result = delete_stale("my-svc", run_start, client=mock_client)

    call_args = mock_client.delete_by_query.call_args
    index_arg = call_args.kwargs.get("index") or call_args.args[0]
    body = call_args.kwargs.get("body") or call_args.args[1]

    assert index_arg == INDEX_NAME
    must = body["query"]["bool"]["must"]
    term_clause = next(c for c in must if "term" in c)
    range_clause = next(c for c in must if "range" in c)
    assert term_clause["term"]["service_nickname"] == "my-svc"
    assert range_clause["range"]["crawled_at"]["lt"] == run_start
    assert result["deleted"] == 5
    assert result["failures"] == []


def test_vector_search_returns_empty_on_no_hits(mock_client):
    """
    Input: mock_client fixture
    Output: None
    Details:
        vector_search returns an empty list when OpenSearch returns
        zero hits.
    """
    mock_client.search.return_value = {"hits": {"hits": []}}

    results = vector_search([0.0] * EMBEDDING_DIM, client=mock_client)

    assert results == []


def test_tls_kwargs_unverified_without_ca(monkeypatch):
    """
    Input:  INTERNAL_TLS_VERIFY True but no CA bundle
    Output: {"verify_certs": False} (cannot verify a self-signed cert with no CA)
    Details:
        30f #8. INTERNAL_TLS_VERIFY now controls verification, but only
        when a CA bundle is supplied. Without a bundle the connection
        falls back to unverified so existing self-signed deployments
        are not broken.
    """
    from flask_app.services.opensearch import _tls_kwargs
    from flask_app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_TLS_VERIFY", True)
    monkeypatch.setattr(Config, "INTERNAL_TLS_CA", "")
    assert _tls_kwargs() == {"verify_certs": False}


def test_tls_kwargs_verified_with_ca(monkeypatch):
    """
    Input:  INTERNAL_TLS_VERIFY True and a CA bundle path
    Output: verify_certs True with ca_certs set to the bundle
    """
    from flask_app.services.opensearch import _tls_kwargs
    from flask_app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_TLS_VERIFY", True)
    monkeypatch.setattr(Config, "INTERNAL_TLS_CA", "/etc/ssl/certs/internal-ca.pem")
    assert _tls_kwargs() == {"verify_certs": True, "ca_certs": "/etc/ssl/certs/internal-ca.pem"}


def test_tls_kwargs_unverified_when_disabled(monkeypatch):
    """
    Input:  INTERNAL_TLS_VERIFY False
    Output: {"verify_certs": False}
    """
    from flask_app.services.opensearch import _tls_kwargs
    from flask_app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_TLS_VERIFY", False)
    monkeypatch.setattr(Config, "INTERNAL_TLS_CA", "/some/ca.pem")
    assert _tls_kwargs() == {"verify_certs": False}


def test_index_document_recovers_from_transient_bulk_rejection(mock_client):
    """
    Input:  first client.bulk() call reports errors=True with one item status 429
            (OpenSearch bulk queue full — the routine failure mode under a large
            crawl's write volume); the retry of just that item succeeds
    Output: both chunks end up indexed; bulk() is called twice (initial + 1 retry);
            index_document does not drop or silently miscount the retried chunk
    Details:
        Regression test for finding #1 (crawler not reliably submitting crawled
        pages to OpenSearch): the previous implementation returned
        resp.get("items", []) unchecked, so a 429-rejected item was counted as
        indexed even though OpenSearch never wrote it.
    """
    mock_client.mget.return_value = {"docs": [
        {"_id": "a", "found": False}, {"_id": "b", "found": False},
    ]}
    mock_client.bulk.side_effect = [
        {"errors": True, "items": [
            {"index": {"_id": "a", "status": 201}},
            {"index": {"_id": "b", "status": 429, "error": "rejected execution — queue full"}},
        ]},
        {"errors": False, "items": [{"index": {"_id": "b", "status": 201}}]},
    ]

    with patch("time.sleep") as mock_sleep:
        words = ["one"] * 450 + ["two"] * 450
        text = " ".join(words)
        responses = index_document(
            url="http://kiwix/wiki/Article", port=8082, title="Article",
            crawled_at="2026-08-26T00:00:00", service_nickname="kiwix",
            content_type="text/html", text=text, chunk_size=800, client=mock_client,
        )

    assert mock_client.bulk.call_count == 2
    mock_sleep.assert_called_once()
    assert len(responses) == 2
    assert responses[0]["index"]["status"] == 201
    assert responses[1]["index"]["status"] == 201


def test_index_document_gives_up_after_max_attempts_without_raising(mock_client):
    """
    Input:  every client.bulk() call reports the same item permanently failing
            (status 429 on all 3 attempts)
    Output: index_document returns normally (does not raise) after 3 total bulk
            attempts; the returned item still reflects the failed status so the
            caller/log can see it was not written
    Details:
        One page's unrecoverable write failure must not abort the crawl of every
        other page — matches _http_crawl's per-URL loop having no try/except
        around index_document.
    """
    mock_client.mget.return_value = {"docs": [{"_id": "a", "found": False}]}
    mock_client.bulk.return_value = {
        "errors": True,
        "items": [{"index": {"_id": "a", "status": 429, "error": "rejected execution — queue full"}}],
    }

    with patch("time.sleep"):
        words = ["one"] * 800
        text = " ".join(words)
        responses = index_document(
            url="http://kiwix/wiki/Article", port=8082, title="Article",
            crawled_at="2026-08-26T00:00:00", service_nickname="kiwix",
            content_type="text/html", text=text, chunk_size=800, client=mock_client,
        )

    assert mock_client.bulk.call_count == 3
    assert len(responses) == 1
    assert responses[0]["index"]["status"] == 429
