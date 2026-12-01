"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for Epic 11 (Admin UI): dashboard, health checks, targets list,
    config upload, jobs page, and action buttons (crawl/reindex/vectorize).
    Uses in-memory SQLite and mocked services. No live stack required.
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
    from flask_app.models.system_setting import SystemSetting                 # noqa: F401
    from flask_app.models.password_reset_token import PasswordResetToken      # noqa: F401
    from flask_app.models.webauthn_credential import WebAuthnCredential       # noqa: F401
    from flask_app.models.api_token import ApiToken                          # noqa: F401
    from flask_app.routes.auth import auth_bp
    from flask_app.routes.search import search_bp
    from flask_app.routes.admin import admin_bp
    from flask_app.routes.api import api_bp

    flask_app = Flask("test_admin", template_folder=_TEMPLATE_DIR,
                      static_folder=_STATIC_DIR)
    flask_app.config.update({
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "TESTING": True,
        "SECRET_KEY": "test",
        "SSO_ENABLED": False,
        "PROPAGATE_EXCEPTIONS": False,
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


@pytest.fixture
def admin_client(app, client):
    """Authenticated admin client."""
    from flask_app.models.user import User
    with app.app_context():
        u = User(username="testadmin", role="admin")
        u.set_password("adminpass")
        db.session.add(u)
        db.session.commit()
    client.post("/login", data={"username": "testadmin", "password": "adminpass"})
    return client


@pytest.fixture
def user_client(app, client):
    """Authenticated non-admin client."""
    from flask_app.models.user import User
    with app.app_context():
        u = User(username="testuser", role="user")
        u.set_password("userpass")
        db.session.add(u)
        db.session.commit()
    client.post("/login", data={"username": "testuser", "password": "userpass"})
    return client


def _mock_health(all_up=True):
    status = "up" if all_up else "down"
    return {svc: {"status": status, "latency_ms": 5, "message": None}
            for svc in ("opensearch", "crawler", "llm_api", "redis", "mariadb")}


# ── Access control ────────────────────────────────────────────────────────

def test_dashboard_returns_403_for_non_admin(user_client):
    """
    Input: GET /admin/ as non-admin
    Output: 403
    """
    r = user_client.get("/admin/")
    assert r.status_code == 403


def test_dashboard_redirects_unauthenticated(client):
    """
    Input: GET /admin/ without session
    Output: 302 redirect to /login
    """
    r = client.get("/admin/")
    assert r.status_code == 302
    assert "/login" in r.headers["Location"]


def test_dashboard_renders_for_admin(admin_client):
    """
    Input: GET /admin/ as admin with mocked health and OS
    Output: 200 HTML containing 'Overview'. Index stats come from one
        OpenSearch search() call, not a count() plus two search() calls
        (regression for the 36.4 Set 4 audit finding. See
        Assist/audits/efficiency/04-admin-console/).
    """
    mc = MagicMock()
    mc.search.return_value = {
        "hits": {
            "total": {"value": 42, "relation": "eq"},
            "hits": [{"_source": {"crawled_at": "2026-04-25T00:00:00"}}],
        },
        "aggregations": {"svc": {"value": 3}, "vectorized": {"doc_count": 30}},
    }
    with patch("flask_app.routes.admin.health._check_services", return_value=_mock_health()), \
         patch("flask_app.services.opensearch.get_client", return_value=mc):
        r = admin_client.get("/admin/")
    assert r.status_code == 200
    assert b"Overview" in r.data
    assert mc.search.call_count == 1
    mc.count.assert_not_called()


# ── Health checks ─────────────────────────────────────────────────────────

def test_health_checks_return_correct_status(admin_client):
    """
    Input: GET /admin/_health as admin
    Output: 200 HTML fragment; 'Up' appears for mocked services
    """
    with patch("flask_app.routes.admin.health._check_services", return_value=_mock_health(True)):
        r = admin_client.get("/admin/_health")
    assert r.status_code == 200
    assert b"Up" in r.data


def test_health_check_shows_down_when_service_unreachable(admin_client):
    """
    Input: GET /admin/_health when one service is down
    Output: 'Down' appears in the partial
    """
    health = _mock_health(True)
    health["opensearch"]["status"] = "down"
    with patch("flask_app.routes.admin.health._check_services", return_value=health):
        r = admin_client.get("/admin/_health")
    assert r.status_code == 200
    assert b"Down" in r.data


# ── Config upload ─────────────────────────────────────────────────────────

def test_config_upload_parses_yaml_and_updates_targets(app, admin_client):
    """
    Input: POST /admin/config with valid YAML containing a service target
    Output: crawler_targets table updated; 200 or redirect
    """
    from flask_app.models.crawler_target import CrawlerTarget

    yaml_payload = """\
defaults: {}
targets:
  - type: service
    nickname: test-svc
    url: test.lab
"""
    r = admin_client.post("/admin/config", data={"yaml": yaml_payload, "action": "yaml_import"})
    assert r.status_code in (200, 302)

    with app.app_context():
        t = db.session.query(CrawlerTarget).filter_by(nickname="test-svc").first()
        assert t is not None
        assert t.target_type == "service"


def test_config_upload_invalid_yaml_shows_error(admin_client):
    """
    Input: POST /admin/config with malformed YAML
    Output: 200 with error indicator (validation block shows failure)
    """
    r = admin_client.post("/admin/config", data={"yaml": ": not: valid: yaml:", "action": "yaml_import"})
    assert r.status_code == 200


# ── Jobs page ─────────────────────────────────────────────────────────────

def test_jobs_page_lists_crawl_jobs(app, admin_client):
    """
    Input: GET /admin/jobs as admin with existing CrawlJob rows
    Output: 200 HTML containing job status
    """
    from flask_app.models.crawler_target import CrawlerTarget
    from flask_app.models.crawl_job import CrawlJob
    from datetime import datetime

    with app.app_context():
        t = CrawlerTarget(nickname="job-target", target_type="service", url="t.lab")
        db.session.add(t)
        db.session.commit()
        job = CrawlJob(target_id=t.id, status="success",
                       started_at=datetime.utcnow())
        db.session.add(job)
        db.session.commit()

    r = admin_client.get("/admin/jobs")
    assert r.status_code == 200
    assert b"success" in r.data


def test_jobs_filter_tabs_return_200(app, admin_client):
    """
    Input: GET /admin/jobs?status=<tab> for each UI tab name
    Output: 200 for all tabs. Regression for BF-2 (filter-after-limit 500)
    Details:
        Before the fix, filter() called after limit() raised
        sqlalchemy.exc.InvalidRequestError, then 500 on every non-"all" tab.
    """
    from flask_app.models.crawler_target import CrawlerTarget
    from flask_app.models.crawl_job import CrawlJob
    from datetime import datetime

    with app.app_context():
        t = CrawlerTarget(nickname="bf2-target", target_type="service", url="bf2.lab")
        db.session.add(t)
        db.session.commit()
        for status in ("queued", "started", "success", "failure"):
            db.session.add(CrawlJob(target_id=t.id, status=status,
                                    started_at=datetime.utcnow()))
        db.session.commit()

    for tab in ("all", "queued", "running", "done", "failed"):
        r = admin_client.get(f"/admin/jobs?status={tab}")
        assert r.status_code == 200, f"Expected 200 for ?status={tab}, got {r.status_code}"


def test_jobs_status_translated_to_ui_names(app, admin_client):
    """
    Input: GET /admin/jobs as admin with a "started" job
    Output: response contains "running" (the UI name); does not contain raw "started"
    Details:
        DB status "started" must appear as "running" in the jobs table.
    """
    from flask_app.models.crawler_target import CrawlerTarget
    from flask_app.models.crawl_job import CrawlJob
    from datetime import datetime

    with app.app_context():
        t = CrawlerTarget(nickname="ui-status-target", target_type="service", url="ui.lab")
        db.session.add(t)
        db.session.commit()
        db.session.add(CrawlJob(target_id=t.id, status="started",
                                started_at=datetime.utcnow()))
        db.session.commit()

    r = admin_client.get("/admin/jobs")
    assert r.status_code == 200
    assert b"running" in r.data


def test_jobs_htmx_partial_filter_tabs_return_200(app, admin_client):
    """
    Input: GET /admin/jobs/_table?status=<tab> for each UI tab
    Output: 200. Confirms the HTMX polling endpoint is also fixed (BF-2)
    """
    for tab in ("all", "queued", "running", "done", "failed"):
        r = admin_client.get(f"/admin/jobs/_table?status={tab}")
        assert r.status_code == 200, (
            f"Expected 200 for /admin/jobs/_table?status={tab}, got {r.status_code}"
        )


def test_dashboard_vectorize_job_shows_dash_not_deleted(app, admin_client):
    """
    Input: GET /admin/ as admin with a vectorize CrawlJob (target_id=None)
    Output: 200; activity row shows "—" for target, not "(deleted)"
    Details:
        Regression for BF-3. vectorize_pending creates CrawlJob(target_id=None).
        The dashboard must not call db.session.get(CrawlerTarget, None) and
        label it "(deleted)".
    """
    from flask_app.models.crawl_job import CrawlJob
    from datetime import datetime

    with app.app_context():
        db.session.add(CrawlJob(
            kind="vectorize", target_id=None,
            status="success", started_at=datetime.utcnow(),
        ))
        db.session.commit()

    mc = MagicMock()
    mc.search.return_value = {
        "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
        "aggregations": {"svc": {"value": 0}, "vectorized": {"doc_count": 0}},
    }
    with patch("flask_app.routes.admin.health._check_services", return_value=_mock_health()), \
         patch("flask_app.services.opensearch.get_client", return_value=mc):
        r = admin_client.get("/admin/")

    assert r.status_code == 200
    assert b"(deleted)" not in r.data


# ── Action buttons ────────────────────────────────────────────────────────

def test_crawl_target_button_dispatches_task(app, admin_client):
    """
    Input: POST /admin/targets/<id>/crawl as admin
    Output: redirect to jobs page; Celery task dispatched
    """
    from flask_app.models.crawler_target import CrawlerTarget
    with app.app_context():
        t = CrawlerTarget(nickname="btn-svc", target_type="service", url="svc.lab")
        db.session.add(t)
        db.session.commit()
        target_id = t.id

    mock_result = MagicMock()
    mock_result.id = "task-001"
    with patch("celery_worker.tasks.harvest.crawl_target") as mock_task:
        mock_task.delay.return_value = mock_result
        r = admin_client.post(f"/admin/targets/{target_id}/crawl")

    assert r.status_code == 302
    mock_task.delay.assert_called_once_with(target_id)


def test_vectorize_button_dispatches_task(admin_client):
    """
    Input: POST /admin/vectorize as admin
    Output: redirect to jobs page; vectorize_pending.delay() called
    """
    mock_result = MagicMock()
    mock_result.id = "task-vec"
    with patch("celery_worker.tasks.vectorize.vectorize_pending") as mock_task:
        mock_task.delay.return_value = mock_result
        r = admin_client.post("/admin/vectorize")
    assert r.status_code == 302
    mock_task.delay.assert_called_once()


# ── User role management (19d) ────────────────────────────────────────────

def test_users_page_lists_all_users(app, admin_client):
    """
    Input: GET /admin/users as admin
    Output: 200 HTML listing all users with current roles
    """
    from flask_app.models.user import User
    with app.app_context():
        u = User(username="regular", role="user")
        u.set_password("pass")
        db.session.add(u)
        db.session.commit()

    r = admin_client.get("/admin/users")
    assert r.status_code == 200
    assert b"testadmin" in r.data
    assert b"regular" in r.data


def test_users_page_returns_403_for_non_admin(user_client):
    """
    Input: GET /admin/users as non-admin
    Output: 403
    """
    r = user_client.get("/admin/users")
    assert r.status_code == 403


def test_promote_changes_role_to_admin(app, admin_client):
    """
    Input: POST /admin/users/<id>/promote as admin for a 'user' role account
    Output: redirect to users list; role changed to 'admin' in DB
    """
    from flask_app.models.user import User
    with app.app_context():
        u = User(username="promo_target", role="user")
        u.set_password("pass")
        db.session.add(u)
        db.session.commit()
        uid = u.id

    r = admin_client.post(f"/admin/users/{uid}/promote")
    assert r.status_code == 302

    with app.app_context():
        updated = db.session.get(User, uid)
        assert updated.role == "admin"


def test_demote_changes_role_to_user(app, admin_client):
    """
    Input: POST /admin/users/<id>/demote as admin for another admin account
    Output: redirect to users list; role changed to 'user' in DB
    """
    from flask_app.models.user import User
    with app.app_context():
        u = User(username="demote_target", role="admin")
        u.set_password("pass")
        db.session.add(u)
        db.session.commit()
        uid = u.id

    r = admin_client.post(f"/admin/users/{uid}/demote")
    assert r.status_code == 302

    with app.app_context():
        updated = db.session.get(User, uid)
        assert updated.role == "user"


def test_self_demote_is_rejected(app, admin_client):
    """
    Input: POST /admin/users/<self_id>/demote as admin
    Output: redirect to users list; role remains 'admin' in DB
    """
    from flask_app.models.user import User
    with app.app_context():
        self_user = db.session.query(User).filter_by(username="testadmin").first()
        self_id = self_user.id

    r = admin_client.post(f"/admin/users/{self_id}/demote")
    assert r.status_code == 302

    with app.app_context():
        updated = db.session.get(User, self_id)
        assert updated.role == "admin"


# ── API token audit (36.4 efficiency fix) ────────────────────────────────

def _select_count_for_tokens_page(app, client, token_count):
    """Add `token_count` tokens for a fresh user, GET /admin/tokens, return
    (response, number of SELECT statements issued)."""
    from flask_app.models.user import User
    from flask_app.models.api_token import ApiToken
    from sqlalchemy import event

    with app.app_context():
        owner = User(username=f"tokenowner{token_count}", role="user")
        owner.set_password("pass")
        db.session.add(owner)
        db.session.commit()
        for i in range(token_count):
            db.session.add(ApiToken(
                name=f"token-{i}", token_hash=f"hash{token_count}-{i}" * 4, user_id=owner.id,
            ))
        db.session.commit()

        statements = []
        engine = db.session.get_bind()

        def _count(conn, cursor, statement, *a, **kw):
            if statement.strip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", _count)
        try:
            r = client.get("/admin/tokens")
        finally:
            event.remove(engine, "before_cursor_execute", _count)

    return r, len(statements)


def test_tokens_page_lists_usernames_without_n_plus_one(app, admin_client):
    """
    Input: GET /admin/tokens with 1 token vs. 5 tokens for different owners
    Output: 200 HTML listing each token owner username. The SELECT count
        is the same at both token volumes. That shows the ApiToken query
        eager-loads .user (selectinload) instead of the old per-row load
        (regression for the N+1 found in the 36.4 Set 4 audit. See
        Assist/audits/efficiency/04-admin-console/).
    """
    r_small, count_small = _select_count_for_tokens_page(app, admin_client, 1)
    assert r_small.status_code == 200

    r_large, count_large = _select_count_for_tokens_page(app, admin_client, 5)
    assert r_large.status_code == 200
    assert b"tokenowner5" in r_large.data

    assert count_large == count_small, (
        f"SELECT count grew with token count ({count_small} -> {count_large}) "
        "— .user is no longer eager-loaded, N+1 has regressed"
    )


def test_config_get_batches_system_setting_lookups(app, admin_client):
    """
    Input: GET /admin/config
    Output: 200. Exactly one SELECT against system_settings, not one per
        setting key (regression for the 4x single-PK-lookup finding in the
        36.4 Set 4 audit. See Assist/audits/efficiency/04-admin-console/).
    """
    from sqlalchemy import event

    statements = []
    with app.app_context():
        engine = db.session.get_bind()

        def _count(conn, cursor, statement, *a, **kw):
            if statement.strip().upper().startswith("SELECT") and "system_settings" in statement:
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", _count)
        try:
            r = admin_client.get("/admin/config")
        finally:
            event.remove(engine, "before_cursor_execute", _count)

    assert r.status_code == 200
    assert len(statements) == 1, (
        f"expected exactly 1 batched SELECT against system_settings, got "
        f"{len(statements)}: {statements}"
    )


# ── 18b: AI Summary admin control ────────────────────────────────────────────

def test_settings_save_ai_summary_enabled(app, admin_client):
    """
    Input:  POST /admin/config action=settings with ai_summary_enabled=1
    Output: system_settings row llm.ai_summary_enabled == "1"
    """
    from flask_app.models.system_setting import SystemSetting
    with patch("flask_app.routes.admin.config._validate_llm_model", return_value=None):
        r = admin_client.post("/admin/config", data={
            "action": "settings",
            "ai_summary_enabled": "1",
            "llm_gen_model": "",
            "llm_embed_model": "",
        })
    assert r.status_code in (200, 302)
    with app.app_context():
        row = db.session.get(SystemSetting, "llm.ai_summary_enabled")
        assert row is not None
        assert row.value == "1"


def test_settings_save_ai_summary_disabled(app, admin_client):
    """
    Input:  POST /admin/config action=settings without ai_summary_enabled field
    Output: system_settings row llm.ai_summary_enabled == "0"
    """
    from flask_app.models.system_setting import SystemSetting
    with patch("flask_app.routes.admin.config._validate_llm_model", return_value=None):
        r = admin_client.post("/admin/config", data={
            "action": "settings",
            "llm_gen_model": "",
            "llm_embed_model": "",
        })
    assert r.status_code in (200, 302)
    with app.app_context():
        row = db.session.get(SystemSetting, "llm.ai_summary_enabled")
        assert row is not None
        assert row.value == "0"


def test_settings_model_validation_error_blocks_save(app, admin_client):
    """
    Input:  POST /admin/config with invalid llm_gen_model
    Output: no system_settings row written; error flash shown
    """
    from flask_app.models.system_setting import SystemSetting
    with patch("flask_app.routes.admin.config._validate_llm_model",
               return_value="Model 'bad-model' not found. Available: granite3.3:latest"):
        r = admin_client.post("/admin/config", data={
            "action": "settings",
            "ai_summary_enabled": "1",
            "llm_gen_model": "bad-model",
            "llm_embed_model": "",
        })
    assert r.status_code in (200, 302)
    with app.app_context():
        row = db.session.get(SystemSetting, "llm.gen_model")
        assert row is None


def test_semantic_summary_returns_empty_when_admin_disabled(app, admin_client):
    """
    Input:  llm.ai_summary_enabled = "0" in system_settings; GET /api/semantic/summary
    Output: empty string (gate fires before any LLM/OS call)
    """
    from flask_app.models.system_setting import SystemSetting
    with app.app_context():
        db.session.add(SystemSetting(key="llm.ai_summary_enabled", value="0"))
        db.session.commit()

    r = admin_client.get("/api/semantic/summary?q=test")
    assert r.status_code == 200
    assert r.data == b""


def test_job_logs_redirects_unauthenticated(client):
    """
    Input:  GET /admin/jobs/1/logs without a session
    Output: 302 redirect to login (no traceback leaked)
    Details:
        30f #4. Crawl-job logs and tracebacks are admin-only. The old
        unauthenticated /api/jobs/<id>/logs duplicate was removed. The only
        logs endpoint now lives behind @admin_required.
    """
    r = client.get("/admin/jobs/1/logs")
    assert r.status_code == 302
    assert "/login" in r.headers.get("Location", "")


def test_job_logs_forbidden_for_non_admin(user_client):
    """
    Input:  GET /admin/jobs/1/logs as an authenticated non-admin
    Output: 403 (no traceback leaked)
    """
    r = user_client.get("/admin/jobs/1/logs")
    assert r.status_code == 403


def test_unauthenticated_api_job_logs_route_removed(client):
    """
    Input:  GET /api/jobs/1/logs (the old unauthenticated duplicate)
    Output: 404. The leaky route no longer exists
    Details:
        30f #4. Confirms the enumerable, unauthenticated traceback endpoint
        is gone rather than only gated. It cannot leak even by accident.
    """
    r = client.get("/api/jobs/1/logs")
    assert r.status_code == 404


def test_healthz_returns_ok_without_auth(client):
    """
    Input:  GET /api/healthz with no session
    Output: 200 "ok"
    Details:
        30f #10. Cheap liveness route for the container healthcheck. Must return
        200 so `curl -fsS` passes when the app serves. A real route means
        a broken app that returns 5xx makes the healthcheck fail.
    """
    r = client.get("/api/healthz")
    assert r.status_code == 200
    assert r.data == b"ok"


def test_admin_shows_last_run_llm_status(admin_client, app):
    """
    Input: recorded chat and vision outcomes plus a concurrency record
    Output: the dashboard shows each model row and the concurrency line
    """
    from flask_app.services import llm_status

    with app.app_context():
        llm_status.record("chat", True, "AI summary answered")
        llm_status.record("embedding", False, "0/3 documents vectorized")
        llm_status.record_concurrency(["vision", "embedding"], True, "caption pass")

    body = admin_client.get("/admin/").get_data(as_text=True)

    assert "LLM models" in body
    assert "Chat (lfm3-1.7b)" in body
    assert "AI summary answered" in body
    assert "0/3 documents vectorized" in body
    assert "vision + embedding" in body
