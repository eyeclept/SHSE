"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Shared building blocks for the admin blueprint package. Holds pieces that
    more than one concern module needs: the admin_required access decorator
    (used by every route) and the service-health probe/cache
    (_check_services / _probe_services). health.py and targets.py both call
    the probe. This module avoids sibling imports between concern modules.
"""
# Imports
import logging
import time
from functools import wraps

import requests as _requests
from flask import abort, redirect, url_for
from flask_login import current_user
from sqlalchemy import text

# Globals
logger = logging.getLogger(__name__)

_PROBE_TIMEOUT = 3   # seconds per health probe
_HEALTH_TTL = 5      # seconds. Short TTL shares one probe across the
                     # 5s /_health poll and the list/edit page badges


# Functions
def admin_required(f):
    """
    Input: view function
    Output: decorated view function
    Details:
        Redirects unauthenticated users to login.
        Returns 403 for authenticated non-admin users.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated:
            return redirect(url_for("auth.login"))
        if current_user.role != "admin":
            abort(403)
        return f(*args, **kwargs)
    return decorated


def _check_services():
    """
    Input: None
    Output: dict {service: {status, latency_ms, message}}
    Details:
        Returns a short-TTL cached snapshot of _probe_services(). The dashboard,
        the 5s /_health HTMX poll, and the targets list and edit pages all call
        this. Caching means one real sweep per _HEALTH_TTL window. Tests skip
        the cache.
    """
    from flask_app.services.cache import cached_json
    return cached_json("shse:health", _HEALTH_TTL, _probe_services)


def _probe_services():
    """
    Input: None
    Output: dict {service: {status, latency_ms, message}}
    Details:
        Probes OpenSearch, LLM API, Redis, Huey, MariaDB, SSO, and crawler.
        Crawler status is local (SQLite BFS); there is no REST crawl service.
        Returns up, down, degraded, or disabled per service.
        Each probe catches its own errors so one failure does not stop the rest.
    """
    from concurrent.futures import ThreadPoolExecutor
    from flask_app.services.index_backend import get_backend
    from flask_app.config import Config
    from flask_app import db

    # Each probe is independent. It catches its own exceptions and returns a
    # (key, result) tuple, so it is safe to run concurrently. The five network
    # probes run in a thread pool. The MariaDB probe stays on the request
    # thread because db.session is request-scoped. Concurrent probes bound
    # the wait to about one _PROBE_TIMEOUT, not the sum of all timeouts.

    def _probe_opensearch():
        try:
            t0 = time.monotonic()
            client = get_backend().get_client()
            health = client.cluster.health()
            ms = int((time.monotonic() - t0) * 1000)
            status_map = {"green": "up", "yellow": "degraded", "red": "down"}
            os_status = status_map.get(health.get("status", "red"), "down")
            num_nodes = health.get("number_of_nodes", 1)
            unassigned = health.get("unassigned_shards", 0)
            relocating = health.get("relocating_shards", 0)
            detail = None
            if os_status == "degraded":
                parts = []
                if unassigned:
                    note = " — replica shards cannot be placed on a single-node cluster (harmless)" if num_nodes == 1 else ""
                    parts.append(f"{unassigned} unassigned shard(s){note}")
                if relocating:
                    parts.append(f"{relocating} relocating shard(s)")
                detail = "; ".join(parts) if parts else "cluster status yellow"
            elif os_status == "down":
                detail = f"cluster status red — {unassigned} unassigned shard(s)"
            return ("opensearch", {"status": os_status, "latency_ms": ms, "message": detail})
        except Exception as exc:
            logger.warning("OpenSearch probe failed", exc_info=True)
            return ("opensearch", {"status": "down", "latency_ms": None, "message": str(exc)[:80]})

    def _probe_crawler():
        return ("crawler", {"status": "up", "latency_ms": None,
                          "message": "in-process BFS; frontier in SQLite"})

    def _probe_llm():
        try:
            t0 = time.monotonic()
            llm_base = Config.LLM_API_BASE.rstrip("/")
            resp = _requests.get(f"{llm_base}/models", timeout=_PROBE_TIMEOUT)
            ms = int((time.monotonic() - t0) * 1000)
            return ("llm_api", {
                "status": "up" if resp.ok else "degraded",
                "latency_ms": ms,
                "message": None if resp.ok else f"HTTP {resp.status_code}",
            })
        except Exception as exc:
            logger.warning("LLM API probe failed", exc_info=True)
            return ("llm_api", {"status": "down", "latency_ms": None, "message": str(exc)[:80]})

    def _probe_redis():
        try:
            import redis as _redis
            t0 = time.monotonic()
            r = _redis.Redis(
                host=Config.REDIS_HOST,
                port=Config.REDIS_PORT,
                password=Config.REDIS_PASSWORD or None,
                socket_connect_timeout=_PROBE_TIMEOUT,
            )
            r.ping()
            ms = int((time.monotonic() - t0) * 1000)
            return ("redis", {"status": "up", "latency_ms": ms, "message": None})
        except Exception as exc:
            logger.warning("Redis probe failed", exc_info=True)
            return ("redis", {"status": "down", "latency_ms": None, "message": str(exc)[:80]})

    def _probe_huey():
        try:
            from celery_worker.app import huey as _huey
            t0 = time.monotonic()
            pending = _huey.storage.queue_size()
            ms = int((time.monotonic() - t0) * 1000)
            # Huey has no consumer heartbeat. A reachable queue with a small
            # backlog means the broker is fine; a stuck consumer shows as a
            # backlog that keeps growing.
            status = "up" if pending < 100 else "degraded"
            return ("huey", {"status": status, "latency_ms": ms,
                             "message": f"{pending} task(s) queued"})
        except Exception as exc:
            logger.warning("Huey probe failed", exc_info=True)
            return ("huey", {"status": "down", "latency_ms": None, "message": str(exc)[:80]})

    def _probe_sso():
        if not Config.SSO_ENABLED:
            return ("sso", {"status": "disabled", "latency_ms": None, "message": "SSO_ENABLED=false"})
        discovery_url = getattr(Config, "SSO_PROVIDER_URL", "").rstrip("/") + "/.well-known/openid-configuration"
        try:
            t0 = time.monotonic()
            resp = _requests.get(discovery_url, timeout=_PROBE_TIMEOUT)
            ms = int((time.monotonic() - t0) * 1000)
            return ("sso", {
                "status": "up" if resp.ok else "degraded",
                "latency_ms": ms,
                "message": None if resp.ok else f"HTTP {resp.status_code}",
            })
        except Exception as exc:
            logger.warning("SSO discovery probe failed", exc_info=True)
            return ("sso", {"status": "down", "latency_ms": None, "message": str(exc)[:80]})

    results = {}

    # MariaDB stays on the request thread (db.session is request-scoped).
    try:
        t0 = time.monotonic()
        db.session.execute(text("SELECT 1"))
        ms = int((time.monotonic() - t0) * 1000)
        results["mariadb"] = {"status": "up", "latency_ms": ms, "message": None}
    except Exception as exc:
        logger.warning("MariaDB probe failed", exc_info=True)
        results["mariadb"] = {"status": "down", "latency_ms": None, "message": str(exc)[:80]}

    # Run the five independent network probes concurrently.
    network_probes = (_probe_opensearch, _probe_crawler, _probe_llm,
                      _probe_redis, _probe_huey, _probe_sso)
    with ThreadPoolExecutor(max_workers=len(network_probes)) as pool:
        for key, value in pool.map(lambda p: p(), network_probes):
            results[key] = value

    # Preserve the original key order for stable dashboard rendering.
    order = ("opensearch", "crawler", "llm_api", "redis", "huey", "mariadb", "sso")
    return {k: results[k] for k in order if k in results}
