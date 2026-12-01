"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Reindex Huey tasks. Trigger a fresh crawl for one target or all targets.
    delete_stale() runs at the end of each crawl. It removes pages whose
    crawled_at timestamp is older than the run start (pages this crawl did
    not visit). The crawl does not wipe the index first. A missed page would
    be lost if the index were cleared first.

    The admin UI "Drop and recreate index" path (wipe_index + create_index)
    is the full-reset path when a clean index is required.
"""
# Imports
import logging

from celery_worker.app import huey
from celery_worker.tasks.harvest import _crawl_target_impl, crawl_target
from celery_worker.tasks.utils import _build_app_context, enqueue

# Globals
logger = logging.getLogger(__name__)


@huey.task()
def _reindex_target_task(target_id, nutch_session=None, os_client=None):
    """
    Input:
        target_id      - int, CrawlerTarget primary key
        nutch_session  - injectable requests.Session for Nutch (tests only)
        os_client      - injectable OpenSearch client (tests only)
    Output: int. CrawlJob id created by the crawl run
    Details:
        Opens the Flask app context and triggers a fresh crawl for the target
        on the consumer. delete_stale() removes pages
        this crawl did not visit (crawled_at older than run_start). Pages the
        crawler reaches are re-indexed with updated content and crawled_at.
        The index is not wiped first. A missed page would be lost if it were.
    """
    app, db = _build_app_context()
    with app.app_context():
        return _crawl_target_impl(target_id, db.session, nutch_session, os_client)


def reindex_target(target_id, _db_session=None, _os_client=None,
                   _nutch_session=None):
    """
    Input:
        target_id     - int, CrawlerTarget primary key
        _db_session   - injectable SQLAlchemy session (tests only)
        _os_client    - injectable OpenSearch client (tests only)
        _nutch_session - injectable requests.Session for Nutch (tests only)
    Output: int. CrawlJob id created by the crawl run
    Details:
        Triggers a fresh crawl for the target. delete_stale() removes pages
        this crawl did not visit (crawled_at older than run_start). Pages the
        crawler reaches are re-indexed with updated content and crawled_at.
        The index is not wiped first. A missed page would be lost if it were.
        Test-injected kwargs run in-process; otherwise enqueues via Huey.
        delay = enqueue(task) keeps reindex_target.delay(...) still enqueues.
    """
    if _db_session is not None:
        return _crawl_target_impl(target_id, _db_session, _nutch_session, _os_client)
    return _reindex_target_task(target_id, _nutch_session, _os_client)


reindex_target.delay = enqueue(_reindex_target_task)


@huey.task()
def _reindex_all_task():
    """
    Input: None
    Output: list[str]. Huey Result IDs of dispatched crawl_target tasks
    Details:
        Opens the Flask app context and dispatches crawl_target.delay() for
        every CrawlerTarget row on the consumer. Each crawl
        runs on its own and removes its own stale documents via delete_stale().
        The index is not wiped first. Use the admin Drop and recreate path
        when a full clean index is required.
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


def reindex_all(_db_session=None, _os_client=None):
    """
    Input:
        _db_session - injectable SQLAlchemy session (tests only)
        _os_client  - injectable OpenSearch client (tests only)
    Output: list[str]. Huey Result IDs of dispatched crawl_target tasks
    Details:
        Dispatches crawl_target.delay() for every CrawlerTarget row. Each crawl
        runs on its own and removes its own stale documents via delete_stale().
        The index is not wiped first. Use the admin Drop and recreate path
        when a full clean index is required.
        Test-injected kwargs run in-process; otherwise enqueues via Huey.
        delay = enqueue(task) keeps reindex_all.delay() still enqueues.
    """
    if _db_session is not None:
        from flask_app.models.crawler_target import CrawlerTarget

        targets = _db_session.query(CrawlerTarget).all()
        results = []
        for target in targets:
            r = crawl_target.delay(target.id)
            results.append(r.id)
        return results
    return _reindex_all_task()


reindex_all.delay = enqueue(_reindex_all_task)


if __name__ == "__main__":
    pass
