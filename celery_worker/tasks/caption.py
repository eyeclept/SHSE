"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Caption task. Writes a text description for every crawled image and stores
    it on the image document, so keyword search can find the image and screen
    readers get a label. The same pass refreshes the image vector.
"""
# Imports
import logging
import time
from datetime import datetime

import requests

from celery_worker.app import huey
from celery_worker.tasks.utils import _build_app_context, enqueue

# Globals
logger = logging.getLogger(__name__)
_RUN_BUDGET_S = 120
_MAX_CONSECUTIVE_FAILURES = 3
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_TIMEOUT = 15


@huey.task(retries=2, retry_delay=30)
def caption_pending(batch_size=20, llm_session=None, http_session=None):
    """
    Input:
        batch_size - image rows handled per SQLite query
        llm_session, http_session - optional requests sessions for tests
    Output:
        dict - {"captioned": int, "failed": int, "state": str}
    Details:
        Runs as its own Huey task after indexing so a slow vision model never
        holds discovery or indexing. Rows are picked from SQLite by state, so
        an interrupted pass resumes where it stopped.
    """
    app, _db = _build_app_context()
    with app.app_context():
        return _caption_pending_impl(batch_size, llm_session, http_session)


def _caption_pending_impl(batch_size=20, llm_session=None, http_session=None):
    """
    Input: batch_size, llm_session, http_session
    Output: dict - {"captioned": int, "failed": int, "state": str}
    Details:
        For each image row without a description: fetch the image, ask the
        vision model to describe it, embed it, and rewrite the document with
        the description as its text. A failure leaves described_at empty so a
        later pass retries.
    """
    from flask_app.config import Config
    from flask_app.services.crawler import _crawler_connect
    from flask_app.services.index_backend import get_backend
    from flask_app.services.llm import describe_image, get_image_embedding

    if not Config.CAPTION_ENABLED or not Config.LLM_API_BASE:
        return {"captioned": 0, "failed": 0, "state": "disabled"}

    backend = get_backend()
    http = http_session or requests
    conn = _crawler_connect(Config.CRAWLER_DB_PATH)
    captioned = 0
    failed = 0
    embedded = 0
    consecutive = 0
    deadline = time.monotonic() + _RUN_BUDGET_S
    try:
        while time.monotonic() < deadline:
            rows = conn.execute(
                "SELECT target_key, url, title, page_url, fetched_at"
                " FROM pages WHERE content_type='image/*'"
                " AND state='indexed' AND described_at IS NULL"
                " ORDER BY rowid ASC LIMIT ?",
                (batch_size,),
            ).fetchall()
            if not rows:
                break
            stop = False
            for target_key, url, title, page_url, fetched_at in rows:
                target = _target_for(target_key)
                nickname = (
                    (target.get("nickname") or target.get("network")
                     or target.get("url") or target_key)
                    if target else target_key
                )
                port = int(target.get("port") or 80) if target else 80
                tls = bool(target.get("tls_verify")) if target else True
                try:
                    resp = http.get(url, timeout=_TIMEOUT, verify=tls)
                    resp.raise_for_status()
                    mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if not mime.startswith("image/") or not resp.content \
                            or len(resp.content) > _MAX_IMAGE_BYTES:
                        raise ValueError(f"unusable image ({mime}, {len(resp.content)} bytes)")
                    description = describe_image(resp.content, mime, session=llm_session)
                    if not description:
                        raise ValueError("no description returned")
                    vector = get_image_embedding(resp.content, mime, session=llm_session)
                    if vector is not None:
                        embedded += 1
                    label = title or url
                    text = f"{label}. {description}" if description not in label else label
                    backend.index_document(
                        url=url,
                        port=port,
                        title=label,
                        crawled_at=fetched_at or datetime.utcnow().isoformat(),
                        service_nickname=nickname,
                        content_type="image/*",
                        text=text,
                        embeddings=vector,
                        source_type="crawler",
                        page_url=page_url,
                    )
                except Exception:
                    failed += 1
                    consecutive += 1
                    logger.warning("caption: image failed %s", url, exc_info=True)
                    if consecutive >= _MAX_CONSECUTIVE_FAILURES:
                        logger.warning(
                            "caption: stopping after %d consecutive failures; "
                            "the model is likely unavailable", consecutive)
                        break
                    continue
                consecutive = 0
                conn.execute(
                    "UPDATE pages SET description=?, described_at=?"
                    " WHERE target_key=? AND url=?",
                    (description, datetime.utcnow().isoformat(), target_key, url),
                )
                conn.commit()
                captioned += 1
            if consecutive >= _MAX_CONSECUTIVE_FAILURES or stop:
                break
    finally:
        conn.close()

    logger.info("caption: captioned=%d failed=%d", captioned, failed)
    from flask_app.services import llm_status
    llm_status.record("vision", captioned > 0,
                      f"{captioned} captioned, {failed} failed")
    if embedded:
        llm_status.record("embedding", True,
                          f"{embedded} image vectors in the caption pass")
    kinds = ["vision", "embedding"] if embedded else ["vision"]
    llm_status.record_concurrency(kinds, captioned > 0,
                                  "caption pass uses both when the vision model answers")
    return {"captioned": captioned, "failed": failed, "state": "ok"}


def _target_for(target_key):
    """
    Input: target_key - pages partition key (CrawlerTarget id)
    Output: dict of nickname/network/url/port/tls_verify, or None
    Details:
        The SQLite frontier carries no target metadata, so the row is read
        once per target from MariaDB through the app context.
    """
    from flask_app import db
    from flask_app.models.crawler_target import CrawlerTarget

    try:
        ident = int(target_key)
    except (TypeError, ValueError):
        return None
    target = db.session.get(CrawlerTarget, ident)
    if target is None:
        return None
    return {
        "nickname": target.nickname, "network": target.network,
        "url": target.url, "port": target.port, "tls_verify": target.tls_verify,
    }


caption_pending.delay = enqueue(caption_pending)
