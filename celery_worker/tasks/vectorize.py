"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Vectorize task. Backfills embeddings for documents that were indexed
    without a vector (vectorized=false) because the LLM API was unavailable at
    index time.
"""
# Imports
import time
from datetime import datetime

import tiktoken
import logging
from celery_worker.app import huey
from celery_worker.tasks.utils import _build_app_context, enqueue

# Globals
_INDEX_NAME = "shse_pages"
_enc = tiktoken.get_encoding("cl100k_base")
_SAFE_EMBED_TOKENS = 1600
# Wall-clock cap per vectorize run. One Huey consumer also runs crawls, so a
# slow LLM gateway must not hold the worker for minutes. Leftover documents
# are picked up by the next crawl's vectorize pass.
_RUN_BUDGET_S = 120
_MAX_CONSECUTIVE_EMPTY_PAGES = 3
logger = logging.getLogger(__name__)


def _exceeds_safe_tokens(text):
    """
    Input:  text - str to check
    Output: bool, True when text tokenizes to more than _SAFE_EMBED_TOKENS
    Details:
        Shared token-count check used by both _embed_text (per-doc splitting
        decision) and _embed_page (page-level batch-vs-individual partition),
        so the two call sites agree on what counts as oversized.
    """
    return len(_enc.encode(text)) > _SAFE_EMBED_TOKENS


def _embed_text(text, llm_session):
    """
    Input:
        text       - str to embed
        llm_session - optional requests.Session (injectable for tests)
    Output:
        list[float] embedding or None if every attempt fails
    Details:
        Checks the token count with tiktoken before calling the LLM API.
        If the text exceeds _SAFE_EMBED_TOKENS, splits it into word-based
        sub-chunks that each fit under the limit, embeds each, and returns
        the element-wise mean. This handles existing index documents whose
        800-word chunks contain dense technical content (code, URLs, special
        characters) that tokenizes to more than nomic-embed-text's 2048-token
        architectural limit. Normal prose chunks pass through unchanged.
    """
    from flask_app.services.llm import get_embedding, get_embeddings_batch

    if not _exceeds_safe_tokens(text):
        return get_embedding(text, session=llm_session)

    tokens = _enc.encode(text)
    # Estimate safe word count per sub-chunk from the actual token density
    words = text.split()
    tokens_per_word = len(tokens) / max(1, len(words))
    words_per_sub = max(1, int(_SAFE_EMBED_TOKENS / tokens_per_word * 0.9))

    subs = []
    for i in range(0, len(words), words_per_sub):
        sub = " ".join(words[i : i + words_per_sub]).strip()
        if sub:
            subs.append(sub)
    if not subs:
        return None

    # Each sub-chunk already fits the token limit, so embed them all in one
    # batched request; fall back to per-chunk calls if the backend rejects it.
    vecs = get_embeddings_batch(subs, session=llm_session)
    if vecs is None:
        vecs = []
        for sub in subs:
            v = get_embedding(sub, session=llm_session)
            if v is not None:
                vecs.append(v)

    if not vecs:
        return None

    dim = len(vecs[0])
    return [sum(v[j] for v in vecs) / len(vecs) for j in range(dim)]


def _embed_page(hits, llm_session):
    """
    Input:
        hits        - list of OpenSearch hit dicts for one page, each with
                      an "_id" and "_source.text"
        llm_session - optional requests.Session for LLM API (injectable for tests)
    Output:
        dict {doc_id: embedding or None}, one entry per hit
    Details:
        Oversized docs (exceed _SAFE_EMBED_TOKENS) go through _embed_text
        individually, unchanged - that path already sub-chunks and batches
        internally. Normal-sized docs, the common case, are embedded together
        in a single get_embeddings_batch() call instead of one HTTP round trip
        per document, mirroring the same batching this loop already does on
        the OpenSearch write side (one client.bulk() per page instead of one
        update per doc). Falls back to per-doc get_embedding() for the
        normal-sized group if the batch request fails or returns a mismatched
        shape.
    """
    from flask_app.services.llm import get_embedding, get_embeddings_batch

    normal, oversized = [], []
    for hit in hits:
        doc_id = hit["_id"]
        text = hit.get("_source", {}).get("text", "")
        (oversized if _exceeds_safe_tokens(text) else normal).append((doc_id, text))

    embeddings = {doc_id: _embed_text(text, llm_session) for doc_id, text in oversized}

    if normal:
        vecs = get_embeddings_batch([text for _, text in normal], session=llm_session)
        if vecs is None:
            vecs = [get_embedding(text, session=llm_session) for _, text in normal]
        for (doc_id, _), vec in zip(normal, vecs):
            embeddings[doc_id] = vec

    return embeddings


def _vectorize_pending_impl(os_client=None, llm_session=None, page_size=100):
    """
    Input:
        os_client   - optional OpenSearch client (injectable for tests)
        llm_session - optional requests.Session for LLM API (injectable for tests)
        page_size   - documents per pagination page (default 100)
    Output:
        tuple (vectorized_count, attempted_count)
        vectorized_count - docs successfully embedded and updated
        attempted_count  - total docs found with vectorized=false
    Details:
        Streams unvectorized docs one page at a time using search_after cursor
        pagination and embeds each doc immediately, so no more than one page
        of docs is held in RAM at once. Updating a doc does not shift the
        cursor, so there is no skip bug and the two-phase collect-then-process
        approach is no longer needed.
        Docs where get_embedding() returns None are left unchanged (LLM API down).
        Callers use the tuple to distinguish success / partial / deferred outcomes.
    """
    from flask_app.services.index_backend import get_backend

    backend = get_backend()
    client = os_client or backend.get_client()

    # Stream pages and process immediately - search_after cursor means updating
    # a doc never shifts the offsets of unseen docs, so two-phase collection
    # is no longer needed and we avoid loading the full pending set into RAM.
    attempted_count = 0
    vectorized_count = 0
    empty_pages = 0
    search_after = None
    deadline = time.monotonic() + _RUN_BUDGET_S

    while True:
        if time.monotonic() > deadline:
            logger.info(
                "vectorize: run budget reached after %d document(s); "
                "the next pass continues", attempted_count,
            )
            break
        hits = backend.get_unvectorized(search_after=search_after, page_size=page_size, client=client)
        if not hits:
            break
        search_after = hits[-1]["sort"]

        # Embed every doc in the page in as few HTTP round trips as possible
        # (_embed_page batches the normal-sized docs into one call), then
        # write the whole page in one bulk request instead of one update
        # round-trip per document.
        attempted_count += len(hits)
        embeddings = _embed_page(hits, llm_session)
        pending = {hid: vec for hid, vec in embeddings.items() if vec is not None}
        if not pending:
            empty_pages += 1
            if empty_pages >= _MAX_CONSECUTIVE_EMPTY_PAGES:
                logger.warning(
                    "vectorize: stopping after %d pages with no embeddings; "
                    "the model is likely unavailable", empty_pages)
                break
            continue
        empty_pages = 0
        apply = getattr(backend, "apply_embeddings", None)
        if apply is not None:
            vectorized_count += apply(pending, client=client)
            continue

        bulk_body = []
        for doc_id, embedding in pending.items():
            bulk_body.append({"update": {"_index": _INDEX_NAME, "_id": doc_id}})
            bulk_body.append({"doc": {"embedding": embedding, "vectorized": True}})

        resp = client.bulk(body=bulk_body)
        items = resp.get("items", [])
        if resp.get("errors"):
            for item in items:
                status = item.get("update", {}).get("status", 0)
                if 200 <= status < 300:
                    vectorized_count += 1
                else:
                    logger.warning(
                        "vectorize: bulk update failed for doc %s — %s",
                        item.get("update", {}).get("_id"),
                        item.get("update", {}).get("error"),
                    )
        else:
            vectorized_count += len(bulk_body) // 2

    from flask_app.services import llm_status
    llm_status.record("embedding", vectorized_count > 0,
                      f"{vectorized_count}/{attempted_count} documents vectorized")
    llm_status.record_concurrency(["embedding"], False,
                                  "vectorize pass uses the embedding model only")
    return vectorized_count, attempted_count


@huey.task(retries=3, retry_delay=30)
def _vectorize_pending_task(os_client=None, llm_session=None, page_size=100):
    """
    Input:
        os_client    - injectable OpenSearch client (tests only)
        llm_session  - injectable requests.Session for LLM API (tests only)
        page_size    - injectable page size (tests only)
    Output: int - number of documents successfully vectorized
    Details:
        Opens the Flask app context and runs the vectorize work plus CrawlJob
        tracking on the consumer.
    """
    from flask_app.models.crawl_job import CrawlJob

    app, _db = _build_app_context()
    with app.app_context():
        # Run the work first, then record a CrawlJob only when there is something
        # to report. An empty no-op run (nothing pending) creates no row - those
        # otherwise flood the jobs list, since this task is dispatched after every
        # crawl and most runs find nothing to vectorize (BF-pending).
        started = datetime.utcnow()
        try:
            vectorized, attempted = _vectorize_pending_impl(
                os_client=os_client, llm_session=llm_session, page_size=page_size,
            )
        except Exception as exc:
            # Failures are always recorded so they surface in the jobs list.
            job = CrawlJob(kind="vectorize", status="failure", started_at=started,
                           finished_at=datetime.utcnow(), message=str(exc)[:500])
            _db.session.add(job)
            _db.session.commit()
            logger.exception("CrawlJob %s failure — kind=vectorize", job.id)
            raise

        if attempted == 0:
            logger.info("vectorize_pending: no documents pending — no job row created")
            return vectorized

        if vectorized == attempted:
            status, message = "success", f"Vectorized {vectorized} document(s)"
        elif vectorized == 0:
            status, message = "deferred", f"LLM API unavailable — {attempted} document(s) pending vectorization"
        else:
            status, message = "partial", f"Vectorized {vectorized}/{attempted} document(s); LLM unavailable for remainder"

        job = CrawlJob(kind="vectorize", status=status, started_at=started,
                       finished_at=datetime.utcnow(), message=message)
        _db.session.add(job)
        _db.session.commit()
        logger.info("CrawlJob %s %s — %s", job.id, job.status, job.message)
        return vectorized


def vectorize_pending(_os_client=None, _llm_session=None, _page_size=100, _db_session=None):
    """
    Input:
        _os_client   - injectable OpenSearch client (tests only)
        _llm_session - injectable requests.Session for LLM API (tests only)
        _page_size   - injectable page size (tests only)
        _db_session  - injectable SQLAlchemy session (tests only; skips CrawlJob tracking)
    Output: int - number of documents successfully vectorized
    Details:
        Runs _vectorize_pending_impl. When _db_session is set (tests), runs
        in-process and skips CrawlJob tracking. Otherwise enqueues via Huey;
        the consumer writes a CrawlJob(kind='vectorize') row
        after work, unless attempted_count is 0 (no pending docs, no row).
        delay = enqueue(task) keeps vectorize_pending.delay() still enqueues.
    """
    if _db_session is not None:
        vectorized, attempted = _vectorize_pending_impl(
            os_client=_os_client, llm_session=_llm_session, page_size=_page_size,
        )
        return vectorized
    return _vectorize_pending_task(_os_client, _llm_session, _page_size)


vectorize_pending.delay = enqueue(_vectorize_pending_task)


if __name__ == "__main__":
    pass
