"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Reindex Celery tasks. Trigger a fresh crawl for one target or all targets.
    delete_stale() runs at the end of each crawl. It removes pages whose
    crawled_at timestamp is older than the run start (pages this crawl did
    not visit). The crawl does not wipe the index first. A missed page would
    be lost if the index were cleared first.

    The admin UI "Drop and recreate index" path (wipe_index + create_index)
    is the full-reset path when a clean index is required.
"""
# Imports
from celery.utils.log import get_task_logger
from celery_worker.app import celery
from celery_worker.tasks.crawl import _crawl_target_impl, crawl_target
from celery_worker.tasks.utils import _build_app_context

# Globals
logger = get_task_logger(__name__)


@celery.task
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
    """
    def _impl(db_session):
        return _crawl_target_impl(target_id, db_session, _nutch_session, _os_client)

    if _db_session is not None:
        return _impl(_db_session)
    app, db = _build_app_context()
    with app.app_context():
        return _impl(db.session)


@celery.task
def reindex_all(_db_session=None, _os_client=None):
    """
    Input:
        _db_session - injectable SQLAlchemy session (tests only)
        _os_client  - injectable OpenSearch client (tests only)
    Output: list[str]. Celery AsyncResult IDs of dispatched crawl_target tasks
    Details:
        Dispatches crawl_target.delay() for every CrawlerTarget row. Each crawl
        runs on its own and removes its own stale documents via delete_stale().
        The index is not wiped first. Use the admin Drop and recreate path
        when a full clean index is required.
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


if __name__ == "__main__":
    pass
