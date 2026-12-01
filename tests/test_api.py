"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Unit tests for flask_app/routes/api.py.
    All OpenSearch calls are mocked; no live services required.
"""
# Imports
import json
import os
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from flask_app import db

# Globals
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "templates")
_STATIC_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "static")


# Functions
@pytest.fixture
def api_app():
    """
    Input: None
    Output: Flask test app with api and auth blueprints registered
    Details:
        Uses SQLite in-memory. Includes auth_bp and login_manager so
        current_user is available in the admin-check route.
    """
    from flask_app.models.user import User                                    # noqa: F401
    from flask_app.models.search_history import SearchHistory                 # noqa: F401
    from flask_app.models.crawler_target import CrawlerTarget                 # noqa: F401
    from flask_app.models.crawl_job import CrawlJob                           # noqa: F401
    from flask_app.models.webauthn_credential import WebAuthnCredential       # noqa: F401
    from flask_app.models.password_reset_token import PasswordResetToken      # noqa: F401
    from flask_app.routes.api import api_bp
    from flask_app.routes.auth import auth_bp
    from flask_app.routes.search import search_bp
    from flask_app.routes.admin import admin_bp
    from flask_app import login_manager

    app = Flask(
        "test_api",
        template_folder=_TEMPLATE_DIR,
        static_folder=_STATIC_DIR,
    )
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///:memory:"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test"
    app.config["SSO_ENABLED"] = False
    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    app.register_blueprint(api_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(search_bp)
    app.register_blueprint(admin_bp, url_prefix="/admin")

    with app.app_context():
        db.create_all()
        yield app


@pytest.fixture
def client(api_app):
    return api_app.test_client()


def _fake_os_response(hits, total=None, took=5, agg_buckets=None):
    """
    Input: hits: list of hit dicts. total: override total count
    Output: dict shaped like an OpenSearch search response
    """
    if total is None:
        total = len(hits)
    return {
        "took": took,
        "hits": {
            "total": {"value": total, "relation": "eq"},
            "hits": hits,
        },
        "aggregations": {
            "by_service": {
                "buckets": agg_buckets or [],
            }
        },
    }


def test_search_empty_query_returns_empty(client):
    """
    Input: GET /api/search with no q param
    Output: 200 JSON with empty results list and total=0
    Details:
        The route must not call OpenSearch for a blank query.
    """
    r = client.get("/api/search")
    assert r.status_code == 200
    data = r.get_json()
    assert data["results"] == []
    assert data["total"] == 0
    assert data["q"] == ""


def test_search_returns_results(client):
    """
    Input: GET /api/search?q=animal with mocked OpenSearch
    Output: 200 JSON with correct result fields populated
    Details:
        The route maps OpenSearch hit fields to the documented
        response shape.
    """
    fake_hit = {
        "_id": "abc123",
        "_score": 1.8,
        "_source": {
            "title": "Animal",
            "url": "http://kiwix:8082/content/wikipedia/Animal",
            "service_nickname": "kiwix-wikipedia",
            "port": 8082,
            "crawled_at": "2026-04-25T10:00:00",
            "content_type": "text/html",
            "text": "Animals are multicellular eukaryotic organisms.",
            "vectorized": False,
        },
        "highlight": {"text": ["Animals are multicellular eukaryotic organisms."]},
    }
    os_resp = _fake_os_response(
        [fake_hit],
        agg_buckets=[{"key": "kiwix-wikipedia", "doc_count": 1}],
    )

    with patch("flask_app.routes.api.get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.search.return_value = os_resp
        mock_get_client.return_value = mock_client

        r = client.get("/api/search?q=animal")

    assert r.status_code == 200
    data = r.get_json()
    assert data["q"] == "animal"
    assert data["total"] == 1
    assert data["took_ms"] == 5
    assert len(data["results"]) == 1

    result = data["results"][0]
    assert result["id"] == "abc123"
    assert result["title"] == "Animal"
    assert result["url"] == "http://kiwix:8082/content/wikipedia/Animal"
    assert result["service"] == "kiwix-wikipedia"
    assert result["port"] == 8082
    assert result["vectorized"] is False
    assert "Animal" in result["snippet"]

    assert data["sources"] == [{"name": "kiwix-wikipedia", "n": 1}]


def test_search_pagination(client):
    """
    Input: GET /api/search?q=test&page=2
    Output: page=2 reflected in response; OpenSearch from= offset is correct
    Details:
        The route passes the correct from/size offsets to OpenSearch.
    """
    os_resp = _fake_os_response([], total=25)

    with patch("flask_app.routes.api.get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.search.return_value = os_resp
        mock_get_client.return_value = mock_client

        r = client.get("/api/search?q=test&page=2")

    assert r.status_code == 200
    data = r.get_json()
    assert data["page"] == 2
    assert data["page_count"] == 3  # ceil(25 / 10)

    call_body = mock_client.search.call_args.kwargs["body"]
    assert call_body["from"] == 10   # page 2, page_size 10
    assert call_body["size"] == 10


def test_search_invalid_page_defaults_to_1(client):
    """
    Input: GET /api/search?q=test&page=notanumber
    Output: 200 with page=1, no crash
    Details:
        The route catches ValueError from int() and sets page to 1.
    """
    os_resp = _fake_os_response([])

    with patch("flask_app.routes.api.get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.search.return_value = os_resp
        mock_get_client.return_value = mock_client

        r = client.get("/api/search?q=test&page=notanumber")

    assert r.status_code == 200
    assert r.get_json()["page"] == 1


def test_search_opensearch_unreachable_returns_empty(client):
    """
    Input: GET /api/search?q=test with OpenSearch raising an exception
    Output: 200 with empty results and total=0, no 500 error
    Details:
        The route returns empty results when OpenSearch connection fails.
    """
    with patch("flask_app.routes.api.get_client", side_effect=Exception("connection refused")):
        r = client.get("/api/search?q=test")

    assert r.status_code == 200
    data = r.get_json()
    assert data["results"] == []
    assert data["total"] == 0


def test_stats_returns_counts(client):
    """
    Input: GET /api/stats with mocked OpenSearch
    Output: 200 JSON with docs, services, and last_crawl fields
    """
    with patch("flask_app.routes.api.get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.count.return_value = {"count": 1402}
        mock_client.search.side_effect = [
            {"aggregations": {"svc": {"value": 6}}},
            {"hits": {"hits": [{"_source": {"crawled_at": "2026-04-25T10:00:00"}}]}},
        ]
        mock_get_client.return_value = mock_client

        r = client.get("/api/stats")

    assert r.status_code == 200
    data = r.get_json()
    assert data["docs"] == 1402
    assert data["services"] == 6
    assert data["last_crawl"] == "2026-04-25T10:00:00"


def test_highlight_stripped_of_html_tags(client):
    """
    Input: GET /api/search?q=animal. OpenSearch returns highlights with empty tags
    Output: snippet in JSON response contains plain text, not HTML markup
    Details:
        The API uses empty pre/post tags so highlights are plain text.
        No leftover angle-bracket tags leak into the snippet field.
    """
    fake_hit = {
        "_id": "xyz",
        "_score": 1.0,
        "_source": {
            "title": "Animal",
            "url": "http://host/animal",
            "service_nickname": "test",
            "port": 80,
            "crawled_at": "2026-04-25T00:00:00",
            "content_type": "text/html",
            "text": "Animals are diverse.",
            "vectorized": False,
        },
        "highlight": {"text": ["Animals are diverse."]},
    }
    os_resp = _fake_os_response([fake_hit])

    with patch("flask_app.routes.api.get_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.search.return_value = os_resp
        mock_get_client.return_value = mock_client

        r = client.get("/api/search?q=animal")

    snippet = r.get_json()["results"][0]["snippet"]
    assert "<" not in snippet
    assert ">" not in snippet


def test_search_returns_vector_hits_and_ai_summary(client):
    """
    Input: GET /api/search?q=animal. semantic_results returns data
    Output: vector_hits non-empty, ai_summary non-null
    Details:
        The response includes semantic results when the LLM API is available.
    """
    os_resp = _fake_os_response([])

    fake_vector_hits = [{"score": 0.95, "service": "kiwix", "url": "http://k/Animal",
                         "title": "Animal", "snippet": "Animals are..."}]
    fake_summary = {"html": "Animals are organisms.", "sources": ["kiwix"]}

    with patch("flask_app.routes.api.get_client") as mock_gc, \
         patch("flask_app.routes.api.semantic_results",
               return_value=(fake_vector_hits, fake_summary, False, [])):
        mock_gc.return_value = MagicMock(**{"search.return_value": os_resp})
        r = client.get("/api/search?q=animal")

    data = r.get_json()
    assert data["vector_hits"] == fake_vector_hits
    assert data["ai_summary"] == fake_summary
    assert data["show_bm25_warning"] is False


def test_search_shows_bm25_warning_when_llm_unavailable(client):
    """
    Input: GET /api/search?q=test. semantic_results returns warning flag
    Output: show_bm25_warning=True, vector_hits empty, ai_summary null
    """
    os_resp = _fake_os_response([])

    with patch("flask_app.routes.api.get_client") as mock_gc, \
         patch("flask_app.routes.api.semantic_results", return_value=([], None, True, [])):
        mock_gc.return_value = MagicMock(**{"search.return_value": os_resp})
        r = client.get("/api/search?q=test")

    data = r.get_json()
    assert data["show_bm25_warning"] is True
    assert data["vector_hits"] == []
    assert data["ai_summary"] is None


def test_search_runs_bm25_and_semantic_concurrently(client):
    """
    Input: GET /api/search?q=animal. BM25 and semantic_results each wait
           (bounded) for the other leg start signal before returning
    Output: 200, search_error is None, both fake legs return values present
    Details:
        Each fake leg records that it started, then blocks up to 2s for the
        other leg start signal. This only resolves quickly if both legs
        run at the same time. If search() ran them in sequence, the second
        leg would time out waiting for a start signal the first leg never sent.
        That timeout raises inside the _run_bm25 try/except (it also catches
        real OpenSearch failures). The route would then set search_error
        instead of 500. Assert search_error is None (neither wait timed out)
        rather than only status_code, so a sequential regression is caught.
    """
    import threading

    bm25_started = threading.Event()
    semantic_started = threading.Event()

    def fake_execute_bm25(*args, **kwargs):
        bm25_started.set()
        if not semantic_started.wait(timeout=2):
            raise AssertionError("semantic leg did not start concurrently with BM25")
        return 5, 0, 1, [], []

    def fake_semantic_results(q):
        semantic_started.set()
        if not bm25_started.wait(timeout=2):
            raise AssertionError("BM25 leg did not start concurrently with semantic")
        return [], None, False, []

    with patch("flask_app.routes.api.get_client") as mock_gc, \
         patch("flask_app.routes.api.execute_bm25", side_effect=fake_execute_bm25), \
         patch("flask_app.routes.api.semantic_results", side_effect=fake_semantic_results):
        mock_gc.return_value = MagicMock()
        r = client.get("/api/search?q=animal")

    assert r.status_code == 200
    data = r.get_json()
    assert data["search_error"] is None
    assert data["took_ms"] == 5


def test_semantic_summary_reads_admin_setting_via_cache(client):
    """
    Input: GET /api/semantic/summary?q=test with is_llm_available True
    Output: SystemSetting.get_cached_value called with "llm.ai_summary_enabled"
            instead of a raw db.session.get()
    Details:
        Regression guard for the Set 11 efficiency fix. semantic_summary()
        must use the same 30s-TTL cache _require_auth() already uses
        for api.enabled, not a MariaDB round trip per request.
    """
    from flask_app.models.system_setting import SystemSetting

    with patch("flask_app.services.llm.is_llm_available", return_value=True), \
         patch.object(SystemSetting, "get_cached_value", return_value="1") as mock_cached, \
         patch("flask_app.services.search.get_vector_hits_cached", return_value=([], True)), \
         patch("flask_app.services.search._build_ai_summary", return_value=None):
        r = client.get("/api/semantic/summary?q=test")

    assert r.status_code == 200
    mock_cached.assert_any_call("llm.ai_summary_enabled")


def test_admin_check_returns_200_for_admin(api_app, client):
    """
    Input: GET /api/admin-check as authenticated admin
    Output: 200
    """
    from flask_app.models.user import User
    with api_app.app_context():
        u = User(username="admincheck", role="admin")
        u.set_password("pass")
        from flask_app import db
        db.session.add(u)
        db.session.commit()

    client.post("/login", data={"username": "admincheck", "password": "pass"})
    r = client.get("/api/admin-check")
    assert r.status_code == 200


def test_admin_check_returns_403_for_user(api_app, client):
    """
    Input: GET /api/admin-check as authenticated non-admin
    Output: 403
    """
    from flask_app.models.user import User
    with api_app.app_context():
        u = User(username="regularcheck", role="user")
        u.set_password("pass")
        from flask_app import db
        db.session.add(u)
        db.session.commit()

    client.post("/login", data={"username": "regularcheck", "password": "pass"})
    r = client.get("/api/admin-check")
    assert r.status_code == 403


def test_admin_check_returns_403_for_anonymous(client):
    """
    Input: GET /api/admin-check without session
    Output: 403
    """
    r = client.get("/api/admin-check")
    assert r.status_code == 403


def test_cache_get_redis_failure_logs_warning():
    """
    Input:  Redis raises when _cache_get is called
    Output: logger.warning called with exc_info; function returns None
    Details:
        Regression for Epic 29. Redis cache failures must log with exc_info so
        the traceback is captured even though they are expected service failures.
    """
    import redis as redis_mod
    from unittest.mock import patch, MagicMock

    mock_redis = MagicMock()
    mock_redis.get.side_effect = redis_mod.RedisError("connection refused")

    with patch("flask_app.routes.api._redis", return_value=mock_redis), \
         patch("flask_app.routes.api.logger") as mock_logger:
        from flask_app.routes.api import _cache_get
        result = _cache_get("vector", "test query")

    assert result is None
    mock_logger.warning.assert_called_once()
    call_kwargs = mock_logger.warning.call_args[1]
    assert call_kwargs.get("exc_info") is True


def test_cache_set_redis_failure_logs_warning():
    """
    Input:  Redis raises when _cache_set is called
    Output: logger.warning called with exc_info; no exception propagated
    Details:
        Regression for Epic 29.
    """
    import redis as redis_mod
    from unittest.mock import patch, MagicMock

    mock_redis = MagicMock()
    mock_redis.setex.side_effect = redis_mod.RedisError("connection refused")

    with patch("flask_app.routes.api._redis", return_value=mock_redis), \
         patch("flask_app.routes.api.logger") as mock_logger:
        from flask_app.routes.api import _cache_set
        _cache_set("vector", "test query", "<html>cached</html>")

    mock_logger.warning.assert_called_once()
    call_kwargs = mock_logger.warning.call_args[1]
    assert call_kwargs.get("exc_info") is True


def test_semantic_vector_renders_image_and_titled_link(client):
    """
    Input: one image hit whose title is its URL, and one page hit with a title
    Output: the image renders through /img with caption linking to its page;
            the page hit shows its title, not the raw URL
    """
    hits = [
        {"score": 0.9, "service": "photos", "url": "http://svc/a.png",
         "title": "http://svc/a.png", "snippet": "a cat on a sofa",
         "content_type": "image/png", "page_url": "http://svc/page",
         "is_image": True},
        {"score": 0.8, "service": "wiki", "url": "http://svc/page",
         "title": "Eiffel Tower", "snippet": "iron lattice tower in Paris",
         "content_type": "text/html", "page_url": "", "is_image": False},
    ]
    with patch("flask_app.services.search.get_vector_hits", return_value=(hits, True)), \
         patch("flask_app.routes.api._cache_get", return_value=None), \
         patch("flask_app.routes.api._cache_set"):
        body = client.get("/api/semantic/vector?q=Eiffel").get_data(as_text=True)

    assert "/img?u=" in body
    assert 'href="http://svc/page"' in body
    assert "a cat on a sofa" in body
    assert ">Eiffel Tower<" in body
    assert ">http://svc/page<" not in body
