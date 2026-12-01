"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Unit tests for celery_worker/tasks/vectorize.py, the embedding backfill.
    All tests use a mock OpenSearch client and a patched embedder. No live
    OpenSearch or LLM API required.
"""
# Imports
from unittest.mock import MagicMock, patch


# Functions
def test_vectorize_pending_uses_one_bulk_per_page():
    """
    Input: one page of two unvectorized docs, embedder returns a vector
    Output: a single client.bulk() call carrying both updates; client.update
            is never used
    Details:
        Regression test for efficiency finding #6 (backfill updated OpenSearch
        one document at a time). Each page must be written in a single bulk
        request.
    """
    from celery_worker.tasks import vectorize

    page1 = [
        {"_id": "d1", "_source": {"text": "alpha"}, "sort": [1]},
        {"_id": "d2", "_source": {"text": "beta"}, "sort": [2]},
    ]
    mock_client = MagicMock()
    mock_client.bulk.return_value = {
        "errors": False,
        "items": [{"update": {"_id": "d1", "status": 200}},
                  {"update": {"_id": "d2", "status": 200}}],
    }

    with patch("flask_app.services.opensearch.get_unvectorized",
               side_effect=[page1, []]), \
         patch("celery_worker.tasks.vectorize._embed_page",
               return_value={"d1": [0.1] * 2048, "d2": [0.1] * 2048}):
        vectorized, attempted = vectorize._vectorize_pending_impl(os_client=mock_client)

    assert attempted == 2
    assert vectorized == 2
    mock_client.update.assert_not_called()
    assert mock_client.bulk.call_count == 1

    body = mock_client.bulk.call_args.kwargs.get("body") or mock_client.bulk.call_args.args[0]
    assert len(body) == 4  # 2 docs × (action line + doc line)
    assert body[0] == {"update": {"_index": vectorize._INDEX_NAME, "_id": "d1"}}
    assert body[1] == {"doc": {"embedding": [0.1] * 2048, "vectorized": True}}
    assert body[2] == {"update": {"_index": vectorize._INDEX_NAME, "_id": "d2"}}


def test_vectorize_pending_skips_bulk_when_embedding_unavailable():
    """
    Input: one page of docs but the embedder returns None (LLM API down)
    Output: no bulk call; attempted counted, vectorized stays 0 (deferred)
    """
    from celery_worker.tasks import vectorize

    page1 = [{"_id": "d1", "_source": {"text": "alpha"}, "sort": [1]}]
    mock_client = MagicMock()

    with patch("flask_app.services.opensearch.get_unvectorized",
               side_effect=[page1, []]), \
         patch("celery_worker.tasks.vectorize._embed_page", return_value={"d1": None}):
        vectorized, attempted = vectorize._vectorize_pending_impl(os_client=mock_client)

    assert attempted == 1
    assert vectorized == 0
    mock_client.bulk.assert_not_called()
    mock_client.update.assert_not_called()


def test_vectorize_pending_counts_only_successful_bulk_items():
    """
    Input: a page of two docs where the bulk response reports one item failed
    Output: vectorized counts only the successful item
    """
    from celery_worker.tasks import vectorize

    page1 = [
        {"_id": "d1", "_source": {"text": "alpha"}, "sort": [1]},
        {"_id": "d2", "_source": {"text": "beta"}, "sort": [2]},
    ]
    mock_client = MagicMock()
    mock_client.bulk.return_value = {
        "errors": True,
        "items": [{"update": {"_id": "d1", "status": 200}},
                  {"update": {"_id": "d2", "status": 429, "error": "rejected"}}],
    }

    with patch("flask_app.services.opensearch.get_unvectorized",
               side_effect=[page1, []]), \
         patch("celery_worker.tasks.vectorize._embed_page",
               return_value={"d1": [0.1] * 2048, "d2": [0.1] * 2048}):
        vectorized, attempted = vectorize._vectorize_pending_impl(os_client=mock_client)

    assert attempted == 2
    assert vectorized == 1
    assert mock_client.bulk.call_count == 1


def test_embed_page_batches_normal_sized_docs():
    """
    Input: a page of two normal-sized docs
    Output: a single get_embeddings_batch() call carrying both texts;
            get_embedding is never called
    Details:
        Regression test for efficiency finding #10 (the per-page loop
        embedded one document at a time via get_embedding despite
        get_embeddings_batch already existing for exactly this).
    """
    from celery_worker.tasks import vectorize

    hits = [
        {"_id": "d1", "_source": {"text": "alpha"}},
        {"_id": "d2", "_source": {"text": "beta"}},
    ]

    with patch("flask_app.services.llm.get_embeddings_batch",
               return_value=[[0.1] * 2048, [0.2] * 2048]) as mock_batch, \
         patch("flask_app.services.llm.get_embedding") as mock_single:
        embeddings = vectorize._embed_page(hits, llm_session=None)

    mock_batch.assert_called_once_with(["alpha", "beta"], session=None)
    mock_single.assert_not_called()
    assert embeddings == {"d1": [0.1] * 2048, "d2": [0.2] * 2048}


def test_embed_page_falls_back_to_per_doc_on_batch_failure():
    """
    Input: a page of two normal-sized docs, get_embeddings_batch returns None
    Output: get_embedding is called once per doc as a fallback
    """
    from celery_worker.tasks import vectorize

    hits = [
        {"_id": "d1", "_source": {"text": "alpha"}},
        {"_id": "d2", "_source": {"text": "beta"}},
    ]

    with patch("flask_app.services.llm.get_embeddings_batch", return_value=None), \
         patch("flask_app.services.llm.get_embedding",
               side_effect=[[0.1] * 2048, [0.2] * 2048]) as mock_single:
        embeddings = vectorize._embed_page(hits, llm_session=None)

    assert mock_single.call_count == 2
    assert embeddings == {"d1": [0.1] * 2048, "d2": [0.2] * 2048}


def test_embed_page_routes_oversized_doc_through_embed_text():
    """
    Input: one oversized doc (exceeds _SAFE_EMBED_TOKENS) and one normal doc
    Output: the oversized doc goes through _embed_text individually; the
            normal doc goes through the batch path
    """
    from celery_worker.tasks import vectorize

    big_text = "word " * 5000  # comfortably exceeds _SAFE_EMBED_TOKENS
    hits = [
        {"_id": "big", "_source": {"text": big_text}},
        {"_id": "small", "_source": {"text": "alpha"}},
    ]

    with patch("celery_worker.tasks.vectorize._embed_text",
               return_value=[0.9] * 2048) as mock_embed_text, \
         patch("flask_app.services.llm.get_embeddings_batch",
               return_value=[[0.1] * 2048]) as mock_batch:
        embeddings = vectorize._embed_page(hits, llm_session=None)

    mock_embed_text.assert_called_once_with(big_text, None)
    mock_batch.assert_called_once_with(["alpha"], session=None)
    assert embeddings == {"big": [0.9] * 2048, "small": [0.1] * 2048}


if __name__ == "__main__":
    pass


def _sqlite_vectorize_app():
    """
    Output: a minimal Flask app on in-memory SQLite with the CrawlJob table,
            sharing the global flask_app.db so vectorize_pending's own
            `from flask_app import db` resolves to it.
    """
    from flask import Flask
    from flask_app import db
    from flask_app.models.crawler_target import CrawlerTarget  # noqa: F401  FK target
    from flask_app.models.crawl_job import CrawlJob  # noqa: F401  registers the table

    app = Flask("test_vectorize_wrapper")
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True, SECRET_KEY="t")
    db.init_app(app)
    with app.app_context():
        db.create_all()
    return app


def test_vectorize_pending_creates_no_job_row_when_nothing_pending(monkeypatch):
    """
    Input:  vectorize_pending runs with an impl that finds nothing pending (0, 0)
    Output: returns 0 and creates NO CrawlJob row
    Details:
        BF-pending. An empty no-op vectorize run must not litter the jobs list
        with a "No documents pending" row. The task is dispatched after every
        crawl, so most runs are no-ops.
    """
    from flask_app import db
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks import utils, vectorize

    app = _sqlite_vectorize_app()
    monkeypatch.setattr(utils, "_app", app)
    monkeypatch.setattr(vectorize, "_vectorize_pending_impl", lambda **k: (0, 0))

    result = vectorize._vectorize_pending_task.call_local()
    assert result == 0
    with app.app_context():
        assert db.session.query(CrawlJob).count() == 0


def test_vectorize_pending_records_job_row_when_work_done(monkeypatch):
    """
    Input:  vectorize_pending runs with an impl that vectorized 5/5 docs
    Output: returns 5 and creates exactly one success CrawlJob row
    """
    from flask_app import db
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks import utils, vectorize

    app = _sqlite_vectorize_app()
    monkeypatch.setattr(utils, "_app", app)
    monkeypatch.setattr(vectorize, "_vectorize_pending_impl", lambda **k: (5, 5))

    result = vectorize._vectorize_pending_task.call_local()
    assert result == 5
    with app.app_context():
        rows = db.session.query(CrawlJob).all()
        assert len(rows) == 1
        assert rows[0].kind == "vectorize"
        assert rows[0].status == "success"
        assert "5" in rows[0].message
