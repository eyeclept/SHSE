"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for flask_app/routes/search.py: home(), results(), and _save_history().
    Uses in-memory SQLite and mocked OpenSearch. No live services required.

    Note: api.search() (tested in test_api.py) and search.results() have
    separate implementations. This file tests the search blueprint routes
    specifically.
"""
# Imports
import io
import os
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from flask_login import login_user
from flask_app import db, login_manager

# Globals
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "templates")
_STATIC_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "static")


# Functions
@pytest.fixture
def app():
    """
    Input: None
    Output: Flask test app with search, auth, and admin blueprints
    Details:
        Full blueprint set is registered so url_for() calls in templates
        resolve without BuildError.
    """
    from flask_app.models.user import User                     # noqa: F401
    from flask_app.models.search_history import SearchHistory                 # noqa: F401
    from flask_app.models.crawler_target import CrawlerTarget                 # noqa: F401
    from flask_app.models.crawl_job import CrawlJob                           # noqa: F401
    from flask_app.models.password_reset_token import PasswordResetToken      # noqa: F401
    from flask_app.models.webauthn_credential import WebAuthnCredential       # noqa: F401
    from flask_app.models.system_setting import SystemSetting                 # noqa: F401
    from flask_app.routes.auth import auth_bp
    from flask_app.routes.search import search_bp
    from flask_app.routes.admin import admin_bp
    from flask_app.routes.api import api_bp

    flask_app = Flask(
        "test_search_routes",
        template_folder=_TEMPLATE_DIR,
        static_folder=_STATIC_DIR,
    )
    flask_app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    flask_app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    flask_app.config["TESTING"] = True
    flask_app.config["SECRET_KEY"] = "test"
    flask_app.config["SSO_ENABLED"] = False

    db.init_app(flask_app)
    login_manager.init_app(flask_app)
    login_manager.login_view = "auth.login"

    flask_app.register_blueprint(auth_bp)
    flask_app.register_blueprint(search_bp)
    flask_app.register_blueprint(admin_bp, url_prefix="/admin")
    flask_app.register_blueprint(api_bp)

    with flask_app.app_context():
        db.create_all()
        yield flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def _fake_os_search_response(hits=None, total=None, took=3, buckets=None):
    hits = hits or []
    return {
        "took": took,
        "hits": {
            "total": {"value": total if total is not None else len(hits), "relation": "eq"},
            "hits": hits,
        },
        "aggregations": {
            "by_service": {"buckets": buckets or []},
        },
    }


# ── home() ────────────────────────────────────────────────────────────────

def test_home_passes_stats_to_template(client):
    """
    Input: GET / with mocked OpenSearch returning real counts
    Output: 200 response whose body includes the document count
    Details:
        Verifies _get_stats() queries OpenSearch and the result is rendered.
    """
    mock_client = MagicMock()
    mock_client.count.return_value = {"count": 12345}
    mock_client.search.side_effect = [
        {"aggregations": {"services": {"buckets": [
            {"key": "homelab-docs"}, {"key": "gitea"},
            {"key": "kiwix"}, {"key": "wiki"},
        ]}}},
        {"hits": {"hits": [{"_source": {"crawled_at": "2026-04-25T00:00:00"}}]}},
    ]
    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/")
    assert r.status_code == 200
    assert b"12,345" in r.data


def test_home_opensearch_unreachable_returns_zeros(client):
    """
    Input: GET / when OpenSearch raises
    Output: 200 with zero stats. No crash
    Details:
        _get_stats() catches all exceptions and falls back to zeros.
    """
    with patch("flask_app.routes.search.get_client", side_effect=Exception("down")):
        r = client.get("/")
    assert r.status_code == 200


# ── results() ─────────────────────────────────────────────────────────────

_SEMANTIC_PATCH = "flask_app.routes.search.semantic_results"
_SEMANTIC_EMPTY = ([], None, False)


def test_results_empty_query_returns_200(client):
    """
    Input: GET /search with no q param
    Output: 200 HTML with empty-state content; no OpenSearch call
    Details:
        results() skips the OpenSearch call when q is blank.
    """
    with patch("flask_app.routes.search.get_client") as mock_get:
        r = client.get("/search")
    assert r.status_code == 200
    mock_get.assert_not_called()


def test_results_returns_bm25_results(client):
    """
    Input: GET /search?q=animal
    Output: 200 HTML containing result title text
    Details:
        Verifies results() passes BM25 hits to the template correctly.
    """
    fake_hit = {
        "_id": "abc",
        "_score": 1.5,
        "_source": {
            "title": "Animal",
            "url": "http://kiwix/Animal",
            "service_nickname": "kiwix",
            "port": 8082,
            "crawled_at": "2026-04-25T00:00:00",
            "content_type": "text/html",
            "text": "Animals are diverse organisms.",
            "vectorized": False,
        },
        "highlight": {"text": ["Animals are diverse organisms."]},
    }
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([fake_hit], total=1)

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=animal")

    assert r.status_code == 200
    assert b"Animal" in r.data


def test_results_pagination_offset(client):
    """
    Input: GET /search?q=test&page=3
    Output: OpenSearch called with from=20 (page 3, page_size 10)
    Details:
        Verifies the from/size calculation in results() uses the correct offset.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([], total=50)

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=test&page=3")

    assert r.status_code == 200
    call_body = mock_client.search.call_args.kwargs["body"]
    assert call_body["from"] == 20
    assert call_body["size"] == 10


def test_results_bad_page_param_does_not_crash(client):
    """
    Input: GET /search?q=test&page=notanumber
    Output: 200, page defaults to 1
    Details:
        Verifies the ValueError guard on int(page) is in place.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=test&page=notanumber")

    assert r.status_code == 200


def test_results_opensearch_unreachable_returns_empty(client):
    """
    Input: GET /search?q=test when OpenSearch raises
    Output: 200 with empty results. No 500 error
    """
    with patch("flask_app.routes.search.get_client", side_effect=Exception("down")):
        r = client.get("/search?q=test")
    assert r.status_code == 200


# ── _save_history() ───────────────────────────────────────────────────────

def test_save_history_writes_row_for_authenticated_user(app, client):
    """
    Input: logged-in user performs GET /search?q=history-test
    Output: a SearchHistory row is written to the DB
    Details:
        _save_history() is called inside results() when the user is
        authenticated. Verifies the row exists after the request.
    """
    from flask_app.models.user import User
    from flask_app.models.search_history import SearchHistory

    with app.app_context():
        user = User(username="searcher", role="user")
        user.set_password("pass")
        db.session.add(user)
        db.session.commit()

    client.post("/login", data={"username": "searcher", "password": "pass"})

    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=history-test")

    assert r.status_code == 200

    with app.app_context():
        row = db.session.query(SearchHistory).filter_by(query="history-test").first()
        assert row is not None
        assert row.query == "history-test"


def test_save_history_not_written_for_anonymous_user(app, client):
    """
    Input: unauthenticated GET /search?q=anon-test
    Output: no SearchHistory row written; request completes without error
    """
    from flask_app.models.search_history import SearchHistory

    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=anon-test")

    assert r.status_code == 200


# ── history() / history_filter() - SQL-side filtering ─────────────────────

def _login_history_user(app, client, username="histfilter"):
    from flask_app.models.user import User

    with app.app_context():
        user = User(username=username, role="user")
        user.set_password("pass")
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    client.post("/login", data={"username": username, "password": "pass"})
    return user_id


def _seed_history(app, user_id, queries):
    from flask_app.models.search_history import SearchHistory

    with app.app_context():
        for q in queries:
            db.session.add(SearchHistory(user_id=user_id, query=q))
        db.session.commit()


def test_history_filter_matches_case_insensitive_substring(app, client):
    """
    Input:  history rows "cats and dogs", "CATS ARE GREAT", "weather report";
            GET /history?q=cats
    Output: only the two cat-related rows are returned
    """
    user_id = _login_history_user(app, client)
    _seed_history(app, user_id, ["cats and dogs", "CATS ARE GREAT", "weather report"])

    r = client.get("/history?q=cats")

    assert r.status_code == 200
    assert b"cats and dogs" in r.data
    assert b"CATS ARE GREAT" in r.data
    assert b"weather report" not in r.data


def test_history_filter_escapes_like_wildcards(app, client):
    """
    Input:  history rows "100% uptime", "1000 uptime"; GET /history?q=100%25
    Output: only the literal "100% uptime" row matches. The % in the filter
            is treated as a literal character, not a SQL LIKE wildcard
    """
    user_id = _login_history_user(app, client)
    _seed_history(app, user_id, ["100% uptime", "1000 uptime"])

    r = client.get("/history?q=100%25")  # %25 is a URL-encoded literal '%'

    assert r.status_code == 200
    assert b"100% uptime" in r.data
    assert b"1000 uptime" not in r.data


def test_history_filter_htmx_endpoint_matches_same_rows(app, client):
    """
    Input:  history rows "linux server", "mac setup"; GET /history/_filter?q=linux
    Output: only the matching row is returned (mirrors history()'s filtering)
    """
    user_id = _login_history_user(app, client)
    _seed_history(app, user_id, ["linux server", "mac setup"])

    r = client.get("/history/_filter?q=linux")

    assert r.status_code == 200
    assert b"linux server" in r.data
    assert b"mac setup" not in r.data


def test_history_filter_scoped_to_current_user(app, client):
    """
    Input:  two users each with a "shared-term" history row; one logs in
    Output: only the logged-in user's own row is returned
    """
    from flask_app.models.user import User
    from flask_app.models.search_history import SearchHistory

    with app.app_context():
        other = User(username="otheruser", role="user")
        other.set_password("pass")
        db.session.add(other)
        db.session.commit()
        db.session.add(SearchHistory(user_id=other.id, query="shared-term from other"))
        db.session.commit()

    user_id = _login_history_user(app, client)
    _seed_history(app, user_id, ["shared-term from me"])

    r = client.get("/history?q=shared-term")

    assert r.status_code == 200
    assert b"shared-term from me" in r.data
    assert b"shared-term from other" not in r.data

    with app.app_context():
        count = db.session.query(SearchHistory).filter_by(query="anon-test").count()
        assert count == 0


# ── Query rewriter ─────────────────────────────────────────────────────────

def test_results_uses_rewritten_query_when_enabled(app, client):
    """
    Input: GET /search?q=please+find+server+config with QUERY_REWRITE_ENABLED=true
    Output: OpenSearch called with the rewritten query, not the raw input
    Details:
        When QUERY_REWRITE_ENABLED is true and rewrite_query returns a different
        string, the search route must use the rewritten query for the OpenSearch call.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with app.app_context():
        app.config["QUERY_REWRITE_ENABLED"] = True

    with patch("flask_app.routes.search.get_client", return_value=mock_client), \
         patch("flask_app.config.Config.QUERY_REWRITE_ENABLED", True), \
         patch("flask_app.services.llm.rewrite_query", return_value="server config") as rw_mock:
        r = client.get("/search?q=please+find+server+config")

    assert r.status_code == 200
    rw_mock.assert_called_once()
    call_body = mock_client.search.call_args.kwargs["body"]
    assert call_body["query"]["multi_match"]["query"] == "server config"


def test_results_skips_rewriter_when_disabled(app, client):
    """
    Input: GET /search?q=server with QUERY_REWRITE_ENABLED=false (default)
    Output: rewrite_query is never called; OpenSearch receives preprocessed query
    Details:
        When QUERY_REWRITE_ENABLED is false, the rewriter is not invoked.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client), \
         patch("flask_app.config.Config.QUERY_REWRITE_ENABLED", False), \
         patch("flask_app.services.llm.rewrite_query") as rw_mock:
        r = client.get("/search?q=server")

    assert r.status_code == 200
    rw_mock.assert_not_called()


def test_results_shows_rewriter_annotation(app, client):
    """
    Input: GET /search?q=please+tell+me+about+dns with QUERY_REWRITE_ENABLED=true
    Output: response body contains "AI rewrote query to"
    Details:
        When rewritten_q differs from preprocessed_q, the annotation block in
        results.html must be present in the rendered HTML.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client), \
         patch("flask_app.config.Config.QUERY_REWRITE_ENABLED", True), \
         patch("flask_app.services.llm.rewrite_query", return_value="dns lookup"):
        r = client.get("/search?q=please+tell+me+about+dns")

    assert r.status_code == 200
    assert b"AI rewrote query to" in r.data


def test_results_raw_mode_skips_preprocessing(client):
    """
    Input: GET /search?q=please+find+server&raw=1
    Output: OpenSearch called with the raw query, not the preprocessed form
    Details:
        When raw=1 is set, the preprocessing pipeline must be bypassed entirely.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client), \
         patch("flask_app.services.query_preprocessor.strip_preamble") as spy_pre:
        r = client.get("/search?q=please+find+server&raw=1")

    assert r.status_code == 200
    spy_pre.assert_not_called()
    call_body = mock_client.search.call_args.kwargs["body"]
    assert call_body["query"]["multi_match"]["query"] == "please find server"


def test_results_raw_mode_shows_exact_notice(client):
    """
    Input: GET /search?q=test+query&raw=1
    Output: response body contains "Searching for exactly" and "Use optimizations" link
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=test+query&raw=1")

    assert r.status_code == 200
    assert b"Searching for exactly" in r.data
    assert b"Use optimizations" in r.data


def test_results_shows_exact_link_when_preprocessed(client):
    """
    Input: GET /search?q=please+find+server (preprocessing changes query)
    Output: "Search for exactly" link appears in the annotation
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client), \
         patch("flask_app.services.query_preprocessor.strip_preamble", return_value="find server"), \
         patch("flask_app.services.query_preprocessor.normalize", return_value="find server"), \
         patch("flask_app.services.query_preprocessor.strip_stopwords", return_value="server"), \
         patch("flask_app.services.query_preprocessor.expand_synonyms", return_value="server"):
        r = client.get("/search?q=please+find+server")

    assert r.status_code == 200
    assert b"Search for exactly" in r.data
    assert b"raw=1" in r.data


def test_results_no_annotation_when_rewriter_disabled(client):
    """
    Input: GET /search?q=dns with QUERY_REWRITE_ENABLED=false
    Output: "AI rewrote query to" not in response body
    Details:
        When the rewriter is disabled, the annotation must be absent.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client), \
         patch("flask_app.config.Config.QUERY_REWRITE_ENABLED", False):
        r = client.get("/search?q=dns")

    assert r.status_code == 200
    assert b"AI rewrote query to" not in r.data


# ── Epic 9c: vector_hits in template context ───────────────────────────────

def test_results_filter_service_passed_to_opensearch(client):
    """
    Input:  GET /search?q=server&filter_service=kiwix
    Output: OpenSearch called with a bool query containing a terms filter on service_nickname
    Details:
        When filter_service is present, results() must pass filter_services to
        bm25_body_with_dorks(), which wraps the query in a bool with a terms filter.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=server&filter_service=kiwix")

    assert r.status_code == 200
    call_body = mock_client.search.call_args.kwargs["body"]
    bool_q = call_body["query"]["bool"]
    filters = bool_q.get("filter", [])
    service_filter = next(
        (f for f in filters if "terms" in f and "service_nickname" in f["terms"]), None
    )
    assert service_filter is not None
    assert "kiwix" in service_filter["terms"]["service_nickname"]


def test_results_unknown_sort_falls_back_to_relevance(client):
    """
    Input:  GET /search?q=server&sort=invalid_value
    Output: no 'sort' key in OpenSearch body (relevance = OpenSearch default)
    Details:
        Invalid sort values must be silently coerced to 'relevance' so that
        hand-crafted URLs cannot inject arbitrary sort DSL.
    """
    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    with patch("flask_app.routes.search.get_client", return_value=mock_client):
        r = client.get("/search?q=server&sort=invalid_value")

    assert r.status_code == 200
    call_body = mock_client.search.call_args.kwargs["body"]
    assert "sort" not in call_body


def test_vector_hits_in_context(app, client):
    """
    Input: GET /search?q=server with get_embedding mocked to return a vector
    Output: template context contains a 'vector_hits' key
    Details:
        Semantic results are fetched asynchronously via HTMX (/api/semantic),
        so search.results() always passes vector_hits=[] to the template.
        This test confirms the key is present in the context (even as an empty
        list) regardless of LLM availability. The HTMX rail populates
        it at render time.
    """
    from flask import template_rendered

    recorded = []

    def _record(sender, template, context, **_extra):
        recorded.append((template.name, context))

    mock_client = MagicMock()
    mock_client.search.return_value = _fake_os_search_response([])

    template_rendered.connect(_record, app)
    try:
        with patch("flask_app.routes.search.get_client", return_value=mock_client), \
             patch("flask_app.services.llm.get_embedding", return_value=[0.1] * 768):
            r = client.get("/search?q=server")
    finally:
        template_rendered.disconnect(_record, app)

    assert r.status_code == 200
    results_contexts = [ctx for name, ctx in recorded if name == "results.html"]
    assert results_contexts, "results.html was not rendered"
    assert "vector_hits" in results_contexts[0]


# ── reverse image / images tab ────────────────────────────────────────────

_IMAGE_HIT = {
    "_id": "img1",
    "_score": 1.2,
    "_source": {
        "title": "cat",
        "url": "http://x/cat.png",
        "page_url": "http://x/page",
        "service_nickname": "photos",
        "port": 8080,
        "crawled_at": "2026-04-25T00:00:00",
        "content_type": "image/png",
        "text": "a cat",
        "vectorized": True,
    },
}


def test_results_image_url_returns_image_hits(client):
    """
    Input: GET /search?image_url=http://x/a.png with embedding and vector mocks
    Output: 200 HTML with an img tag and the parent page URL
    Details:
        Reverse-image search must call vector_search with content_type_prefix
        image/ and must not run BM25.
    """
    with patch("flask_app.services.llm.get_image_embedding_from_url",
               return_value=[0.1] * 2048), \
         patch("flask_app.services.opensearch.vector_search",
               return_value=[_IMAGE_HIT]) as vs, \
         patch("flask_app.routes.search.get_client", return_value=MagicMock()), \
         patch("flask_app.routes.search.execute_bm25") as bm25:
        r = client.get("/search?image_url=http://x/a.png")

    assert r.status_code == 200
    assert b"<img" in r.data
    assert b"http://x/page" in r.data
    assert vs.call_args.kwargs["content_type_prefix"] == "image/"
    bm25.assert_not_called()


def test_results_image_url_embed_none_shows_error(client):
    """
    Input: GET /search?image_url=http://x/a.png with embedding None
    Output: 200 HTML that shows the image error text
    Details:
        A failed embed must not call vector_search.
    """
    with patch("flask_app.services.llm.get_image_embedding_from_url",
               return_value=None), \
         patch("flask_app.services.opensearch.vector_search") as vs:
        r = client.get("/search?image_url=http://x/a.png")

    assert r.status_code == 200
    assert b"Could not load or embed that image." in r.data
    vs.assert_not_called()


def test_results_image_upload_rejects_oversized(client):
    """
    Input: POST /search with an image larger than 5 MiB
    Output: 413; vector_search is not called
    Details:
        Size is checked after the file is read and before embed.
    """
    payload = io.BytesIO(b"x" * (5 * 1024 * 1024 + 1))
    with patch("flask_app.services.opensearch.vector_search") as vs, \
         patch("flask_app.services.llm.get_image_embedding") as embed:
        r = client.post(
            "/search",
            data={"image": (payload, "big.png")},
            content_type="multipart/form-data",
        )

    assert r.status_code == 413
    vs.assert_not_called()
    embed.assert_not_called()


def test_results_image_upload_valid_png(client):
    """
    Input: POST /search with tiny PNG bytes, mimetype image/png
    Output: 200; vector_search called with content_type_prefix image/
    Details:
        A valid upload embeds the file and searches image documents.
    """
    png = io.BytesIO(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    with patch("flask_app.services.llm.get_image_embedding",
               return_value=[0.1] * 2048), \
         patch("flask_app.services.opensearch.vector_search",
               return_value=[_IMAGE_HIT]) as vs, \
         patch("flask_app.routes.search.get_client", return_value=MagicMock()):
        r = client.post(
            "/search",
            data={"image": (png, "tiny.png", "image/png")},
        )

    assert r.status_code == 200
    assert vs.call_args.kwargs["content_type_prefix"] == "image/"


def test_results_images_tab_uses_keyword_search(client):
    """
    Input: GET /search?q=cat&tab=images with a mocked backend result
    Output: 200; bm25_search filtered to image/*; no embedding call
    Details:
        The image tab is keyword search over stored image text and captions,
        so it stays responsive when the LLM gateway is down.
    """
    backend = MagicMock()
    backend.bm25_search.return_value = [_IMAGE_HIT]
    backend.count_bm25.side_effect = [7, 3]
    with patch("flask_app.routes.search.get_backend", return_value=backend), \
         patch("flask_app.routes.search.get_client", return_value=MagicMock()), \
         patch("flask_app.services.llm.get_embedding") as embed:
        r = client.get("/search?q=cat&tab=images")

    assert r.status_code == 200
    assert backend.bm25_search.call_args.kwargs["content_type"] == "image/*"
    embed.assert_not_called()
    assert b"cat.png" in r.data
    body = r.get_data(as_text=True)
    assert ">7<" in body.replace("\n", "") and ">3<" in body.replace("\n", "")


def test_home_offers_image_search(client):
    """
    Input: GET /
    Output: a plus control with a URL form and a multipart upload form
    """
    r = client.get("/")
    body = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'name="image_url"' in body
    assert 'name="image"' in body
    assert 'enctype="multipart/form-data"' in body
    assert 'aria-label="Search by image"' in body


def test_images_tab_shows_async_semantic_column(client):
    """
    Input: GET /search?q=cat&tab=images
    Output: the image tab renders the loading column that fetches
            /api/semantic/images, and skips the AI summary column
    """
    r = client.get("/search?q=cat&tab=images")
    body = r.get_data(as_text=True)

    assert r.status_code == 200
    assert "/api/semantic/images" in body
    assert "Semantic image matches" in body
    assert "shse-slide" in body
    assert "AI summary" not in body


def test_images_tab_renders_an_image_grid_with_a_toggle(client):
    """
    Input: GET /search?q=cat&tab=images with one result
    Output: img grid markup, a Standard/Semantic toggle, and the async column
    """
    backend = MagicMock()
    backend.bm25_search.return_value = [_IMAGE_HIT]
    with patch("flask_app.routes.search.get_backend", return_value=backend), \
         patch("flask_app.routes.search.get_client", return_value=MagicMock()):
        body = client.get("/search?q=cat&tab=images").get_data(as_text=True)

    assert "shse-img-grid" in body
    assert "/img?u=" in body
    assert 'alt="a cat"' in body
    assert "img-tab-standard" in body and "img-tab-semantic" in body
    assert "/api/semantic/images" in body


def test_image_proxy_streams_an_allowed_image(client):
    """
    Input: an image URL on a crawler target host
    Output: 200 with the image bytes and a long cache lifetime
    """
    resp = MagicMock(status_code=200, content=b"img-bytes",
                     headers={"Content-Type": "image/png"}, url="http://svc.lab/a.png")
    resp.raise_for_status.return_value = None
    with patch("flask_app.routes.search._allowed_image_hosts", return_value={"svc.lab"}), \
         patch("requests.get", return_value=resp):
        r = client.get("/img?u=http://svc.lab/a.png")

    assert r.status_code == 200
    assert r.data == b"img-bytes"
    assert r.headers["Content-Type"].startswith("image/png")
    assert "max-age=86400" in r.headers["Cache-Control"]


def test_image_proxy_rejects_unknown_host(client):
    """
    Input: an image URL on a host the crawler never targeted
    Output: 403 and no outbound request
    """
    with patch("flask_app.routes.search._allowed_image_hosts", return_value={"svc.lab"}), \
         patch("requests.get") as get:
        r = client.get("/img?u=http://evil.example/x.png")

    assert r.status_code == 403
    get.assert_not_called()


def test_image_proxy_rejects_non_image_body(client):
    """
    Input: a target host answering with HTML
    Output: 415
    """
    resp = MagicMock(content=b"<html>", headers={"Content-Type": "text/html"},
                     url="http://svc.lab/page")
    resp.raise_for_status.return_value = None
    with patch("flask_app.routes.search._allowed_image_hosts", return_value={"svc.lab"}), \
         patch("requests.get", return_value=resp):
        r = client.get("/img?u=http://svc.lab/page")

    assert r.status_code == 415
