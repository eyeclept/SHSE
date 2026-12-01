"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for Epic 10 (Search UI): search route, AI summary async endpoint,
    history page, login page, and registration page.
    Uses in-memory SQLite and mocked OpenSearch/LLM. No live services required.
"""
# Imports
import os
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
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
    Output: Flask test app with all blueprints and SQLite
    """
    from flask_app.models.user import User                                    # noqa: F401
    from flask_app.models.search_history import SearchHistory                 # noqa: F401
    from flask_app.models.crawler_target import CrawlerTarget                 # noqa: F401
    from flask_app.models.crawl_job import CrawlJob                           # noqa: F401
    from flask_app.models.webauthn_credential import WebAuthnCredential       # noqa: F401
    from flask_app.models.password_reset_token import PasswordResetToken      # noqa: F401
    from flask_app.models.api_token import ApiToken                           # noqa: F401
    from flask_app.routes.auth import auth_bp
    from flask_app.routes.search import search_bp
    from flask_app.routes.admin import admin_bp
    from flask_app.routes.api import api_bp

    flask_app = Flask("test_search_ui", template_folder=_TEMPLATE_DIR,
                      static_folder=_STATIC_DIR)
    flask_app.config.update({
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "TESTING": True,
        "SECRET_KEY": "test",
        "SSO_ENABLED": False,
    })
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


def _empty_os():
    """Returns a mocked OpenSearch that returns zero results."""
    mc = MagicMock()
    mc.search.return_value = {
        "took": 1,
        "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
        "aggregations": {"by_service": {"buckets": []}},
    }
    mc.count.return_value = {"count": 0}
    return mc


# ── Search routes ─────────────────────────────────────────────────────────

# ── AI summary card ───────────────────────────────────────────────────────

def test_ai_summary_card_hidden_when_llm_unreachable(client):
    """
    Input: GET /api/semantic/summary?q=test when embedding model is down
    Output: 200 HTML fragment with no AI summary card (empty string)
    Details:
        Patches get_vector_hits to return ([], False). Embedding is unavailable.
        With no vector hits, _build_ai_summary returns None, so no card is rendered.
    """
    with patch("flask_app.services.search.get_vector_hits", return_value=([], False)), \
         patch("flask_app.services.search._build_ai_summary", return_value=None), \
         patch("flask_app.routes.api._cache_get", return_value=None), \
         patch("flask_app.routes.api._cache_set"):
        r = client.get("/api/semantic/summary?q=test")
    assert r.status_code == 200
    assert b"AI summary" not in r.data


def test_ai_summary_card_shown_when_llm_available(client):
    """
    Input: GET /api/semantic/summary?q=animal with embedding and summary available
    Output: 200 HTML fragment containing 'AI summary'
    """
    from markupsafe import Markup
    fake_summary = {"html": Markup("Animals are diverse organisms."), "sources": ["kiwix"]}
    fake_hits = [{"score": 0.9, "service": "kiwix", "url": "http://k/A",
                  "title": "A", "snippet": "text", "context": "text content"}]

    with patch("flask_app.services.llm.is_llm_available", return_value=True), \
         patch("flask_app.services.search.get_vector_hits", return_value=(fake_hits, True)), \
         patch("flask_app.services.search._build_ai_summary", return_value=fake_summary), \
         patch("flask_app.routes.api._cache_get", return_value=None), \
         patch("flask_app.routes.api._cache_set"):
        r = client.get("/api/semantic/summary?q=animal")
    assert r.status_code == 200
    assert b"AI summary" in r.data


# ── Search history ────────────────────────────────────────────────────────

def test_history_page_lists_user_queries(app, client):
    """
    Input: GET /history after a logged-in user has searched
    Output: 200 HTML containing the past query
    """
    from flask_app.models.user import User
    from flask_app.models.search_history import SearchHistory

    with app.app_context():
        u = User(username="histviewer", role="user")
        u.set_password("pass")
        db.session.add(u)
        db.session.commit()
        db.session.add(SearchHistory(user_id=u.id, query="my-past-query"))
        db.session.commit()

    client.post("/login", data={"username": "histviewer", "password": "pass"})
    r = client.get("/history")
    assert r.status_code == 200
    assert b"my-past-query" in r.data


def test_history_page_requires_login(client):
    """
    Input: GET /history without a session
    Output: redirect to login (302)
    """
    r = client.get("/history")
    assert r.status_code == 302
    assert "/login" in r.headers["Location"]


# ── Auth pages ────────────────────────────────────────────────────────────

def test_login_page_renders(app, client):
    """
    Input: GET /login
    Output: 200 HTML with 'Sign in' text
    """
    # Seed a user so /login renders the form instead of sending the request to /setup
    # (the first-run funnel only fires on a truly empty user table).
    from flask_app.models.user import User
    with app.app_context():
        u = User(username="loginpageuser", role="user")
        u.set_password("pagepass12")
        db.session.add(u)
        db.session.commit()
    r = client.get("/login")
    assert r.status_code == 200
    assert b"Sign in" in r.data


def test_register_page_renders(client):
    """
    Input: GET /register
    Output: 200 HTML with 'Create account' or 'First-run setup'
    """
    r = client.get("/register")
    assert r.status_code == 200
    assert b"account" in r.data.lower() or b"setup" in r.data.lower()


def test_register_first_user_shows_admin_copy(app, client):
    """
    Input: GET /register when no users exist (is_first=True)
    Output: page mentions admin account creation
    """
    r = client.get("/register")
    assert r.status_code == 200
    assert b"admin" in r.data.lower()
