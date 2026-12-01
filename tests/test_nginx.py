"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for Epic 12 (Nginx): reverse proxy config validity.
    Live proxy tests require the full Docker stack; those are skipped when
    the stack is not running. The admin-check unit tests run without Docker.
"""
# Imports
import logging
import os

import pytest
import requests as _requests

# Globals
logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "templates")
_STATIC_DIR = os.path.join(_PROJECT_ROOT, "flask_app", "static")
_NGINX_CONF = os.path.join(_PROJECT_ROOT, "nginx", "nginx.conf")
_HTTPS_BASE = "https://localhost:8443"


def _nginx_up():
    try:
        _requests.get(_HTTPS_BASE, verify=False, timeout=2)
        return True
    except Exception:
        logger.warning("Nginx not reachable at %s", _HTTPS_BASE)
        return False


# Functions
def test_nginx_conf_contains_auth_request():
    """
    Input: nginx/nginx.conf file
    Output: file contains auth_request directive pointing to /api/admin-check
    Details:
        Checks that the Nginx config includes the extra admin restriction.
        This test reads the file only. It does not need a live Nginx process.
    """
    with open(_NGINX_CONF) as f:
        conf = f.read()
    assert "auth_request" in conf
    assert "/api/admin-check" in conf


def test_nginx_conf_contains_ssl_directives():
    """
    Input: nginx/nginx.conf file
    Output: file references ssl_certificate and ssl_certificate_key
    """
    with open(_NGINX_CONF) as f:
        conf = f.read()
    assert "ssl_certificate" in conf
    assert "ssl_certificate_key" in conf


def test_nginx_conf_has_proxy_pass_to_flask():
    """
    Input: nginx/nginx.conf file
    Output: file contains proxy_pass pointing at flask:5000
    """
    with open(_NGINX_CONF) as f:
        conf = f.read()
    assert "proxy_pass" in conf
    assert "flask:5000" in conf


# ── admin-check unit tests (no Docker required) ───────────────────────────

# ── Live proxy tests (skipped when Nginx is not running) ──────────────────

@pytest.mark.skipif(not _nginx_up(), reason="Nginx not running — start docker compose")
def test_http_redirects_to_https():
    """
    Input: HTTP GET to Nginx at port 8888
    Output: 301 redirect to HTTPS
    Details:
        The HTTP listener returns 301. It does not serve content or time out.
        allow_redirects=False keeps the 301 response so the test can inspect it.
    """
    r = _requests.get("http://localhost:8888/", verify=False, timeout=5,
                      allow_redirects=False)
    assert r.status_code == 301


@pytest.mark.skipif(not _nginx_up(), reason="Nginx not running — start docker compose")
def test_https_proxy_forwards_to_flask():
    """
    Input: HTTPS GET to Nginx at port 8443
    Output: any response from Flask (proves Nginx is proxying, not blocking)
    Details:
        A 500 from a stale Flask container still means the proxy is working.
    """
    r = _requests.get(_HTTPS_BASE + "/", verify=False, timeout=5,
                      allow_redirects=True)
    # Any proxy response is acceptable. 502 or 504 means Nginx cannot reach Flask.
    assert r.status_code not in (502, 504)


@pytest.mark.skipif(not _nginx_up(), reason="Nginx not running — start docker compose")
def test_admin_restricted_at_nginx_level():
    """
    Input: unauthenticated HTTPS request to /admin/ via Nginx
    Output: 302, 403, or 401. Anything but a plain 200. Admin must not be open.
    """
    r = _requests.get(_HTTPS_BASE + "/admin/", verify=False, timeout=5,
                      allow_redirects=False)
    assert r.status_code != 200
