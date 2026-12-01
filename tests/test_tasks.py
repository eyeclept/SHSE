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

from celery_worker.tasks import harvest as _harvest_mod
_REAL_INDEX_PENDING = _harvest_mod.index_pending


@pytest.fixture(autouse=True)
def _no_index_enqueue(monkeypatch):
    """Crawl tests must not touch a broker; indexing is a separate stage."""
    monkeypatch.setattr(_harvest_mod, "index_pending", MagicMock(name="index_pending"))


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
            if len(page) == 3:
                yield (*page, [])
            else:
                yield page
        return list(leftover or [])
    return _gen


# Functions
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
    from celery_worker.tasks.harvest import _crawl_target_impl

    os_client = MagicMock()

    with patch("celery_worker.tasks.harvest.iter_discovered_pages", side_effect=_fake_pages([("http://test.local/", "Sample Title", "sample page text")])), \
         patch("flask_app.services.opensearch.index_document"), \
         patch("flask_app.services.opensearch.delete_stale"):
        job_id = _crawl_target_impl(
            service_target.id, db_session, None, os_client
        )

    job = db_session.get(CrawlJob, job_id)
    assert job is not None
    assert job.target_id == service_target.id
    assert job.status == "success"
    assert job.started_at is not None
    assert job.finished_at is not None


def test_crawl_all_links_removes_caps(db_session, service_target):
    """
    Input: an all-links crawl over a target
    Output: the job is kind crawl_all and discovery runs resumable with no caps
    """
    from celery_worker.tasks import harvest

    with patch("celery_worker.tasks.harvest.iter_discovered_pages",
               side_effect=_fake_pages([("http://svc.lab/", "Home", "home text")])) as gen, \
         patch.object(harvest, "row_count", return_value=1), \
         patch.object(harvest, "queued_urls", return_value=0):
        job_id = harvest._crawl_target_impl(
            service_target.id, db_session, None, MagicMock(), all_links=True)

    kwargs = gen.call_args.kwargs
    assert kwargs["max_depth"] == -1
    assert kwargs["max_urls"] == 0
    assert kwargs["max_frontier"] == 0
    assert kwargs["resume"] is True

    from flask_app.models.crawl_job import CrawlJob
    assert db_session.get(CrawlJob, job_id).kind == "crawl_all"


def test_crawl_target_status_failure_on_exception(db_session, service_target):
    """
    Input: None
    Output: None
    Details:
        When the crawl raises, CrawlJob status is set to failure.
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.harvest import _crawl_target_impl

    with patch(
        "celery_worker.tasks.harvest.iter_discovered_pages",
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
    from celery_worker.tasks.harvest import _crawl_target_impl

    with patch("celery_worker.tasks.harvest.iter_discovered_pages", side_effect=_fake_pages([])), \
         pytest.raises(RuntimeError, match="no reachable URLs"):
        _crawl_target_impl(service_target.id, db_session)

    job = db_session.query(CrawlJob).filter_by(target_id=service_target.id).first()
    assert job.status == "failure"
    assert "no reachable URLs" in (job.message or "")


# ── incremental crawl ────────────────────────────────────────────────────────

def test_crawl_incremental_resumes_from_saved_frontier(db_session, service_target):
    """
    Input: SQLite frontier still has queued URLs
    Output: iter_discovered_pages is called with resume=True
    """
    from celery_worker.tasks.harvest import _crawl_target_impl

    with patch("celery_worker.tasks.harvest.queued_urls", return_value=1), \
         patch("celery_worker.tasks.harvest.iter_discovered_pages",
               side_effect=_fake_pages([("http://svc.lab/next", "Next Page", "next page text")])) as discover_mock, \
         patch("flask_app.services.opensearch.index_document"), \
         patch("flask_app.services.opensearch.delete_stale") as stale_mock:
        _crawl_target_impl(service_target.id, db_session, incremental=True)

    _, kwargs = discover_mock.call_args
    assert kwargs["resume"] is True
    stale_mock.assert_not_called()



def test_crawl_incremental_leaves_legacy_frontier_untouched(db_session, service_target):
    """
    Output: after a run, the legacy frontier_state column is not written
    Details:
        SQLite holds the real frontier. Keeping a truncated JSON copy would
        create a second, stale source of truth.
    """
    from celery_worker.tasks.harvest import _crawl_target_impl

    service_target.frontier_state = None
    db_session.commit()

    with patch("celery_worker.tasks.harvest.queued_urls", return_value=1), \
         patch("celery_worker.tasks.harvest.iter_discovered_pages",
               side_effect=_fake_pages([("http://svc.lab/", "Home", "home text")],
                                       [("http://svc.lab/deep", 5)])), \
         patch("flask_app.services.opensearch.index_document"), \
         patch("flask_app.services.opensearch.delete_stale"):
        _crawl_target_impl(service_target.id, db_session, incremental=True)

    db_session.refresh(service_target)
    assert service_target.frontier_state is None



def test_crawl_incremental_noop_when_frontier_exhausted(db_session, service_target):
    """
    Input: queued_urls returns 0
    Output: job succeeds without calling iter_discovered_pages
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.harvest import _crawl_target_impl

    with patch("celery_worker.tasks.harvest.queued_urls", return_value=0), \
         patch("celery_worker.tasks.harvest.iter_discovered_pages") as discover_mock, \
         patch("flask_app.services.opensearch.delete_stale") as stale_mock:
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
    from celery_worker.tasks.harvest import _crawl_target_impl

    with pytest.raises(ValueError, match="incremental crawl is not supported"):
        _crawl_target_impl(oai_target.id, db_session, incremental=True)

    assert db_session.query(CrawlJob).filter_by(target_id=oai_target.id).count() == 0


def test_crawl_incremental_task_dispatches_with_incremental_flag(db_session, service_target):
    """
    Input: crawl_incremental Celery task called with an injected db_session
    Output: delegates to _crawl_target_impl(..., incremental=True)
    """
    from celery_worker.tasks.harvest import crawl_incremental

    with patch("celery_worker.tasks.harvest._crawl_target_impl") as impl_mock:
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
    from celery_worker.tasks.harvest import crawl_all

    targets = []
    for i in range(3):
        t = CrawlerTarget(nickname=f"svc{i}", target_type="service", url=f"svc{i}.lab")
        db_session.add(t)
        targets.append(t)
    db_session.commit()

    mock_result = MagicMock()
    mock_result.id = "task-abc"

    with patch("celery_worker.tasks.harvest.crawl_target") as mock_task:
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
        reindex_target must not pre-wipe the index before crawling. It runs a
        fresh crawl, which only enqueues the index stage; stale cleanup
        happens there after the writes.
    """
    from flask_app.models.crawl_job import CrawlJob
    from celery_worker.tasks.index import reindex_target

    os_client = MagicMock()

    with patch("celery_worker.tasks.harvest.iter_discovered_pages", side_effect=_fake_pages([("http://test.local/", "Sample Title", "sample page text")])), \
         patch("flask_app.services.opensearch.delete_by_nickname") as del_mock:
        reindex_target(
            service_target.id,
            _db_session=db_session,
            _os_client=os_client,
        )

    del_mock.assert_not_called()
    _harvest_mod.index_pending.delay.assert_called_once()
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
    embed_resp.json.return_value = {"data": [{"embedding": [0.1] * 2048}]}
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
    assert len(body[1]["doc"]["embedding"]) == 2048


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

    fake_vec = [0.5] * 2048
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
            "data": [{"index": i, "embedding": [1.0] * 2048} for i in range(len(items))]
        }
        return r

    llm_session.post.side_effect = fake_post

    result = vmod._embed_text(text, llm_session)

    # One batched HTTP call for all sub-chunks (not one per chunk).
    assert llm_session.post.call_count == 1
    sent = llm_session.post.call_args.kwargs["json"]["input"]
    assert isinstance(sent, list) and len(sent) > 1
    assert result == [1.0] * 2048
    # Average of identical vectors is the same vector
    assert result is not None
    assert abs(result[0] - 1.0) < 1e-6
    assert len(result) == 2048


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
    embed_resp.json.return_value = {"data": [{"embedding": [0.1] * 2048}]}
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
    from celery_worker.tasks.harvest import scheduled_crawl
    from unittest.mock import call as mock_call

    with patch("celery_worker.tasks.harvest._crawl_target_impl", return_value=42) as impl_mock:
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
    from celery_worker.tasks.harvest import scheduled_crawl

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
    from celery_worker.tasks.harvest import _harvest_oai_impl

    fake_docs = [{"url": "http://oai.lab/rec1", "title": "Rec 1", "text": "content"}]
    os_client = MagicMock()

    with patch("flask_app.services.opensearch.index_document") as idx_mock, \
         patch("flask_app.services.opensearch.delete_stale"):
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
    from celery_worker.tasks.harvest import _harvest_oai_impl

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

    with patch("celery_worker.tasks.harvest._oai_fetch", side_effect=fake_fetch), \
         patch("flask_app.services.opensearch.index_document", side_effect=record_index) as idx_mock, \
         patch("flask_app.services.opensearch.delete_stale"):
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
    from celery_worker.tasks.harvest import _harvest_feeds_impl

    fake_docs = [{"url": "http://blog.lab/post1", "title": "Post 1", "text": "body"}]
    os_client = MagicMock()

    with patch("flask_app.services.opensearch.index_document") as idx_mock, \
         patch("flask_app.services.opensearch.delete_stale"):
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
    from celery_worker.tasks.harvest import _push_api_content_impl

    fake_docs = [{"url": "http://api.lab/item1", "title": "Item", "text": "data"}]
    os_client = MagicMock()

    with patch("flask_app.services.opensearch.index_document") as idx_mock, \
         patch("flask_app.services.opensearch.delete_stale"):
        _push_api_content_impl(push_target, os_client=os_client, _docs=fake_docs)

    idx_mock.assert_called_once()
    assert idx_mock.call_args.kwargs["source_type"] == "api-push"


def test_periodic_schedule_loaded_from_db(db_session):
    """
    Input: one target with a daily schedule, one without
    Output: load_periodic_tasks registers a Huey periodic task for the first
            target only, and its crontab fires at 03:00
    """
    import datetime
    import yaml
    from flask_app.models.crawler_target import CrawlerTarget
    from celery_worker.app import huey, load_periodic_tasks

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

    load_periodic_tasks(_db_session=db_session)

    keys = [k for k in huey._registry._registry if k.endswith("scheduled_crawl_sched-svc")]
    assert keys, f"no periodic task registered: {list(huey._registry._registry)}"
    task = huey._registry._registry[keys[0]]
    assert task.validate_datetime(task, datetime.datetime(2026, 1, 1, 3, 0))
    assert not task.validate_datetime(task, datetime.datetime(2026, 1, 1, 4, 0))

    # Target with no schedule_yaml must not appear
    assert not [k for k in huey._registry._registry
                if k.endswith("scheduled_crawl_no-sched-svc")]


def test_crawl_with_only_staged_rows_succeeds(tmp_path, monkeypatch, db_session, service_target):
    """
    Input: the frontier holds only rows waiting to be indexed
    Output: the crawl succeeds (nothing to discover) and enqueues the index stage
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text,"
        " content_type, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        (str(service_target.id), "http://svc.lab/", 0, "fetched", "Home",
         "home text", "text/html", "2026-01-01T00:00:00"),
    )
    conn.commit()
    conn.close()

    with patch("flask_app.services.crawler._site_meta", return_value=([], [])):
        job_id = _harvest_mod._crawl_target_impl(service_target.id, db_session, None, MagicMock())

    from flask_app.models.crawl_job import CrawlJob
    assert db_session.get(CrawlJob, job_id).status == "success"
    kwargs = _harvest_mod.index_pending.delay.call_args.kwargs
    assert kwargs["incremental"] is False
    assert kwargs["run_start"]

    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    state = conn.execute("SELECT state FROM pages").fetchone()[0]
    conn.close()
    assert state == "fetched", "a no-op pass must not drop the staged content"


def test_index_pending_writes_fetched_rows(tmp_path, monkeypatch, service_target):
    """
    Input: SQLite rows in state fetched (one page, one image)
    Output: index_document for each with the stored fields, rows become indexed,
            and no deletion runs because no row is gone
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text,"
        " content_type, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        (str(service_target.id), "http://svc.lab/", 0, "fetched", "Home",
         "home text", "text/html", "2026-01-01T00:00:00"),
    )
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text,"
        " content_type, page_url, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (str(service_target.id), "http://svc.lab/a.png", 0, "fetched", "Alpha",
         "Alpha", "image/*", "http://svc.lab/", "2026-01-01T00:00:00"),
    )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        result = _REAL_INDEX_PENDING.call_local(
            service_target.id, run_start="2026-01-01T00:00:00",
            incremental=False, port=80, service_nickname="svc",
        )

    calls = {c.kwargs["url"]: c.kwargs for c in backend.index_document.call_args_list}
    assert set(calls) == {"http://svc.lab/", "http://svc.lab/a.png"}
    assert calls["http://svc.lab/a.png"]["content_type"] == "image/*"
    assert calls["http://svc.lab/a.png"]["page_url"] == "http://svc.lab/"
    assert calls["http://svc.lab/"]["text"] == "home text"
    # No row is gone, so the deletion stage must stay silent.
    backend.delete_urls.assert_not_called()
    assert result["indexed"] == 2

    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    states = {row[0] for row in conn.execute("SELECT state FROM pages")}
    conn.close()
    assert states == {"indexed"}


def test_index_pending_deletes_only_gone_urls(tmp_path, monkeypatch, service_target):
    """
    Input: one live row and one row recorded gone (404)
    Output: delete_urls receives exactly the gone URL; the live page is kept
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    for url, state in (("http://svc.lab/", "indexed"), ("http://svc.lab/dead", "gone")):
        conn.execute(
            "INSERT INTO pages (target_key, url, depth, state) VALUES (?,?,?,?)",
            (str(service_target.id), url, 0, state),
        )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(
            service_target.id, run_start="2026-01-01T00:00:00",
            incremental=False, port=80, service_nickname="svc",
        )

    backend.delete_urls.assert_called_once_with("svc", ["http://svc.lab/dead"])
    assert backend.delete_stale.call_count == 0


def test_unchanged_page_survives_a_reindex_pass(tmp_path, monkeypatch, service_target):
    """
    Input: a page indexed once, then answered by a real 304 on the next crawl
    Output: the row stays indexed, no row goes gone, and the index stage
            submits no deletion
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    db = Config.CRAWLER_DB_PATH
    seed = "http://svc.lab/"

    first = MagicMock()
    first.raise_for_status.return_value = None
    first.headers = {"Content-Type": "text/html", "ETag": '"v1"'}
    first.text = "<html><body>home text</body></html>"
    first.url = seed
    first.status_code = 200

    with patch.object(crawler, "_get", lambda *a, **k: first), \
         patch.object(crawler, "_site_meta", lambda *a, **k: ([], [])):
        list(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db,
                                           target_key=str(service_target.id)))

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(service_target.id, run_start="2026-01-01T00:00:00",
                                       incremental=False, service_nickname="svc")
    backend.reset_mock()

    not_modified = MagicMock()
    not_modified.status_code = 304
    not_modified.url = seed
    with patch.object(crawler, "_get", lambda *a, **k: not_modified), \
         patch.object(crawler, "_site_meta", lambda *a, **k: ([], [])):
        list(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db,
                                           target_key=str(service_target.id)))

    assert crawler.gone_urls(db, str(service_target.id)) == []
    conn = crawler._crawler_connect(db)
    state = conn.execute("SELECT state FROM pages WHERE url=?", (seed,)).fetchone()[0]
    conn.close()
    assert state == "indexed"

    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(service_target.id, run_start="2026-01-02T00:00:00",
                                       incremental=False, service_nickname="svc")
    backend.delete_urls.assert_not_called()
    backend.index_document.assert_not_called()


def test_index_pending_recovers_rows_left_indexing(tmp_path, monkeypatch, service_target):
    """
    Input: rows left in state "indexing" by a killed pass
    Output: they are claimed again and indexed
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text)"
        " VALUES (?,?,0,'indexing','Home','home text')",
        (str(service_target.id), "http://svc.lab/"),
    )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        result = _REAL_INDEX_PENDING.call_local(service_target.id, run_start=None)

    assert result["indexed"] == 1
    backend.index_document.assert_called_once()
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    assert conn.execute("SELECT state FROM pages").fetchone()[0] == "indexed"
    conn.close()


def test_index_pending_marks_titled_rows_as_title_only(tmp_path, monkeypatch,
                                                       service_target):
    """
    Input: a row staged by a links-only pass
    Output: indexed with its title as text and full_text false
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, content_type)"
        " VALUES (?,?,0,'titled','Eiffel Tower','text/html')",
        (str(service_target.id), "http://svc.lab/A/Eiffel_Tower"),
    )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(service_target.id, run_start=None)

    kwargs = backend.index_document.call_args.kwargs
    assert kwargs["text"] == "Eiffel Tower"
    assert kwargs["full_text"] is False


def test_index_pending_ignores_alias_rows(tmp_path, monkeypatch, service_target):
    """
    Input: a redirect alias row and a fetched page
    Output: only the fetched page is written; the alias causes no write
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title)"
        " VALUES (?,?,0,'indexed','Alias')",
        (str(service_target.id), "http://svc.lab/alias"),
    )
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text)"
        " VALUES (?,?,0,'fetched','Home','home text')",
        (str(service_target.id), "http://svc.lab/"),
    )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(service_target.id, run_start=None)

    urls = [c.kwargs["url"] for c in backend.index_document.call_args_list]
    assert urls == ["http://svc.lab/"]


def test_index_pending_deletes_images_of_gone_page(tmp_path, monkeypatch, service_target):
    """
    Input: a gone page and a gone image row
    Output: both URLs reach delete_urls in one call
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, page_url)"
        " VALUES (?,?,0,'gone',?)",
        (str(service_target.id), "http://svc.lab/a.png", "http://svc.lab/"),
    )
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state)"
        " VALUES (?,?,0,'gone')",
        (str(service_target.id), "http://svc.lab/"),
    )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(
            service_target.id, run_start="2026-01-01T00:00:00",
            incremental=False, service_nickname="svc",
        )

    backend.delete_urls.assert_called_once()
    passed = set(backend.delete_urls.call_args.args[1])
    assert passed == {"http://svc.lab/", "http://svc.lab/a.png"}


def test_index_pending_writes_before_deleting(tmp_path, monkeypatch, service_target):
    """
    Input: one fetched page and one gone URL
    Output: the write is submitted before the deletion, keeping queue order
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text)"
        " VALUES (?,?,0,'fetched','Home','home text')",
        (str(service_target.id), "http://svc.lab/"),
    )
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state) VALUES (?,?,0,'gone')",
        (str(service_target.id), "http://svc.lab/dead"),
    )
    conn.commit()
    conn.close()

    order = []
    backend = MagicMock()
    backend.index_document.side_effect = lambda **kw: order.append(("write", kw["url"]))
    backend.delete_urls.side_effect = lambda nickname, urls: order.append(("delete", urls))
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(
            service_target.id, run_start="2026-01-01T00:00:00",
            incremental=False, service_nickname="svc",
        )

    assert order == [("write", "http://svc.lab/"),
                     ("delete", ["http://svc.lab/dead"])]


@pytest.mark.xfail(strict=True, reason="no reconcile pass: a doc lost out of band stays lost")
def test_index_pending_restores_rows_missing_from_index(tmp_path, monkeypatch, service_target):
    """
    Input: SQLite says indexed but the URL has no document in the index
    Output: the row is written again
    Details:
        Documents can vanish out of band (a wipe, a manual delete). SQLite is
        the source of truth, so the index stage should detect the mismatch.
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text)"
        " VALUES (?,?,0,'indexed','Home','home text')",
        (str(service_target.id), "http://svc.lab/"),
    )
    conn.commit()
    conn.close()

    backend = MagicMock()
    with patch("celery_worker.tasks.harvest.get_backend", return_value=backend):
        _REAL_INDEX_PENDING.call_local(service_target.id, run_start=None)

    backend.index_document.assert_called_once()


def test_index_pending_leaves_rows_when_backend_down(tmp_path, monkeypatch, service_target):
    """
    Input: the search backend raises on create_index
    Output: no exception, state unavailable, rows stay fetched for a later pass
    """
    from flask_app.config import Config
    from flask_app.services import crawler

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text,"
        " content_type, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        (str(service_target.id), "http://svc.lab/", 0, "fetched", "Home",
         "home text", "text/html", "2026-01-01T00:00:00"),
    )
    conn.commit()
    conn.close()

    with patch("celery_worker.tasks.harvest.get_backend",
               side_effect=RuntimeError("meili down")):
        result = _REAL_INDEX_PENDING.call_local(service_target.id, run_start=None)

    assert result["state"] == "unavailable"
    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    assert conn.execute("SELECT state FROM pages").fetchone()[0] == "fetched"
    conn.close()


if __name__ == "__main__":
    import pytest as _pytest
    _pytest.main([__file__, "-v"])
