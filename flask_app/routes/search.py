"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Search blueprint. Home page, BM25 and image search results, per-user
    history, and user settings.
"""
# Imports
import logging

from flask import Blueprint, render_template, request, session
from flask_login import current_user, login_required
from markupsafe import escape, Markup
from flask_app.services.index_backend import get_backend
from flask_app.services.search import preprocess_query, execute_bm25
from flask_app.services.inline import build_inline_card

# Globals
search_bp = Blueprint("search", __name__)
logger = logging.getLogger(__name__)


def get_client():
    """
    Input: None
    Output: index client for the configured search backend
    Details:
        Resolves Config.SEARCH_BACKEND on each call, so a backend swap is
        one config key. Request handlers and tests share this accessor.
    """
    return get_backend().get_client()


_PAGE_SIZE = 10
_MAX_PAGE = 100000 // _PAGE_SIZE   # OpenSearch max_result_window / page size
_INDEX_NAME = "shse_pages"
_HL_OPEN = '<strong class="shse-hit">'
_HL_CLOSE = "</strong>"
_IMAGE_MAX_BYTES = 5 * 1024 * 1024
_IMAGE_LOAD_ERROR = "Could not load or embed that image."


def _safe_highlight_frag(frag):
    """
    Input: frag - str highlight fragment from OpenSearch (may contain _HL_OPEN/_HL_CLOSE tags)
    Output: Markup - HTML-safe fragment with server-injected highlight tags preserved
    Details:
        Escapes all user-controlled text while keeping the server-set highlight
        tags intact so the template can render them with | safe. Split on the
        known open tag, escape each segment, restore the tag boundaries.
    """
    parts = frag.split(_HL_OPEN)
    out = [escape(parts[0])]
    for part in parts[1:]:
        inner, _, after = part.partition(_HL_CLOSE)
        out.append(Markup(_HL_OPEN) + escape(inner) + Markup(_HL_CLOSE) + escape(after))
    return Markup("").join(out)


# Functions
def _get_stats():
    """
    Input: None
    Output: dict with docs, services (count), service_names (list), last_crawl
    Details:
        Queries OpenSearch for index stats. Falls back to zeros on error.
        Redis caches the result with a short TTL. Tests skip the cache.
    """
    from flask_app.services.cache import cached_json, STATS_TTL

    def _compute():
        try:
            client = get_client()
            count_resp = client.count(index=_INDEX_NAME)
            doc_count = count_resp.get("count", 0)

            agg_resp = client.search(index=_INDEX_NAME, body={
                "size": 0,
                "aggs": {
                    "services": {"terms": {"field": "service_nickname", "size": 100}},
                },
            })
            buckets = agg_resp["aggregations"]["services"]["buckets"]
            service_names = [b["key"] for b in buckets]
            svc_count = len(service_names)

            last_resp = client.search(index=_INDEX_NAME, body={
                "size": 1, "sort": [{"crawled_at": "desc"}], "_source": ["crawled_at"],
            })
            hits = last_resp["hits"]["hits"]
            last_crawl = hits[0]["_source"].get("crawled_at", "")[:10] if hits else "never"
        except Exception:
            logger.warning("OpenSearch unavailable — returning zero stats", exc_info=True)
            doc_count = 0
            svc_count = 0
            service_names = []
            last_crawl = "unknown"

        return {
            "docs": doc_count,
            "services": svc_count,
            "service_names": service_names,
            "last_crawl": last_crawl,
        }

    return cached_json("shse:stats:home", STATS_TTL, _compute)


def _map_image_hits(hits):
    """
    Input: hits - list of OpenSearch hit dicts
    Output: list of result row dicts for results.html
    Details:
        Maps image documents to the result shape the template expects.
    """
    rows = []
    for h in hits:
        src = h.get("_source", {})
        url = src.get("url", "")
        text = src.get("text") or ""
        rows.append({
            "id": h["_id"],
            "title": text or url,
            "url": url,
            "page_url": src.get("page_url") or url,
            "service": src.get("service_nickname", ""),
            "service_label": src.get("service_nickname", ""),
            "port": src.get("port", 80),
            "crawled_at": (src.get("crawled_at") or "")[:10],
            "content_type": src.get("content_type", ""),
            "snippet_html": Markup(escape(text)),
            "chunks": 1,
            "vectorized": bool(src.get("vectorized", False)),
            "is_image": True,
        })
    return rows


def _render_image_results(q="", tab="images", result_rows=None, image_url=None,
                          image_error=None, tab_counts=None):
    """
    Input: q, tab, result_rows, image_url, image_error
    Output: rendered results.html for an image search
    Details:
        Supplies the same template keys as the BM25 path with empty
        keyword-search extras.
    """
    from flask_app.config import Config
    from flask_app.services.llm import is_llm_available

    result_rows = result_rows or []
    llm_available = is_llm_available() if bool(Config.LLM_API_BASE) else False
    total = len(result_rows)
    return render_template(
        "results.html",
        q=q,
        preprocessed_q=None,
        rewritten_q=None,
        raw=False,
        raw_param=None,
        tab=tab,
        results=result_rows,
        total=total,
        took_ms=0,
        page=1,
        page_count=1,
        tab_counts=tab_counts or {"all": 0, "images": total},
        related=[],
        vector_hits=[],
        keyword_chips=[],
        sources=[],
        ai_summary=None,
        show_bm25_warning=False,
        llm_available=llm_available,
        search_error=None,
        filter_services=[],
        sort="relevance",
        answer_card=None,
        ai_context=None,
        image_url=image_url,
        image_error=image_error,
    )


def _image_hits_from_embedding(embedding):
    """
    Input: embedding - list[float] query vector
    Output: list of image result row dicts
    Details:
        Runs vector_search restricted to image/* documents.
    """
    hits = get_backend().vector_search(
        embedding,
        k=_PAGE_SIZE,
        client=get_client(),
        content_type_prefix="image/",
    )
    return _map_image_hits(hits)


def _results_reverse_image(image_url):
    """
    Input: image_url - absolute URL of the query image
    Output: rendered results.html
    Details:
        Embeds the remote image and searches image documents. Does not
        run BM25 or write search history.
    """
    from flask_app.services.llm import get_image_embedding_from_url

    embedding = get_image_embedding_from_url(image_url)
    if embedding is None:
        return _render_image_results(
            image_url=image_url, image_error=_IMAGE_LOAD_ERROR,
        )
    try:
        rows = _image_hits_from_embedding(embedding)
    except Exception as exc:
        logger.exception("Image vector search failed: %s", exc)
        return _render_image_results(
            image_url=image_url, image_error=_IMAGE_LOAD_ERROR,
        )
    return _render_image_results(image_url=image_url, result_rows=rows)


def _results_image_upload():
    """
    Input: multipart file field named image
    Output: 400, 413, or rendered results.html
    Details:
        Embeds an uploaded image and searches image documents. Does not
        run BM25 or write search history.
    """
    from flask import abort
    from flask_app.services.llm import get_image_embedding

    f = request.files.get("image")
    if f is None or not f.filename:
        if (request.content_length or 0) > _IMAGE_MAX_BYTES:
            return ("Image too large.", 413)
        abort(400)
    raw = f.read()
    if len(raw) > _IMAGE_MAX_BYTES:
        return ("Image too large.", 413)
    mime = f.mimetype or ""
    if not mime.startswith("image/"):
        abort(400)
    embedding = get_image_embedding(raw, mime)
    if embedding is None:
        return _render_image_results(image_error=_IMAGE_LOAD_ERROR)
    try:
        rows = _image_hits_from_embedding(embedding)
    except Exception as exc:
        logger.exception("Image vector search failed: %s", exc)
        return _render_image_results(image_error=_IMAGE_LOAD_ERROR)
    return _render_image_results(result_rows=rows)


def _results_images_tab(q):
    """
    Input: q - text query
    Output: rendered results.html
    Details:
        Keyword search over image documents. Image text carries the alt text
        and the caption written by the description pass, so the tab needs no
        embedding call and stays responsive when the LLM gateway is down.
    """
    if not q:
        return _render_image_results(q=q, tab="images")
    backend = get_backend()
    client = get_client()
    try:
        hits = backend.bm25_search(
            q, k=_PAGE_SIZE, client=client, content_type="image/*",
        )
        all_total = backend.count_bm25(q, client=client)
        images_total = backend.count_bm25(q, client=client, content_type="image/*")
    except Exception as exc:
        logger.exception("Image tab keyword search failed: %s", exc)
        return _render_image_results(
            q=q, tab="images",
            image_error="Image search is unavailable.",
        )
    return _render_image_results(q=q, tab="images", result_rows=_map_image_hits(hits),
                                 tab_counts={"all": all_total, "images": images_total})


def _allowed_image_hosts():
    """
    Input: None
    Output: set of host[:port] strings the crawler knows about
    Details:
        The image proxy only fetches from hosts that appear in the crawler
        target table, so the endpoint cannot be used as an open SSRF relay.
    """
    from flask_app import db
    from flask_app.models.crawler_target import CrawlerTarget
    import urllib.parse

    hosts = set()
    try:
        for target in db.session.query(CrawlerTarget).all():
            for value in (target.url, target.network):
                if not value:
                    continue
                parsed = urllib.parse.urlparse(
                    value if "://" in value else f"http://{value}"
                )
                if parsed.hostname:
                    port = parsed.port or target.port
                    hosts.add(parsed.hostname.lower())
                    if port:
                        hosts.add(f"{parsed.hostname.lower()}:{port}")
    except Exception:
        logger.warning("image proxy: could not read targets", exc_info=True)
    return hosts


@search_bp.route("/img")
def image_proxy():
    """
    Input: u - absolute http(s) image URL (query parameter)
    Output: the image bytes with its content type, or 400/403/404/413
    Details:
        Pages are served over HTTPS while crawled hosts speak HTTP, so a direct
        hotlink is blocked as mixed content. This streams the image through the
        app without storing it; the browser caches it. Only hosts present in
        the crawler target table are allowed.
    """
    import urllib.parse
    import requests as _requests

    raw = (request.args.get("u") or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ("Bad image URL.", 400)
    host = parsed.hostname.lower()
    port = parsed.port
    allowed = _allowed_image_hosts()
    if host not in allowed and (f"{host}:{port}" if port else host) not in allowed:
        return ("Image host is not a crawl target.", 403)
    try:
        resp = _requests.get(raw, timeout=10, stream=True)
        resp.raise_for_status()
    except Exception:
        logger.warning("image proxy: fetch failed for %s", raw, exc_info=True)
        return ("Image unavailable.", 404)
    final = urllib.parse.urlparse(resp.url)
    if final.hostname and final.hostname.lower() not in allowed:
        resp.close()
        return ("Image host is not a crawl target.", 403)
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        resp.close()
        return ("Not an image.", 415)
    content = resp.content
    resp.close()
    if len(content) > 5 * 1024 * 1024:
        return ("Image too large.", 413)
    from flask import Response
    out = Response(content, mimetype=ctype)
    out.headers["Cache-Control"] = "public, max-age=86400"
    return out


@search_bp.route("/", methods=["GET"])
def home():
    """
    Input: None
    Output: rendered home.html with index stats
    Details:
        Landing page with search box and stat strip.
    """
    return render_template("home.html", stats=_get_stats())


@search_bp.route("/search", methods=["GET", "POST"])
def results():
    """
    Input: q, tab, page, raw, filter_service, sort, image_url; POST file field image
    Output: rendered results.html
    Details:
        GET with q and no image params runs BM25 as before.
        GET image_url and POST image run reverse-image vector search.
        tab=images with q runs text-to-image vector search.
        Semantic vector search and AI summary load later via HTMX.
        Saves the query to search_history when a logged-in user searches.
    """
    if request.method == "POST":
        return _results_image_upload()

    image_url = request.args.get("image_url", "").strip()
    if image_url:
        return _results_reverse_image(image_url)

    q = request.args.get("q", "").strip()
    tab = request.args.get("tab", "all")
    if tab == "images":
        return _results_images_tab(q)
    raw = request.args.get("raw", "") in ("1", "true")
    filter_services = request.args.getlist("filter_service") or None
    sort = request.args.get("sort", "relevance")
    if sort not in ("relevance", "date_desc", "date_asc"):
        sort = "relevance"
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (ValueError, TypeError):
        logger.warning("results: invalid page param %r — defaulting to 1", request.args.get("page"))
        page = 1
    page = min(page, _MAX_PAGE)   # clamp deep pagination to the result window

    from flask_app.config import Config
    from flask_app.services.llm import is_llm_available
    llm_available = is_llm_available() if bool(Config.LLM_API_BASE) else False

    if raw:
        # Bypass all optimizations; search exactly what the user typed
        search_q = q
        preprocessed_q = None
        rewritten_q = None
    else:
        preprocessed_q, search_q, rewritten_q = preprocess_query(q) if q else (q, q, None)

    result_rows = []
    total = 0
    took_ms = 0
    search_error = None
    sources = []
    page_count = 1
    show_bm25_warning = False

    answer_card, ai_context = build_inline_card(q) if q else (None, None)

    if q:
        try:
            # Build one OpenSearch client for the request and thread it into the
            # BM25 call so the whole request uses a single client (and so a
            # patched get_client controls the search path under test).
            client = get_client()
            took_ms, total, page_count, hits, sources = execute_bm25(
                search_q, page=page, page_size=_PAGE_SIZE,
                highlight_tags=(_HL_OPEN, _HL_CLOSE),
                filter_services=filter_services,
                sort=sort,
                client=client,
            )
            for h in hits:
                src = h.get("_source", {})
                hl = h.get("highlight", {})
                title_frags = hl.get("title", [])
                text_frags = hl.get("text", [src.get("text", "")[:200]])
                raw_frags = title_frags + text_frags if title_frags else text_frags
                snippet = Markup(" … ").join(
                    _safe_highlight_frag(f) for f in raw_frags
                )
                result_rows.append({
                    "id": h["_id"],
                    "title": src.get("title") or src.get("url", ""),
                    "url": src.get("url", ""),
                    "service": src.get("service_nickname", ""),
                    "service_label": src.get("service_nickname", ""),
                    "port": src.get("port", 80),
                    "crawled_at": (src.get("crawled_at") or "")[:10],
                    "content_type": src.get("content_type", ""),
                    "snippet_html": snippet,
                    "chunks": 1,
                    "vectorized": bool(src.get("vectorized", False)),
                })

        except Exception as _exc:
            logger.exception("BM25 search failed: %s", _exc)
            if getattr(current_user, "role", "") == "admin":
                search_error = str(_exc)
            else:
                search_error = "A search error occurred. Please try again or contact an administrator."

        # History is saved after the try/except so a failing search backend
        # does not prevent the query from being recorded.
        if current_user.is_authenticated:
            _save_history(q)

        # Semantic search runs asynchronously via HTMX (/api/semantic).
        # show_bm25_warning is only shown here if we can quickly determine
        # the LLM is not configured at all (no LLM_API_BASE set).
        show_bm25_warning = not bool(Config.LLM_API_BASE)

    return render_template(
        "results.html",
        q=q,
        preprocessed_q=preprocessed_q if preprocessed_q and preprocessed_q != q else None,
        rewritten_q=rewritten_q,
        raw=raw,
        raw_param="1" if raw else None,
        tab=tab,
        results=result_rows,
        total=total,
        took_ms=took_ms,
        page=page,
        page_count=page_count,
        # Only the "All" tab is live; the docs/web/code content-type tabs are
        # commented out in results.html until per-type classification exists, so
        # passing hardcoded zeros for them was dead/misleading. The template's
        # tab_counts.get(key, 0) supplies the 0 fallback if they are re-enabled.
        tab_counts={"all": total, "images": _images_total(search_q)},
        related=[],
        vector_hits=[],
        keyword_chips=[],
        sources=sources,
        ai_summary=None,
        show_bm25_warning=show_bm25_warning,
        llm_available=llm_available,
        search_error=search_error,
        filter_services=filter_services or [],
        sort=sort,
        answer_card=answer_card,
        ai_context=ai_context,
        image_url=None,
        image_error=None,
    )


def _images_total(query):
    """
    Input: query - preprocessed search string
    Output: int - image documents matching the query, 0 on backend failure
    Details:
        The tab strip must show the image count on the All tab as well, so this
        asks the backend for one filtered count.
    """
    if not query:
        return 0
    try:
        return get_backend().count_bm25(
            query, client=get_client(), content_type="image/*")
    except Exception:
        logger.warning("image count failed", exc_info=True)
        return 0


def _save_history(query):
    """
    Input: query str
    Output: None
    Details:
        Writes one SearchHistory row for the logged-in user. Swallows errors.
    """
    try:
        from flask_app import db
        from flask_app.models.search_history import SearchHistory
        row = SearchHistory(user_id=current_user.id, query=query)
        db.session.add(row)
        db.session.commit()
    except Exception:
        logger.warning("Failed to save search history", exc_info=True)


def _history_rows(q_filter):
    """
    Input:  q_filter - case-insensitive substring filter; empty string for no filter
    Output: list of {"q", "when", "results"} dicts for the current user,
            newest first, capped at 200 rows
    Details:
        The substring filter is pushed into the SQL WHERE clause via ilike.
        The filter escapes %, _, and backslash so they are literal characters.
        LIMIT 200 applies after the filter. This avoids dropping older matches
        that sit past an unfiltered 200-row cutoff.
    """
    from flask_app import db
    from flask_app.models.search_history import SearchHistory

    query = db.session.query(SearchHistory).filter_by(user_id=current_user.id)
    if q_filter:
        escaped = q_filter.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        query = query.filter(SearchHistory.query.ilike(f"%{escaped}%", escape="\\"))
    rows = query.order_by(SearchHistory.timestamp.desc()).limit(200).all()
    return [
        {"q": r.query, "when": str(r.timestamp)[:16] if r.timestamp else "—", "results": None}
        for r in rows
    ]


@search_bp.route("/history")
@login_required
def history():
    """
    Input: q (optional filter)
    Output: rendered history page
    Details:
        Returns search history for the current logged-in user, newest first.
        Unauthenticated users are redirected to login.
    """
    q_filter = request.args.get("q", "").strip()
    rows = _history_rows(q_filter)
    return render_template("history.html", history=rows, q=q_filter)


@search_bp.route("/history/clear", methods=["POST"])
@login_required
def history_clear():
    """
    Input: None
    Output: redirect to history page
    Details:
        Deletes all search history rows for the current user.
    """
    from flask import flash, redirect, url_for
    from flask_app import db
    from flask_app.models.search_history import SearchHistory

    db.session.query(SearchHistory).filter_by(user_id=current_user.id).delete()
    db.session.commit()
    flash("Search history cleared.", "success")
    return redirect(url_for("search.history"))


@search_bp.route("/history/_filter")
def history_filter():
    """
    Input: q (filter string) from an HTMX request
    Output: rendered history.html, or empty string if the user is not logged in
    """
    if not current_user.is_authenticated:
        return ""
    q_filter = request.args.get("q", "").strip()
    rows = _history_rows(q_filter)
    return render_template("history.html", history=rows, q=q_filter)


@search_bp.route("/settings", methods=["GET", "POST"])
def settings():
    """
    Input: theme and ai_summary_enabled (form POST)
    Output: rendered settings page
    Details:
        Saves theme and AI-summary preference in the Flask session.
        Also shows TOTP status, WebAuthn keys, and the global AI-summary gate.
    """
    from flask import flash

    if request.method == "POST":
        theme = request.form.get("theme", "light")
        if theme in ("light", "dark"):
            session["theme"] = theme
        if "ai_summary_enabled" in request.form:
            session["ai_summary_enabled"] = request.form.get("ai_summary_enabled") == "1"
        flash("Settings saved.", "success")

    # Read admin's global AI summary setting for conditional display
    ai_summary_globally_enabled = True
    try:
        from flask_app import db
        from flask_app.models.system_setting import SystemSetting
        row = db.session.get(SystemSetting, "llm.ai_summary_enabled")
        ai_summary_globally_enabled = row is None or row.value != "0"
    except Exception:
        logger.warning("settings: could not read system_setting", exc_info=True)

    # 2FA status for settings page
    totp_enabled = getattr(current_user, "totp_enabled", False) if current_user.is_authenticated else False
    webauthn_credentials = []
    if current_user.is_authenticated:
        try:
            from flask_app.models.webauthn_credential import WebAuthnCredential
            from flask_app import db
            webauthn_credentials = db.session.execute(
                db.select(WebAuthnCredential).filter_by(user_id=current_user.id)
            ).scalars().all()
        except Exception:
            logger.warning("settings: could not query webauthn_credentials", exc_info=True)

    return render_template(
        "settings.html",
        current_theme=session.get("theme", "light"),
        ai_summary_globally_enabled=ai_summary_globally_enabled,
        ai_summary_user_enabled=session.get("ai_summary_enabled", True),
        totp_enabled=totp_enabled,
        webauthn_credentials=webauthn_credentials,
    )


@search_bp.route("/settings/clear-history", methods=["POST"])
def settings_clear_history():
    """Alias that settings.html posts to."""
    return history_clear()


@search_bp.route("/settings/password", methods=["POST"])
@login_required
def settings_password():
    """
    Input: current_password, new_password, confirm_password (form POST)
    Output: 302 redirect on success; 400 with rendered settings page on error
    Details:
        Changes the current user's password. Requires current password to be correct.
    """
    from flask import flash, redirect, url_for, make_response
    from flask_app import db

    current_pw = request.form.get("current_password", "")
    new_pw = request.form.get("new_password", "")
    confirm_pw = request.form.get("confirm_password", "")

    if not current_user.check_password(current_pw):
        flash("Current password is incorrect.", "error")
        return make_response(
            render_template("settings.html", current_theme=session.get("theme", "light")), 400
        )
    if len(new_pw) < 8:
        flash("New password must be at least 8 characters.", "error")
        return make_response(
            render_template("settings.html", current_theme=session.get("theme", "light")), 400
        )
    if new_pw != confirm_pw:
        flash("New passwords do not match.", "error")
        return make_response(
            render_template("settings.html", current_theme=session.get("theme", "light")), 400
        )

    current_user.set_password(new_pw)
    db.session.commit()
    flash("Password changed successfully.", "success")
    return redirect(url_for("search.settings"))


if __name__ == "__main__":
    pass
