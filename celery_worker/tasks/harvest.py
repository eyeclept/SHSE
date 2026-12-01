"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

    Description:
    Crawl and harvest Huey tasks.
    crawl_target dispatches to the correct harvest function based on target type.
    crawl_all iterates all targets and fans out to crawl_target.
    scheduled_crawl is the scheduler entry point (dispatches by nickname).
"""
# Imports
import logging
from datetime import datetime

from celery_worker.app import huey
from flask_app.services.crawler import (
    _crawler_connect,
    claim_fetched,
    finish_index,
    iter_discovered_pages,
    queued_urls,
    row_count,
    gone_urls,
)
from flask_app.services.index_backend import get_backend
from flask_app.config import Config
from celery_worker.tasks.utils import _build_app_context, enqueue

# Globals
_INDEX_NAME = "shse_pages"
logger = logging.getLogger(__name__)
_OAI_NS = {
    "oai":    "http://www.openarchives.org/OAI/2.0/",
    "dc":     "http://purl.org/dc/elements/1.1/",
    "oai_dc": "http://www.openarchives.org/OAI/2.0/oai_dc/",
}


def _crawl_target_impl(target_id, db_session, nutch_session=None, os_client=None,
                        incremental=False, all_links=False):
    """
    Input:
        target_id     - int, CrawlerTarget primary key
        db_session    - SQLAlchemy session
        nutch_session - unused; kept so existing tests can pass a dummy session
        os_client     - optional OpenSearch client (injectable for tests)
        incremental   - bool, see _http_crawl. Only valid for target_type in
                        ("service", "network") - raises otherwise.
        all_links     - bool, walk every reachable URL: no depth cap, no URL
                        cap, no frontier cap, and only unseen URLs are fetched.
                        Links-only: titles are kept, bodies are not.
    Output:
        int - CrawlJob id of the created job
    Details:
        Creates a CrawlJob, routes to the correct harvest implementation, then
        updates the job status on success or failure.
    """
    from flask_app.models.crawler_target import CrawlerTarget
    from flask_app.models.crawl_job import CrawlJob

    target = db_session.get(CrawlerTarget, target_id)
    if target is None:
        raise ValueError(f"CrawlerTarget {target_id} not found")
    if incremental and target.target_type not in ("service", "network"):
        raise ValueError(
            f"incremental crawl is not supported for target_type={target.target_type!r} "
            f"(target {target_id}) — only 'service'/'network' targets have a BFS frontier"
        )

    job = CrawlJob(
        target_id=target_id,
        kind="crawl_all" if all_links else (
            "crawl_incremental" if incremental else "crawl"
        ),
        status="started",
        started_at=datetime.utcnow(),
    )
    db_session.add(job)
    db_session.commit()
    logger.info("CrawlJob %s started — target_id=%s task_id=%s", job.id, target_id, job.task_id)

    try:
        if target.target_type in ("service", "network"):
            _http_crawl(target, os_client, job=job, db_session=db_session,
                         incremental=incremental, all_links=all_links)
        elif target.target_type == "oai-pmh":
            _harvest_oai_impl(target, os_client)
        elif target.target_type == "feed":
            _harvest_feeds_impl(target, os_client)
        elif target.target_type == "api-push":
            _push_api_content_impl(target, os_client)
        job.status = "success"
        job.progress = 100
        job.finished_at = datetime.utcnow()
        job.message = None
        logger.info("CrawlJob %s success — target_id=%s", job.id, target_id)
    except Exception as exc:
        job.status = "failure"
        job.finished_at = datetime.utcnow()
        job.message = str(exc)[:500]
        logger.exception("CrawlJob %s failure — target_id=%s", job.id, target_id)
        db_session.commit()
        raise exc

    db_session.commit()

    return job.id


def _http_crawl(target, os_client=None, job=None, db_session=None,
                  incremental=False, all_links=False):
    """
    Input:
        target      - CrawlerTarget ORM object (type service or network)
        os_client   - unused; kept for signature compatibility with tests
        job         - optional CrawlJob ORM row
        db_session  - optional SQLAlchemy session when job is set
        incremental - bool. False re-verifies every URL except rows already
                      staged or marked index_failed; True resumes queued rows.
        all_links   - bool. Walk the whole link graph: unseen URLs only, no
                      depth, URL, or frontier cap, and links-only capture. The
                      row's existence is the base case, so a revisited URL
                      stops recursion.
    Output: None
    Details:
        Discovery only. Changed pages and their images land in SQLite as
        "fetched"; unchanged pages stay "indexed". The index task drains the
        staged rows. A slow or offline search backend cannot fail this stage,
        so URL collection keeps running.
    """
    nickname = target.nickname or target.network or str(target.id)
    tls_ok = bool(target.tls_verify)
    run_start = datetime.utcnow().isoformat()
    db_path = Config.CRAWLER_DB_PATH
    target_key = str(target.id)
    port = target.port or 80

    if target.target_type == "service":
        protocol = target.service or "http"
        route = target.route or "/"
        seed_url = f"{protocol}://{target.url}:{port}{route}"
    else:
        seed_url = target.network or ""

    if not seed_url:
        return

    if incremental and queued_urls(db_path, target_key) == 0:
        logger.info(
            "_http_crawl: target '%s' has an empty SQLite frontier",
            nickname,
        )
        return

    depth = target.crawl_depth if target.crawl_depth is not None else Config.CRAWLER_DEFAULT_DEPTH
    max_urls = Config.CRAWLER_MAX_URLS
    max_frontier = None
    if all_links:
        depth = -1
        max_urls = 0
        max_frontier = 0
        incremental = True
    crawl_kwargs = {"tls_verify": tls_ok, "max_depth": depth, "max_urls": max_urls,
                    "resume": incremental, "db_path": db_path,
                    "target_key": target_key, "links_only": all_links}
    if max_frontier is not None:
        crawl_kwargs["max_frontier"] = max_frontier
    pages = iter_discovered_pages(seed_url, **crawl_kwargs)

    pages_seen = 0
    last_progress = -1
    budget = max_urls if max_urls > 0 else 0
    while True:
        try:
            next(pages)
        except StopIteration:
            break

        pages_seen += 1
        if job is not None and db_session is not None and budget:
            pct = min(90, int(pages_seen / budget * 90))
            if pct != last_progress:
                job.progress = pct
                db_session.commit()
                last_progress = pct

    staged = row_count(db_path, target_key)
    if pages_seen == 0 and staged == 0:
        raise RuntimeError(
            f"iter_discovered_pages yielded no reachable URLs from seed {seed_url!r} — "
            "check network connectivity between the crawler and the target host "
            "(e.g. Docker cannot reach the target network)"
        )
    if pages_seen == 0:
        logger.info(
            "_http_crawl: no URLs need discovery for '%s'; %d row(s) already staged",
            nickname, staged,
        )

    leftover_n = queued_urls(db_path, target_key)
    logger.info(
        "_http_crawl: %d page(s) for target '%s'; %d URL(s) left queued; "
        "indexing is a separate stage",
        pages_seen, nickname, leftover_n,
    )

    index_pending.delay(
        target.id, run_start=run_start, incremental=incremental and not all_links,
        port=port, service_nickname=nickname,
    )


@huey.task(retries=3, retry_delay=30)
def index_pending(target_id, run_start=None, incremental=False,
                        port=80, service_nickname=None, batch_size=50):
    """
    Input:
        target_id        - int, CrawlerTarget primary key
        run_start        - ISO crawl start; unused, kept for signature
                           compatibility
        incremental      - bool; a full pass deletes index documents for URLs
                           recorded gone
        port             - int recorded on the document
        service_nickname - facet value; defaults to the target id
        batch_size       - rows claimed per transaction
    Output: dict - {"indexed": int, "failed": int, "state": "ok"|"unavailable"}
    Details:
        Reads rows in state "fetched" straight from SQLite, so no page is
        fetched twice. An unavailable backend at start returns "unavailable"
        and leaves the rows. Per-document failures are counted, retried by a
        later claim in the same pass, and never raise, so discovery stays
        decoupled from search health.
    """
    db_path = Config.CRAWLER_DB_PATH
    target_key = str(target_id)
    indexed = 0
    failed = 0

    try:
        backend = get_backend()
        backend.create_index()
    except Exception:
        logger.exception("index_pending: backend unavailable; rows left fetched")
        return {"indexed": 0, "failed": 0, "state": "unavailable"}

    conn = _crawler_connect(db_path)
    try:
        # A killed index pass leaves rows in "indexing". Put them back so the
        # next pass retries them instead of stranding the content.
        conn.execute(
            "UPDATE pages SET state='fetched'"
            " WHERE target_key=? AND state='indexing'",
            (target_key,),
        )
        conn.commit()
        while True:
            rows = claim_fetched(conn, target_key, batch_size)
            if not rows:
                break
            for url, _depth, title, text, content_type, page_url, fetched_at in rows:
                ok = True
                try:
                    backend.index_document(
                        url=url,
                        port=port,
                        title=title or url,
                        crawled_at=fetched_at or datetime.utcnow().isoformat(),
                        service_nickname=service_nickname or target_key,
                        content_type=content_type or "text/html",
                        text=text or title or url,
                        source_type="crawler",
                        page_url=page_url,
                        full_text=bool(text),
                    )
                    indexed += 1
                except Exception:
                    ok = False
                    failed += 1
                    logger.exception("index_pending: index write failed for %s", url)
                finish_index(conn, target_key, url, ok)
            conn.commit()
    finally:
        conn.close()

    if not incremental:
        # Drop only URLs this target proved gone. A cutoff on crawl time would
        # delete pages that were merely unchanged: they are not rewritten, so
        # their stored crawled_at still predates this run.
        try:
            gone = gone_urls(db_path, target_key)
            if gone:
                backend.delete_urls(service_nickname or target_key, gone)
        except Exception:
            logger.exception("index_pending: delete_urls failed")

    try:
        from flask_app.config import Config as _Cfg
        if _Cfg.LLM_API_BASE:
            from celery_worker.tasks.vectorize import vectorize_pending
            vectorize_pending.delay()
            if _Cfg.CAPTION_ENABLED:
                from celery_worker.tasks.caption import caption_pending
                caption_pending.delay()
    except Exception:
        logger.warning("index_pending: could not enqueue follow-up tasks", exc_info=True)

    logger.info("index_pending: indexed=%d failed=%d target=%s",
                indexed, failed, service_nickname or target_key)
    return {"indexed": indexed, "failed": failed, "state": "ok"}


index_pending.delay = enqueue(index_pending)


def _oai_fetch(base_url, endpoint, resumption_token=None):
    """
    Input:
        base_url         - str, OAI-PMH repository base URL
        endpoint         - str, OAI endpoint path (e.g. /oai2d)
        resumption_token - str|None, pagination token from previous response
    Output:
        tuple (records, next_token) where records = list[{url, title, text}]
        and next_token = str|None
    Details:
        Makes a direct HTTP GET to the OAI-PMH ListRecords endpoint.
        Parses Dublin Core (oai_dc) records with stdlib xml.etree.ElementTree.
        Returns the next resumption token when the repository paginates.
    """
    import xml.etree.ElementTree as ET
    import urllib.parse
    import requests as _req

    params = {"verb": "ListRecords"}
    if resumption_token:
        params["resumptionToken"] = resumption_token
    else:
        params["metadataPrefix"] = "oai_dc"

    url = base_url.rstrip("/") + endpoint
    try:
        resp = _req.get(url, params=params, timeout=30)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception:
        logger.warning("_oai_fetch failed for %s", url, exc_info=True)
        return [], None

    records = []
    for record in root.findall(".//oai:record", _OAI_NS):
        header = record.find("oai:header", _OAI_NS)
        metadata = record.find(".//oai_dc:dc", _OAI_NS)
        if header is None or metadata is None:
            continue
        identifier = (header.findtext("oai:identifier", default="", namespaces=_OAI_NS) or "").strip()
        title_el = metadata.find("dc:title", _OAI_NS)
        title = (title_el.text or "").strip() if title_el is not None else ""
        desc_el = metadata.find("dc:description", _OAI_NS)
        description = (desc_el.text or "").strip() if desc_el is not None else ""
        rec_url = f"{url}?verb=GetRecord&metadataPrefix=oai_dc&identifier={urllib.parse.quote(identifier)}"
        text = f"{title} {description}".strip() or identifier
        records.append({"url": rec_url, "title": title, "text": text})

    token_el = root.find(".//oai:resumptionToken", _OAI_NS)
    next_token = (token_el.text or "").strip() if token_el is not None else None

    return records, next_token or None


def _index_oai_doc(doc, nickname, os_client):
    """
    Input:
        doc       - dict with url/title/text keys (one OAI-PMH record)
        nickname  - str, service nickname for the document
        os_client - optional OpenSearch client
    Output: None
    Details:
        Indexes a single OAI-PMH record with source_type="oai-pmh". Shared by
        both the streaming real-fetch path and the _docs test-injection path so
        their behaviour stays identical.
    """
    get_backend().index_document(
        url=doc["url"],
        port=80,
        title=doc.get("title", ""),
        crawled_at=datetime.utcnow().isoformat(),
        service_nickname=nickname,
        content_type="text/xml",
        text=doc["text"],
        source_type="oai-pmh",
        client=os_client,
    )


def _harvest_oai_impl(target, os_client=None, _docs=None):
    """
    Input:
        target    - CrawlerTarget ORM object (type oai-pmh)
        os_client - optional OpenSearch client
        _docs     - injectable doc list for tests; None uses real OAI-PMH fetch
    Output: None
    Details:
        Fetches records via OAI-PMH ListRecords (oai_dc format).
        Indexes each record with source_type="oai-pmh".
        Indexes each resumption-token batch as it arrives.
        Does not buffer the whole repository in memory.
        The _docs test path is already a full list, so it indexes directly.
    """
    nickname = target.nickname or str(target.id)
    run_start = datetime.utcnow().isoformat()

    if _docs is not None:
        for doc in _docs:
            _index_oai_doc(doc, nickname, os_client)
    else:
        token = None
        while True:
            batch, token = _oai_fetch(target.url or "", target.endpoint or "/oai2d", token)
            for doc in batch:
                _index_oai_doc(doc, nickname, os_client)
            if not token:
                break

    get_backend().delete_stale(nickname, run_start, client=os_client)


def _feed_fetch(base_url, feed_path):
    """
    Input:
        base_url  - str, site base URL
        feed_path - str, feed path (e.g. /rss, /feed.atom)
    Output:
        list[{url, title, text}] - one entry per feed item
    Details:
        Fetches the RSS/Atom feed with stdlib urllib.request and parses with
        xml.etree.ElementTree. Handles both RSS 2.0 and Atom 1.0 formats.
    """
    import xml.etree.ElementTree as ET
    import urllib.request

    _ATOM = "http://www.w3.org/2005/Atom"
    feed_url = base_url.rstrip("/") + feed_path

    try:
        with urllib.request.urlopen(feed_url, timeout=15) as resp:
            content = resp.read()
        root = ET.fromstring(content)
    except Exception:
        logger.warning("_feed_fetch failed for %s", feed_url, exc_info=True)
        return []

    docs = []
    # RSS 2.0
    for item in root.findall(".//item"):
        link = (item.findtext("link") or "").strip()
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if link:
            docs.append({"url": link, "title": title, "text": f"{title} {desc}".strip() or link})

    # Atom 1.0
    for entry in root.findall(f"{{{_ATOM}}}entry"):
        link_el = entry.find(f"{{{_ATOM}}}link")
        link = (link_el.get("href", "") if link_el is not None else "").strip()
        title = (entry.findtext(f"{{{_ATOM}}}title") or "").strip()
        summary = (entry.findtext(f"{{{_ATOM}}}summary") or "").strip()
        content_el = entry.find(f"{{{_ATOM}}}content")
        body = (content_el.text or "").strip() if content_el is not None else ""
        text = f"{title} {summary} {body}".strip() or link
        if link:
            docs.append({"url": link, "title": title, "text": text})

    return docs


def _harvest_feeds_impl(target, os_client=None, _docs=None):
    """
    Input:
        target    - CrawlerTarget ORM object (type feed)
        os_client - optional OpenSearch client
        _docs     - injectable doc list for tests; None uses real feed fetch
    Output: None
    Details:
        Fetches RSS 2.0 or Atom 1.0 feed at {target.url}{target.feed_path}
        using stdlib urllib and indexes each entry with source_type="rss".
    """
    nickname = target.nickname or str(target.id)
    run_start = datetime.utcnow().isoformat()

    if _docs is not None:
        docs = _docs
    else:
        docs = _feed_fetch(target.url or "", target.feed_path or "/rss")

    for doc in docs:
        get_backend().index_document(
            url=doc["url"],
            port=80,
            title=doc.get("title", ""),
            crawled_at=datetime.utcnow().isoformat(),
            service_nickname=nickname,
            content_type="application/rss+xml",
            text=doc["text"],
            source_type="rss",
            client=os_client,
        )

    get_backend().delete_stale(nickname, run_start, client=os_client)


def _push_api_content_impl(target, os_client=None, _docs=None):
    """
    Input:
        target    - CrawlerTarget ORM object (type api-push)
        os_client - optional OpenSearch client
        _docs     - injectable doc list for tests; None uses real adapter fetch
    Output: None
    Details:
        Dynamically imports flask_app.adapters.{target.adapter} and calls
        its fetch(target) function. The adapter returns a list of
        {url, title, text} dicts. Each doc is indexed with source_type="api-push".
        Import errors and fetch failures are logged. The task does not fail
        because of a missing or broken adapter.
    """
    nickname = target.nickname or str(target.id)
    run_start = datetime.utcnow().isoformat()

    if _docs is not None:
        docs = _docs
    else:
        docs = []
        adapter_name = target.adapter or ""
        if adapter_name:
            try:
                import importlib
                mod = importlib.import_module(f"flask_app.adapters.{adapter_name}")
                docs = mod.fetch(target)
            except Exception:
                logger.exception(
                    "_push_api_content_impl: adapter '%s' failed for target %s",
                    adapter_name, target.nickname or target.id,
                )

    for doc in docs:
        get_backend().index_document(
            url=doc["url"],
            port=80,
            title=doc.get("title", ""),
            crawled_at=datetime.utcnow().isoformat(),
            service_nickname=nickname,
            content_type="application/json",
            text=doc["text"],
            source_type="api-push",
            client=os_client,
        )

    get_backend().delete_stale(nickname, run_start, client=os_client)


@huey.task(retries=3, retry_delay=30)
def _crawl_target_task(target_id, nutch_session=None, os_client=None):
    """
    Input:
        target_id      - int, CrawlerTarget primary key
        nutch_session  - injectable requests.Session for Nutch (tests only)
        os_client      - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id
    Details:
        Opens the Flask app context and runs _crawl_target_impl on the consumer.
    """
    app, db = _build_app_context()
    with app.app_context():
        return _crawl_target_impl(target_id, db.session, nutch_session, os_client)


def crawl_target(target_id, _db_session=None, _nutch_session=None, _os_client=None):
    """
    Input:
        target_id      - int, CrawlerTarget primary key
        _db_session    - injectable SQLAlchemy session (tests only)
        _nutch_session - injectable requests.Session for Nutch (tests only)
        _os_client     - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id
    Details:
        Creates a CrawlJob row, routes to the appropriate harvest function based
        on target_type, and updates the job status on completion.
        Test-injected kwargs run in-process; otherwise enqueues via Huey.
        delay = enqueue(task) keeps crawl_target.delay(...) still enqueues.
    """
    if _db_session is not None:
        return _crawl_target_impl(target_id, _db_session, _nutch_session, _os_client)
    return _crawl_target_task(target_id, _nutch_session, _os_client)


crawl_target.delay = enqueue(_crawl_target_task)


@huey.task(retries=3, retry_delay=30)
def _crawl_all_links_task(target_id, nutch_session=None, os_client=None):
    """
    Input:
        target_id - int, CrawlerTarget primary key
        nutch_session, os_client - injectable collaborators for tests
    Output: int - CrawlJob id
    Details:
        Opens the app context and walks every reachable URL from the seed.
    """
    app, db = _build_app_context()
    with app.app_context():
        return _crawl_target_impl(target_id, db.session, nutch_session, os_client,
                                  all_links=True)


def crawl_all_links(target_id, _db_session=None, _nutch_session=None,
                    _os_client=None):
    """
    Input:
        target_id - int, CrawlerTarget primary key
        _db_session, _nutch_session, _os_client - test injection
    Output: int - CrawlJob id
    Details:
        Enqueues a whole-site walk: no depth or URL cap, and a URL already in
        the frontier is never fetched again.
    """
    if _db_session is not None:
        return _crawl_target_impl(target_id, _db_session, _nutch_session,
                                  _os_client, all_links=True)
    return _crawl_all_links_task(target_id, _nutch_session, _os_client)


crawl_all_links.delay = enqueue(_crawl_all_links_task)


@huey.task(retries=3, retry_delay=30)
def _crawl_incremental_task(target_id, nutch_session=None, os_client=None):
    """
    Input:
        target_id      - int, CrawlerTarget primary key (must be service/network)
        nutch_session  - injectable requests.Session for Nutch (tests only)
        os_client      - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id
    Details:
        Opens the Flask app context and runs the incremental crawl on the
        consumer.
    """
    app, db = _build_app_context()
    with app.app_context():
        return _crawl_target_impl(target_id, db.session, nutch_session, os_client,
                                   incremental=True)


def crawl_incremental(target_id, _db_session=None, _nutch_session=None, _os_client=None):
    """
    Input:
        target_id      - int, CrawlerTarget primary key (must be service/network)
        _db_session    - injectable SQLAlchemy session (tests only)
        _nutch_session - injectable requests.Session for Nutch (tests only)
        _os_client     - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id
    Details:
        Resumes BFS discovery from the queued rows in data/crawler.sqlite
        instead of restarting at the seed URL, so each call reaches further
        into the target's link graph rather than re-walking the same pages.
        Does not call delete_stale — this run only touches a slice of the
        known pages, so anything not re-visited is not necessarily gone (use
        crawl_target/reindex_target for that "check for updates + removals"
        pass). A no-op (job succeeds immediately) when no rows are queued,
        meaning the target has been fully discovered.
        The legacy CrawlerTarget.frontier_state column is no longer written;
        SQLite is the only frontier.
        Test-injected kwargs run in-process; otherwise enqueues via Huey.
        delay = enqueue(task) keeps crawl_incremental.delay(...) still enqueues.
    """
    if _db_session is not None:
        return _crawl_target_impl(target_id, _db_session, _nutch_session, _os_client,
                                   incremental=True)
    return _crawl_incremental_task(target_id, _nutch_session, _os_client)


crawl_incremental.delay = enqueue(_crawl_incremental_task)


@huey.task()
def _crawl_all_task():
    """
    Input: None
    Output: list[str] - Huey Result IDs of dispatched crawl_target tasks
    Details:
        Opens the Flask app context and dispatches crawl_target.delay() for
        each CrawlerTarget row on the consumer.
    """
    from flask_app.models.crawler_target import CrawlerTarget

    app, db = _build_app_context()
    with app.app_context():
        targets = db.session.query(CrawlerTarget).all()
        results = []
        for target in targets:
            r = crawl_target.delay(target.id)
            results.append(r.id)
        return results


def crawl_all(_db_session=None):
    """
    Input:
        _db_session - injectable SQLAlchemy session (tests only)
    Output: list[str] - Huey Result IDs of dispatched crawl_target tasks
    Details:
        Queries all CrawlerTarget rows and dispatches crawl_target.delay() for each.
        Test-injected kwargs run in-process; otherwise enqueues via Huey.
        delay = enqueue(task) keeps crawl_all.delay() still enqueues.
    """
    if _db_session is not None:
        from flask_app.models.crawler_target import CrawlerTarget

        targets = _db_session.query(CrawlerTarget).all()
        results = []
        for target in targets:
            r = crawl_target.delay(target.id)
            results.append(r.id)
        return results
    return _crawl_all_task()


crawl_all.delay = enqueue(_crawl_all_task)


@huey.task()
def _scheduled_crawl_task(nickname, nutch_session=None, os_client=None):
    """
    Input:
        nickname       - str, the target's nickname (schedule key)
        nutch_session  - injectable requests.Session for Nutch (tests only)
        os_client      - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id, or None if no target found
    Details:
        Opens the Flask app context, looks up the target by nickname and calls
        _crawl_target_impl directly on the consumer (no second dispatch).
    """
    from flask_app.models.crawler_target import CrawlerTarget

    app, db = _build_app_context()
    with app.app_context():
        target = db.session.query(CrawlerTarget).filter_by(nickname=nickname).first()
        if target is None:
            logger.warning("scheduled_crawl: no target found for nickname '%s' — skipping", nickname)
            return None
        return _crawl_target_impl(target.id, db.session, nutch_session, os_client)


def scheduled_crawl(nickname, _db_session=None, _nutch_session=None, _os_client=None):
    """
    Input:
        nickname       - str, the target's nickname (schedule key)
        _db_session    - injectable SQLAlchemy session (tests only)
        _nutch_session - injectable requests.Session for Nutch (tests only)
        _os_client     - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id, or None if no target found
    Details:
        Scheduler entry point. Looks up the target by nickname and
        calls _crawl_target_impl directly (avoiding a second task dispatch).
        Test-injected kwargs run in-process; otherwise enqueues via Huey.
        delay = enqueue(task) keeps scheduled_crawl.delay(...) still enqueues.
    """
    if _db_session is not None:
        from flask_app.models.crawler_target import CrawlerTarget

        target = _db_session.query(CrawlerTarget).filter_by(nickname=nickname).first()
        if target is None:
            logger.warning("scheduled_crawl: no target found for nickname '%s' — skipping", nickname)
            return None
        return _crawl_target_impl(target.id, _db_session, _nutch_session, _os_client)
    return _scheduled_crawl_task(nickname, _nutch_session, _os_client)


scheduled_crawl.delay = enqueue(_scheduled_crawl_task)


if __name__ == "__main__":
    pass
