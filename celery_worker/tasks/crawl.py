"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Crawl and harvest Celery tasks.
    crawl_target dispatches to the correct harvest function based on target type.
    crawl_all iterates all targets and fans out to crawl_target.
    scheduled_crawl is the Celery Beat entry point (dispatches by nickname).
"""
# Imports
import json
from datetime import datetime

from celery.utils.log import get_task_logger
from celery_worker.app import celery
from flask_app.services.nutch import iter_discovered_pages
from flask_app.services.opensearch import index_document, delete_stale, create_index
from flask_app.config import Config
from celery_worker.tasks.utils import _build_app_context

# Globals
_INDEX_NAME = "shse_pages"
logger = get_task_logger(__name__)
_OAI_NS = {
    "oai":    "http://www.openarchives.org/OAI/2.0/",
    "dc":     "http://purl.org/dc/elements/1.1/",
    "oai_dc": "http://www.openarchives.org/OAI/2.0/oai_dc/",
}


def _crawl_target_impl(target_id, db_session, nutch_session=None, os_client=None,
                        incremental=False):
    """
    Input:
        target_id     - int, CrawlerTarget primary key
        db_session    - SQLAlchemy session
        nutch_session - optional requests.Session for Nutch (injectable for tests)
        os_client     - optional OpenSearch client (injectable for tests)
        incremental   - bool, see _nutch_crawl. Only valid for target_type in
                        ("service", "network") - raises otherwise.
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
        kind="crawl_incremental" if incremental else "crawl",
        status="started",
        started_at=datetime.utcnow(),
    )
    db_session.add(job)
    db_session.commit()
    logger.info("CrawlJob %s started — target_id=%s task_id=%s", job.id, target_id, job.task_id)

    # Ensure the index exists with the explicit keyword/knn_vector mapping before
    # any documents are written. Without this, OpenSearch auto-creates the index
    # with dynamic mapping on the first write, mapping service_nickname as text
    # instead of keyword, which breaks terms aggregations on every subsequent search.
    try:
        create_index(client=os_client)
    except Exception:
        logger.warning("CrawlJob %s: create_index failed — index may have wrong mapping", job.id, exc_info=True)

    try:
        if target.target_type in ("service", "network"):
            _nutch_crawl(target, nutch_session, os_client, job=job, db_session=db_session,
                         incremental=incremental)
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

    # Auto-trigger vectorization after a successful crawl when LLM is configured.
    # Runs as a separate Celery task so it doesn't block or fail the crawl status.
    try:
        from flask_app.config import Config
        if Config.LLM_API_BASE:
            from celery_worker.tasks.vectorize import vectorize_pending
            vectorize_pending.delay()
    except Exception:
        logger.warning("Failed to dispatch vectorize_pending after crawl job %s", job.id, exc_info=True)

    return job.id


def _nutch_crawl(target, nutch_session=None, os_client=None, job=None, db_session=None,
                  incremental=False):
    """
    Input:
        target        - CrawlerTarget ORM object (type service or network)
        nutch_session - unused; kept for signature compatibility with tests
        os_client     - optional OpenSearch client
        job           - optional CrawlJob ORM row; updated with progress %
        db_session    - optional SQLAlchemy session; required when job is set
                        or when incremental=True (frontier_state is persisted
                        onto target and needs a commit)
        incremental   - bool. False (default): restart BFS from the seed URL
                        (the "check for updates" path) and call delete_stale
                        at the end, since every reachable page was re-visited.
                        True: resume from target.frontier_state's leftover
                        queue instead of the seed (or start at the seed if no
                        frontier is saved yet), and skip delete_stale - this
                        run only touches a slice of the known pages, so
                        anything not re-visited is NOT necessarily gone.
    Output: None
    Details:
        BFS-crawls the target, discovers same-host pages up to max_depth,
        fetches each page's text, and indexes it to OpenSearch. Nutch is not
        used for URL discovery; iter_discovered_pages handles link extraction
        directly so no Nutch PARSE step is required.
        Both modes persist the leftover (discovered-but-unfetched) frontier
        onto target.frontier_state so a later incremental run can continue
        discovery from wherever this run's max_urls budget cut off.
        Progress is written to job.progress (0-90%) as pages are indexed;
        the final 100% is set by _crawl_target_impl on success.
    """
    nickname = target.nickname or target.network or str(target.id)
    tls_ok = bool(target.tls_verify)
    run_start = datetime.utcnow().isoformat()

    if target.target_type == "service":
        protocol = target.service or "http"
        port = target.port or 80
        route = target.route or "/"
        seed_url = f"{protocol}://{target.url}:{port}{route}"
    else:
        seed_url = target.network or ""

    if not seed_url:
        return

    resume_queue = None
    if incremental:
        if target.frontier_state is not None:
            resume_queue = [tuple(item) for item in json.loads(target.frontier_state)]
        if resume_queue == []:
            logger.info(
                "_nutch_crawl: target '%s' has an empty frontier — "
                "already fully discovered, nothing new to crawl", nickname,
            )
            return

    depth = target.crawl_depth if target.crawl_depth is not None else Config.NUTCH_DEFAULT_DEPTH
    # Streamed: each page is fetched once during discovery and yielded with its
    # text, so we neither fetch a page twice nor hold every page's text in
    # memory at once (the latter OOM-killed a 20k-URL crawl on this 3.6GiB host).
    pages = iter_discovered_pages(
        seed_url, tls_verify=tls_ok, max_depth=depth,
        max_urls=Config.NUTCH_MAX_URLS,
        resume_queue=resume_queue,
    )

    documents_indexed = 0
    pages_seen = 0
    last_progress = -1
    # The streamed crawl does not know the page total up front, so progress is
    # measured against this run's max_urls budget instead of len(pages).
    budget = max(1, Config.NUTCH_MAX_URLS)
    leftover_queue = []
    while True:
        try:
            url, title, page_text = next(pages)
        except StopIteration as stop:
            # A generator's return value arrives as StopIteration.value; here
            # that is the leftover (discovered-but-unfetched) frontier.
            leftover_queue = stop.value or []
            break

        pages_seen += 1
        if not page_text or page_text == url:
            logger.warning("_nutch_crawl: skipping %s — no text extracted", url)
        else:
            index_document(
                url=url,
                port=target.port or 80,
                title=title,
                crawled_at=datetime.utcnow().isoformat(),
                service_nickname=nickname,
                content_type="text/html",
                text=page_text,
                source_type="nutch",
                client=os_client,
            )
            documents_indexed += 1
        # Commit progress only when the integer percentage actually advances,
        # so a large crawl does ~90 DB writes instead of one per URL.
        if job is not None and db_session is not None:
            pct = min(90, int(pages_seen / budget * 90))
            if pct != last_progress:
                job.progress = pct
                db_session.commit()
                last_progress = pct

    if pages_seen == 0:
        raise RuntimeError(
            f"iter_discovered_pages yielded no reachable URLs from seed {seed_url!r} — "
            "check network connectivity between the crawler and the target host "
            "(e.g. Docker cannot reach the target network)"
        )
    if documents_indexed == 0:
        raise RuntimeError(
            f"_nutch_crawl indexed 0 documents from {pages_seen} discovered URL(s) "
            f"(seed {seed_url!r}) — all pages returned no extractable text"
        )
    logger.info(
        "_nutch_crawl: indexed %d document(s) from %d page(s) for target '%s'; "
        "%d URL(s) left in the frontier",
        documents_indexed, pages_seen, nickname, len(leftover_queue),
    )

    target.frontier_state = json.dumps(leftover_queue)
    if db_session is not None:
        db_session.commit()

    if not incremental:
        delete_stale(nickname, run_start, client=os_client)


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
    index_document(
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

    delete_stale(nickname, run_start, client=os_client)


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
        index_document(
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

    delete_stale(nickname, run_start, client=os_client)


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
        index_document(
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

    delete_stale(nickname, run_start, client=os_client)


@celery.task(autoretry_for=(Exception,), max_retries=3, default_retry_delay=30)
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
    """
    if _db_session is not None:
        return _crawl_target_impl(target_id, _db_session, _nutch_session, _os_client)
    app, db = _build_app_context()
    with app.app_context():
        return _crawl_target_impl(target_id, db.session, _nutch_session, _os_client)


@celery.task(autoretry_for=(Exception,), max_retries=3, default_retry_delay=30)
def crawl_incremental(target_id, _db_session=None, _nutch_session=None, _os_client=None):
    """
    Input:
        target_id      - int, CrawlerTarget primary key (must be service/network)
        _db_session    - injectable SQLAlchemy session (tests only)
        _nutch_session - injectable requests.Session for Nutch (tests only)
        _os_client     - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id
    Details:
        Resumes BFS discovery from target.frontier_state (the leftover queue
        from the last crawl/incremental run) instead of restarting at the
        seed URL, so each call reaches further into the target's link graph
        rather than re-walking the same pages. Does not call delete_stale —
        this run only touches a slice of the known pages, so anything not
        re-visited is not necessarily gone (use crawl_target/reindex_target
        for that "check for updates + removals" pass). A no-op (job succeeds
        immediately) once frontier_state is an empty list, meaning the target
        has been fully discovered.
    """
    if _db_session is not None:
        return _crawl_target_impl(target_id, _db_session, _nutch_session, _os_client,
                                   incremental=True)
    app, db = _build_app_context()
    with app.app_context():
        return _crawl_target_impl(target_id, db.session, _nutch_session, _os_client,
                                   incremental=True)


@celery.task
def crawl_all(_db_session=None):
    """
    Input:
        _db_session - injectable SQLAlchemy session (tests only)
    Output: list[str] - Celery AsyncResult IDs of dispatched crawl_target tasks
    Details:
        Queries all CrawlerTarget rows and dispatches crawl_target.delay() for each.
    """
    from flask_app.models.crawler_target import CrawlerTarget

    def _impl(db_session):
        targets = db_session.query(CrawlerTarget).all()
        results = []
        for target in targets:
            r = crawl_target.delay(target.id)
            results.append(r.id)
        return results

    if _db_session is not None:
        return _impl(_db_session)
    app, db = _build_app_context()
    with app.app_context():
        return _impl(db.session)


@celery.task
def scheduled_crawl(nickname, _db_session=None, _nutch_session=None, _os_client=None):
    """
    Input:
        nickname       - str, the target's nickname (used as Beat schedule key)
        _db_session    - injectable SQLAlchemy session (tests only)
        _nutch_session - injectable requests.Session for Nutch (tests only)
        _os_client     - injectable OpenSearch client (tests only)
    Output: int - CrawlJob id, or None if no target found
    Details:
        Celery Beat entry point. Looks up the target by nickname and
        calls _crawl_target_impl directly (avoiding a second task dispatch).
    """
    from flask_app.models.crawler_target import CrawlerTarget

    def _impl(db_session):
        target = db_session.query(CrawlerTarget).filter_by(nickname=nickname).first()
        if target is None:
            logger.warning("scheduled_crawl: no target found for nickname '%s' — skipping", nickname)
            return None
        return _crawl_target_impl(target.id, db_session, _nutch_session, _os_client)

    if _db_session is not None:
        return _impl(_db_session)
    app, db = _build_app_context()
    with app.app_context():
        return _impl(db.session)


if __name__ == "__main__":
    pass
