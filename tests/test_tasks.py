"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for Celery tasks in celery_worker/tasks/.
    All tests use in-memory SQLite and mock external services;
    no live MariaDB, Nutch, OpenSearch, or LLM API required.
"""
# Imports
import os
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from flask_app import db

# Globals
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "templates")
_STATIC_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "static")


def _fake_pages(pages, leftover=None):
    """
    Input:  pages    - list of (url, title, text) tuples the crawl should see
            leftover - the frontier the generator should return on exhaustion
    Output: a callable suitable for patch(..., side_effect=...) that returns a
            fresh generator per call
    Details:
        iter_discovered_pages streams pages and returns the leftover frontier
        as the generator's return value (StopIteration.value). A plain
        return_value=list mock cannot express that, so tests substitute a real
        generator function.
    """
    def _gen(*_args, **_kwargs):
        for page in pages:
            yield page
        return list(leftover or [])
    return _gen


# Functions
@pytest.fixture
def sqlite_app():
    """
    Input: None
    Output: Flask test app with in-memory SQLite
    Details:
        Imports all models so create_all() registers every table.
    """
    from flask_app.models.user import User                     # noqa: F401
    from flask_app.models.search_history import SearchHistory  # noqa: F401
    from flask_app.models.crawler_target import CrawlerTarget  # noqa: F401
    from flask_app.models.crawl_job import CrawlJob            # noqa: F401

    app = Flask(
        "test_tasks",
        template_folder=_TEMPLATE_DIR,
        static_folder=_STATIC_DIR,
    )
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test"
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield app


@pytest.fixture
def db_session(sqlite_app):
    """
    Input: sqlite_app fixture
    Output: SQLAlchemy session bound to in-memory SQLite
    """
    with sqlite_app.app_context():
        yield db.session


@pytest.fixture
def service_target(db_session):
    """
    Input: db_session fixture
    Output: CrawlerTarget of type 'service' persisted in SQLite
    """
    from flask_app.models.crawler_target import CrawlerTarget
    t = CrawlerTarget(
        nickname="testsvc",
        target_type="service",
        url="svc.lab",
        port=80,
        route="/",
        service="http",
        tls_verify=True,
    )
    db_session.add(t)
    db_session.commit()
    return t


@pytest.fixture
def oai_target(db_session):
    """
    Input: db_session fixture
    Output: CrawlerTarget of type 'oai-pmh' persisted in SQLite
    """
    from flask_app.models.crawler_target import CrawlerTarget
    t = CrawlerTarget(
        nickname="myoai",
        target_type="oai-pmh",
        url="oai.lab",
        endpoint="/oai2d",
    )
    db_session.add(t)
    db_session.commit()
    return t


@pytest.fixture
def feed_target(db_session):
    """
    Input: db_session fixture
    Output: CrawlerTarget of type 'feed' persisted in SQLite
    """
    from flask_app.models.crawler_target import CrawlerTarget
    t = CrawlerTarget(
        nickname="myfeed",
        target_type="feed",
        url="blog.lab",
        feed_path="/rss",
    )
    db_session.add(t)
    db_session.commit()
    return t


@pytest.fixture
def push_target(db_session):
    """
    Input: db_session fixture
    Output: CrawlerTarget of type 'api-push' persisted in SQLite
    """
    from flask_app.models.crawler_target import CrawlerTarget
    t = CrawlerTarget(
        nickname="mypush",
        target_type="api-push",
        url="api.lab",
        adapter="discourse_adapter",
    )
    db_session.add(t)
    db_session.commit()
    return t


def test_crawl_target_creates_crawl_job(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        crawl_target creates a CrawlJob row and sets status to success.
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.crawl import _crawl_target_impl

    os_client = MagicMock()

    with patch("celery_worker.tasks.crawl.iter_discovered_pages", side_effect=_fake_pages([("http://test.local/", "Sample Title", "sample page text")])), \
         patch("celery_worker.tasks.crawl.index_document"), \
         patch("celery_worker.tasks.crawl.delete_stale"):
        job_id = _crawl_target_impl(
            service_target.id, db_session, None, os_client
        )

    job = db_session.get(CrawlJob, job_id)
    assert job is not None
    assert job.target_id == service_target.id
    assert job.status == "success"
    assert job.started_at is not None
    assert job.finished_at is not None


def test_crawl_target_status_failure_on_exception(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        When the crawl raises, CrawlJob status is set to failure.
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.crawl import _crawl_target_impl

    with patch(
        "celery_worker.tasks.crawl.iter_discovered_pages",
        side_effect=RuntimeError("network down"),
    ), pytest.raises(RuntimeError):
        _crawl_target_impl(service_target.id, db_session)

    job = db_session.query(CrawlJob).filter_by(target_id=service_target.id).first()
    assert job.status == "failure"


def test_crawl_target_fails_when_no_urls_discovered(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        When iter_discovered_pages yields nothing (e.g. target host unreachable
        from Docker), the CrawlJob must be marked failure, not success.
        Reproduces the silent-success bug for hosts on isolated VM networks.
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.crawl import _crawl_target_impl

    with patch("celery_worker.tasks.crawl.iter_discovered_pages", side_effect=_fake_pages([])), \
         pytest.raises(RuntimeError, match="no reachable URLs"):
        _crawl_target_impl(service_target.id, db_session)

    job = db_session.query(CrawlJob).filter_by(target_id=service_target.id).first()
    assert job.status == "failure"
    assert "no reachable URLs" in (job.message or "")


# ── incremental crawl ────────────────────────────────────────────────────────

def test_crawl_incremental_resumes_from_saved_frontier(db_session, service_target):
    """
    Input: target.frontier_state pre-populated with a leftover queue
    Output: iter_discovered_pages is called with resume_queue=that frontier, not None
    """
    from celery_worker.tasks.crawl import _crawl_target_impl
    import json

    service_target.frontier_state = json.dumps([["http://svc.lab/next", 1]])
    db_session.commit()

    with patch("celery_worker.tasks.crawl.iter_discovered_pages",
               side_effect=_fake_pages([("http://svc.lab/next", "Next Page", "next page text")])) as discover_mock, \
         patch("celery_worker.tasks.crawl.index_document"), \
         patch("celery_worker.tasks.crawl.delete_stale") as stale_mock:
        _crawl_target_impl(service_target.id, db_session, incremental=True)

    _, kwargs = discover_mock.call_args
    assert kwargs["resume_queue"] == [("http://svc.lab/next", 1)]
    # Incremental never removes stale docs. It only touched a slice of pages.
    stale_mock.assert_not_called()


def test_crawl_incremental_persists_new_frontier(db_session, service_target):
    """
    Output: after a run, target.frontier_state reflects the new leftover queue
    """
    from celery_worker.tasks.crawl import _crawl_target_impl
    import json

    with patch("celery_worker.tasks.crawl.iter_discovered_pages",
               side_effect=_fake_pages([("http://svc.lab/", "Home", "home text")],
                                       [("http://svc.lab/deep", 5)])), \
         patch("celery_worker.tasks.crawl.index_document"), \
         patch("celery_worker.tasks.crawl.delete_stale"):
        _crawl_target_impl(service_target.id, db_session, incremental=True)

    db_session.refresh(service_target)
    assert json.loads(service_target.frontier_state) == [["http://svc.lab/deep", 5]]


def test_crawl_incremental_noop_when_frontier_exhausted(db_session, service_target):
    """
    Input: target.frontier_state == "[]" (previous run discovered everything)
    Output: job succeeds without calling iter_discovered_pages at all
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.crawl import _crawl_target_impl
    import json

    service_target.frontier_state = json.dumps([])
    db_session.commit()

    with patch("celery_worker.tasks.crawl.iter_discovered_pages") as discover_mock, \
         patch("celery_worker.tasks.crawl.delete_stale") as stale_mock:
        job_id = _crawl_target_impl(service_target.id, db_session, incremental=True)

    discover_mock.assert_not_called()
    stale_mock.assert_not_called()
    job = db_session.get(CrawlJob, job_id)
    assert job.status == "success"


def test_crawl_incremental_rejects_non_bfs_target_types(db_session, oai_target):
    """
    Input: target_type='oai-pmh' (no BFS frontier concept)
    Output: ValueError before any CrawlJob is created
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.crawl import _crawl_target_impl

    with pytest.raises(ValueError, match="incremental crawl is not supported"):
        _crawl_target_impl(oai_target.id, db_session, incremental=True)

    assert db_session.query(CrawlJob).filter_by(target_id=oai_target.id).count() == 0


def test_crawl_incremental_task_dispatches_with_incremental_flag(db_session, service_target):
    """
    Input: crawl_incremental Celery task called with an injected db_session
    Output: delegates to _crawl_target_impl(..., incremental=True)
    """
    from celery_worker.tasks.crawl import crawl_incremental

    with patch("celery_worker.tasks.crawl._crawl_target_impl") as impl_mock:
        impl_mock.return_value = 1
        crawl_incremental(service_target.id, db_session)

    impl_mock.assert_called_once_with(service_target.id, db_session, None, None, incremental=True)


def test_crawl_all_dispatches_one_per_target(db_session):
    """
    Input: None
    Output: None
    Details:
        crawl_all dispatches exactly one crawl_target.delay() call per target,
        passing each target's actual DB id.
    """
    from flask_app.models.crawler_target import CrawlerTarget
    from celery_worker.tasks.crawl import crawl_all

    targets = []
    for i in range(3):
        t = CrawlerTarget(nickname=f"svc{i}", target_type="service", url=f"svc{i}.lab")
        db_session.add(t)
        targets.append(t)
    db_session.commit()

    mock_result = MagicMock()
    mock_result.id = "task-abc"

    with patch("celery_worker.tasks.crawl.crawl_target") as mock_task:
        mock_task.delay.return_value = mock_result
        result = crawl_all(_db_session=db_session)

    assert mock_task.delay.call_count == 3
    assert len(result) == 3
    dispatched_ids = {call.args[0] for call in mock_task.delay.call_args_list}
    expected_ids = {t.id for t in targets}
    assert dispatched_ids == expected_ids


def test_reindex_target_crawls_without_pre_wipe(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        reindex_target must NOT pre-wipe the index before crawling.
        It runs a fresh crawl and relies on delete_stale() to remove only
        genuinely-gone pages (those not visited in the current run).
        Verified by: delete_by_nickname is NOT called; a CrawlJob is written
        with status success; delete_stale IS called (stale cleanup still runs).
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.index import reindex_target

    os_client = MagicMock()

    with patch("celery_worker.tasks.crawl.iter_discovered_pages", side_effect=_fake_pages([("http://test.local/", "Sample Title", "sample page text")])), \
         patch("celery_worker.tasks.crawl.index_document"), \
         patch("celery_worker.tasks.crawl.delete_stale") as stale_mock, \
         patch("flask_app.services.opensearch.delete_by_nickname") as del_mock:
        reindex_target(
            service_target.id,
            _db_session=db_session,
            _os_client=os_client,
        )

    del_mock.assert_not_called()
    stale_mock.assert_called_once()
    job = db_session.query(CrawlJob).filter_by(target_id=service_target.id).first()
    assert job is not None
    assert job.status == "success"


def test_reindex_all_dispatches_without_pre_wipe(db_session):
    """
    Input: None
    Output: None
    Details:
        reindex_all must NOT wipe the index before dispatching crawls.
        It dispatches crawl_target.delay() for every target and each crawl
        handles its own stale cleanup. The full-reset path is the separate
        "Drop and recreate" admin operation.
    """
    from flask_app.models.crawler_target import CrawlerTarget
    from celery_worker.tasks.index import reindex_all

    for i in range(2):
        db_session.add(CrawlerTarget(
            nickname=f"t{i}", target_type="service", url=f"t{i}.lab"
        ))
    db_session.commit()

    mock_result = MagicMock()
    mock_result.id = "task-xyz"

    with patch("celery_worker.tasks.index.crawl_target") as task_mock:
        task_mock.delay.return_value = mock_result
        reindex_all(_db_session=db_session)

    assert task_mock.delay.call_count == 2


def test_vectorize_pending_embeds_all_docs():
    """
    Input: None
    Output: None
    Details:
        vectorize_pending calls get_embedding for each unvectorized doc and
        issues a client.update for each successful embedding.
    """
    from celery_worker.tasks.vectorize import _vectorize_pending_impl

    hits = [
        {"_id": "id1", "_source": {"text": "hello world"}, "sort": [1]},
        {"_id": "id2", "_source": {"text": "foo bar"},     "sort": [2]},
    ]
    os_client = MagicMock()
    os_client.search.side_effect = [
        {"hits": {"hits": hits}},
        {"hits": {"hits": []}},
    ]
    os_client.bulk.return_value = {
        "errors": False,
        "items": [{"update": {"_id": "id1", "status": 200}},
                  {"update": {"_id": "id2", "status": 200}}],
    }
    llm_session = MagicMock()
    embed_resp = MagicMock()
    embed_resp.raise_for_status.return_value = None
    embed_resp.json.return_value = {"data": [{"embedding": [0.1] * 768}]}
    llm_session.post.return_value = embed_resp

    vectorized, attempted = _vectorize_pending_impl(
        os_client=os_client, llm_session=llm_session, page_size=10
    )

    assert vectorized == 2
    assert attempted == 2
    # One bulk request for the whole page (not one update per doc).
    assert os_client.bulk.call_count == 1
    os_client.update.assert_not_called()
    body = os_client.bulk.call_args.kwargs["body"]
    assert len(body) == 4  # 2 docs × (action line + doc line)
    assert body[1]["doc"]["vectorized"] is True
    assert len(body[1]["doc"]["embedding"]) == 768


def test_vectorize_pending_skips_on_llm_failure():
    """
    Input: None
    Output: None
    Details:
        When get_embedding returns None, the doc is left unmodified (no update call).
    """
    from celery_worker.tasks.vectorize import _vectorize_pending_impl

    hits = [{"_id": "id1", "_source": {"text": "hello"}, "sort": [1]}]
    os_client = MagicMock()
    os_client.search.side_effect = [
        {"hits": {"hits": hits}},
        {"hits": {"hits": []}},
    ]
    llm_session = MagicMock()
    llm_session.post.side_effect = ConnectionError("unreachable")

    vectorized, attempted = _vectorize_pending_impl(
        os_client=os_client, llm_session=llm_session, page_size=10
    )

    assert vectorized == 0
    assert attempted == 1
    os_client.update.assert_not_called()


def test_embed_text_passes_short_text_directly():
    """
    Input: None
    Output: None
    Details:
        When text token count is within _SAFE_EMBED_TOKENS, _embed_text calls
        get_embedding once without sub-chunking.
    """
    from celery_worker.tasks.vectorize import _embed_text, _enc, _SAFE_EMBED_TOKENS

    short_text = "hello world"
    assert len(_enc.encode(short_text)) < _SAFE_EMBED_TOKENS

    fake_vec = [0.5] * 768
    llm_session = MagicMock()
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"data": [{"embedding": fake_vec}]}
    llm_session.post.return_value = resp

    result = _embed_text(short_text, llm_session)

    assert llm_session.post.call_count == 1
    assert result == fake_vec


def test_embed_text_sub_chunks_and_averages_long_text(monkeypatch):
    """
    Input: None
    Output: None
    Details:
        When text exceeds _SAFE_EMBED_TOKENS, _embed_text splits it into
        sub-chunks, embeds them all in ONE batched request, and returns the
        element-wise mean. The mock returns one embedding per input item.
        Monkeypatches _enc and _SAFE_EMBED_TOKENS so the failover fires on
        a short test input without needing genuinely dense content.
    """
    import celery_worker.tasks.vectorize as vmod

    monkeypatch.setattr(vmod, "_enc", type("FakeEnc", (), {
        "encode": staticmethod(lambda text: list(range(len(text.split()) * 3)))
    })())
    # Force threshold to 5 so any multi-word text triggers sub-chunking
    monkeypatch.setattr(vmod, "_SAFE_EMBED_TOKENS", 5)

    text = " ".join(["word"] * 10)  # 10 words, well over threshold

    llm_session = MagicMock()

    def fake_post(url, json=None, timeout=None):
        # Batched request: one embedding per input item, echoing the index.
        inp = json.get("input")
        items = inp if isinstance(inp, list) else [inp]
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.json.return_value = {
            "data": [{"index": i, "embedding": [1.0] * 768} for i in range(len(items))]
        }
        return r

    llm_session.post.side_effect = fake_post

    result = vmod._embed_text(text, llm_session)

    # One batched HTTP call for all sub-chunks (not one per chunk).
    assert llm_session.post.call_count == 1
    sent = llm_session.post.call_args.kwargs["json"]["input"]
    assert isinstance(sent, list) and len(sent) > 1
    assert result == [1.0] * 768
    # Average of identical vectors is the same vector
    assert result is not None
    assert abs(result[0] - 1.0) < 1e-6
    assert len(result) == 768


def test_vectorize_pending_all_docs_processed_across_pages():
    """
    Input: None
    Output: None
    Details:
        Regression test for multi-page vectorization. When docs are spread
        across two pages, all docs must be attempted and vectorized.
        search_after cursor pagination means the page boundary never shifts
        when a doc is updated mid-stream.
    """
    from celery_worker.tasks.vectorize import _vectorize_pending_impl

    page1_hits = [
        {"_id": "id1", "_source": {"text": "doc one"},   "sort": [1]},
        {"_id": "id2", "_source": {"text": "doc two"},   "sort": [2]},
    ]
    page2_hits = [
        {"_id": "id3", "_source": {"text": "doc three"}, "sort": [3]},
    ]
    os_client = MagicMock()
    os_client.search.side_effect = [
        {"hits": {"hits": page1_hits}},
        {"hits": {"hits": page2_hits}},
        {"hits": {"hits": []}},
    ]
    os_client.bulk.return_value = {"errors": False, "items": []}

    llm_session = MagicMock()
    embed_resp = MagicMock()
    embed_resp.raise_for_status.return_value = None
    embed_resp.json.return_value = {"data": [{"embedding": [0.1] * 768}]}
    llm_session.post.return_value = embed_resp

    vectorized, attempted = _vectorize_pending_impl(
        os_client=os_client, llm_session=llm_session, page_size=2
    )

    assert attempted == 3
    assert vectorized == 3
    # One bulk per page (2 pages with docs).
    assert os_client.bulk.call_count == 2
    updated_ids = set()
    for c in os_client.bulk.call_args_list:
        for line in c.kwargs["body"]:
            if "update" in line:
                updated_ids.add(line["update"]["_id"])
    assert updated_ids == {"id1", "id2", "id3"}


def test_scheduled_crawl_dispatches_by_nickname(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        scheduled_crawl looks up the target by nickname and calls _crawl_target_impl
        with the correct target_id as the first positional argument.
    """
    from celery_worker.tasks.crawl import scheduled_crawl
    from unittest.mock import call as mock_call

    with patch("celery_worker.tasks.crawl._crawl_target_impl", return_value=42) as impl_mock:
        result = scheduled_crawl("testsvc", _db_session=db_session)

    assert result == 42
    impl_mock.assert_called_once()
    called_target_id = impl_mock.call_args.args[0]
    assert called_target_id == service_target.id, (
        f"expected target_id={service_target.id}, got {called_target_id}"
    )


def test_scheduled_crawl_unknown_nickname_returns_none(db_session):
    """
    Input: None
    Output: None
    Details:
        scheduled_crawl returns None when no target matches the given nickname.
    """
    from celery_worker.tasks.crawl import scheduled_crawl

    result = scheduled_crawl("does-not-exist", _db_session=db_session)
    assert result is None


def test_harvest_oai_uses_correct_source_type(db_session, oai_target):
    """
    Input: None
    Output: None
    Details:
        _harvest_oai_impl calls index_document with source_type='oai-pmh'
        when docs are provided via _docs injection.
    """
    from celery_worker.tasks.crawl import _harvest_oai_impl

    fake_docs = [{"url": "http://oai.lab/rec1", "title": "Rec 1", "text": "content"}]
    os_client = MagicMock()

    with patch("celery_worker.tasks.crawl.index_document") as idx_mock, \
         patch("celery_worker.tasks.crawl.delete_stale"):
        _harvest_oai_impl(oai_target, os_client=os_client, _docs=fake_docs)

    idx_mock.assert_called_once()
    assert idx_mock.call_args.kwargs["source_type"] == "oai-pmh"
    assert idx_mock.call_args.kwargs["service_nickname"] == "myoai"


def test_harvest_oai_streams_batches_without_buffering(db_session, oai_target):
    """
    Input: None
    Output: None
    Details:
        On the real-fetch path, each resumption-token batch is indexed as it
        arrives rather than buffered. Verified by interleaving order: every doc
        in batch 1 is indexed before _oai_fetch is called for batch 2.
    """
    from celery_worker.tasks.crawl import _harvest_oai_impl

    batch1 = [{"url": "http://oai.lab/r1", "title": "R1", "text": "a"},
              {"url": "http://oai.lab/r2", "title": "R2", "text": "b"}]
    batch2 = [{"url": "http://oai.lab/r3", "title": "R3", "text": "c"}]
    fetch_returns = [(batch1, "tok"), (batch2, None)]
    events = []

    def fake_fetch(*_args, **_kwargs):
        events.append(("fetch", len(fetch_returns)))
        return fetch_returns.pop(0)

    def record_index(**kwargs):
        events.append(("index", kwargs["url"]))

    with patch("celery_worker.tasks.crawl._oai_fetch", side_effect=fake_fetch), \
         patch("celery_worker.tasks.crawl.index_document", side_effect=record_index) as idx_mock, \
         patch("celery_worker.tasks.crawl.delete_stale"):
        _harvest_oai_impl(oai_target, os_client=MagicMock())

    assert idx_mock.call_count == 3
    # batch1's two docs are indexed before the second fetch happens (streaming).
    assert events == [
        ("fetch", 2),
        ("index", "http://oai.lab/r1"),
        ("index", "http://oai.lab/r2"),
        ("fetch", 1),
        ("index", "http://oai.lab/r3"),
    ]


def test_harvest_feeds_uses_correct_source_type(db_session, feed_target):
    """
    Input: None
    Output: None
    Details:
        _harvest_feeds_impl calls index_document with source_type='rss'.
    """
    from celery_worker.tasks.crawl import _harvest_feeds_impl

    fake_docs = [{"url": "http://blog.lab/post1", "title": "Post 1", "text": "body"}]
    os_client = MagicMock()

    with patch("celery_worker.tasks.crawl.index_document") as idx_mock, \
         patch("celery_worker.tasks.crawl.delete_stale"):
        _harvest_feeds_impl(feed_target, os_client=os_client, _docs=fake_docs)

    idx_mock.assert_called_once()
    assert idx_mock.call_args.kwargs["source_type"] == "rss"


def test_push_api_content_uses_correct_source_type(db_session, push_target):
    """
    Input: None
    Output: None
    Details:
        _push_api_content_impl calls index_document with source_type='api-push'.
    """
    from celery_worker.tasks.crawl import _push_api_content_impl

    fake_docs = [{"url": "http://api.lab/item1", "title": "Item", "text": "data"}]
    os_client = MagicMock()

    with patch("celery_worker.tasks.crawl.index_document") as idx_mock, \
         patch("celery_worker.tasks.crawl.delete_stale"):
        _push_api_content_impl(push_target, os_client=os_client, _docs=fake_docs)

    idx_mock.assert_called_once()
    assert idx_mock.call_args.kwargs["source_type"] == "api-push"


def test_crawl_job_lifecycle(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        CrawlJob row transitions: created with status started, finishes as success.
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.crawl import _crawl_target_impl

    os_client = MagicMock()

    with patch("celery_worker.tasks.crawl.iter_discovered_pages", side_effect=_fake_pages([("http://test.local/", "Sample Title", "sample page text")])), \
         patch("celery_worker.tasks.crawl.index_document"), \
         patch("celery_worker.tasks.crawl.delete_stale"):
        job_id = _crawl_target_impl(service_target.id, db_session, None, os_client)

    jobs = db_session.query(CrawlJob).filter_by(target_id=service_target.id).all()
    assert len(jobs) == 1
    assert jobs[0].status == "success"
    assert jobs[0].started_at is not None
    assert jobs[0].finished_at is not None


def test_beat_schedule_loaded_from_db(db_session):
    """
    Input: None
    Output: None
    Details:
        load_beat_schedule() reads CrawlerTarget rows with schedule_yaml set,
        converts them to crontab entries, and sets celery.conf.beat_schedule.
        Targets without schedule_yaml are skipped.
    """
    import yaml
    from celery.schedules import crontab
    from flask_app.models.crawler_target import CrawlerTarget
    from celery_worker.app import celery, load_beat_schedule

    sched = {"frequency": "daily", "time": "03:00"}
    t1 = CrawlerTarget(
        nickname="sched-svc",
        target_type="service",
        url="svc.lab",
        schedule_yaml=yaml.dump(sched),
    )
    t2 = CrawlerTarget(
        nickname="no-sched-svc",
        target_type="service",
        url="svc2.lab",
        schedule_yaml=None,
    )
    db_session.add_all([t1, t2])
    db_session.commit()

    load_beat_schedule(_db_session=db_session)

    assert "sched-svc" in celery.conf.beat_schedule
    entry = celery.conf.beat_schedule["sched-svc"]
    assert isinstance(entry["schedule"], crontab)
    assert 3 in entry["schedule"].hour
    assert 0 in entry["schedule"].minute
    assert entry["task"] == "celery_worker.tasks.crawl.scheduled_crawl"
    assert entry["args"] == ["sched-svc"]

    # Target with no schedule_yaml must not appear
    assert "no-sched-svc" not in celery.conf.beat_schedule


if __name__ == "__main__":
    import pytest as _pytest
    _pytest.main([__file__, "-v"])
