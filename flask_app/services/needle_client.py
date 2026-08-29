"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Epic 38 answer-card gate/tool-call pipeline client. HTTP client only.
    The actual gate to Needle to resolver pipeline (Cactus Needle, two
    fine-tuned 26M-param checkpoints, plus flask_app.services.card_resolvers
    shape-validation logic) runs in a dedicated container
    (~/Documents/Code/Docker/Needle/, NEEDLE_API_BASE), not in this process.
    The dependency chain (jax/flax/optax, ~6GB installed) is too heavy for
    this app memory-constrained serving VMs. See
    Assist/needle_gate_handover.md SS7 for the architecture history and
    validation numbers.

    Fails closed: any network error, timeout, non-2xx response, or malformed
    JSON is logged at WARNING and treated as "no card". Never raises up to
    a caller. Matches every other answer card silently-suppressed-on-
    failure contract (translate.py translate_text() is the reference
    pattern this module mirrors).

    A query prefixed with "card:" (case-insensitive, optional whitespace)
    bypasses the Gate stage server-side (still requires Needle and the
    resolver to both succeed). Per user direction 2026-07-23, a
    google-dork style escape hatch for forcing a card lookup.
"""
# Imports
import logging
import re
import threading
import time

import requests as _requests

# Globals
logger = logging.getLogger(__name__)

_TIMEOUT = 10  # seconds. Local container, not a slow external LLM completion

# Availability cache. Mirrors llm.is_llm_available() per-process TTL cache
# so every search request does not probe the container /health endpoint.
_AVAIL_TTL = 30
_avail_cache: dict = {"available": None, "checked_at": 0.0}
_avail_lock = threading.Lock()

_BYPASS_RE = re.compile(r"^\s*card:\s*", re.IGNORECASE)


# Functions
def is_needle_available(session=None):
    """
    Input:  session - optional requests.Session for injection in tests
    Output: bool - True if the Needle container /health responded 200
            within the last _AVAIL_TTL seconds. False if unreachable, not
            configured, or explicitly disabled.
    Details:
        Cached per-process for _AVAIL_TTL seconds, thread-safe via lock.
        Same pattern as llm.is_llm_available(). Checking Config.NEEDLE_ENABLED
        first means a deliberately-disabled Needle never even attempts the
        network probe (silent, not logged). This is expected config, not a
        failure.
    """
    from flask_app.config import Config

    if not Config.NEEDLE_ENABLED or not Config.NEEDLE_API_BASE:
        return False

    with _avail_lock:
        now = time.monotonic()
        if now - _avail_cache["checked_at"] < _AVAIL_TTL:
            return bool(_avail_cache["available"])
        try:
            r = (session or _requests).get(
                f"{Config.NEEDLE_API_BASE.rstrip('/')}/health", timeout=2
            )
            available = r.ok
            if not available:
                logger.warning("is_needle_available: Needle container returned %s at %s",
                                r.status_code, Config.NEEDLE_API_BASE)
        except _requests.exceptions.RequestException:
            logger.warning("is_needle_available: Needle container unreachable at %s",
                            Config.NEEDLE_API_BASE, exc_info=True)
            available = False
        except Exception:
            logger.exception("is_needle_available: unexpected error probing health endpoint")
            available = False
        _avail_cache["available"] = available
        _avail_cache["checked_at"] = now
        return available


def classify(query: str, session=None):
    """
    Input:  query - raw search query string, optionally prefixed "card:" to
            bypass the Gate stage server-side (still requires Needle and the
            resolver to both succeed).
            session - optional requests.Session for injection in tests
    Output: (tool_name, args) on a resolved card, or (None, None) if no card
            applies (gate rejected the query, Needle picked nothing usable,
            the resolver rejected the extracted arguments, or the container
            is unreachable or disabled).
    Details:
        POSTs to NEEDLE_API_BASE/classify. Every failure path (disabled,
        unreachable, timeout, network error, malformed response) returns
        (None, None) and logs at WARNING. Never raises. Cards stay
        disabled process-wide (via is_needle_available() cache) rather
        than retrying a doomed request on every query. Matches the
        direction confirmed 2026-07-23: if both gate and Needle are down,
        disable cards and fail without raising.
    """
    from flask_app.config import Config

    if not query:
        return None, None

    bypass = bool(_BYPASS_RE.match(query))
    if bypass:
        query = _BYPASS_RE.sub("", query, count=1)
    if not query:
        return None, None

    if not is_needle_available(session=session):
        return None, None

    url = f"{Config.NEEDLE_API_BASE.rstrip('/')}/classify"
    payload = {"query": query, "bypass_gate": bypass}

    requester = session or _requests
    try:
        resp = requester.post(url, json=payload, timeout=_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        tool_name = data.get("tool")
        args = data.get("args")
        if tool_name is None:
            return None, None
        return tool_name, args
    except _requests.exceptions.Timeout:
        logger.warning("classify: request timed out after %ss", _TIMEOUT)
        return None, None
    except _requests.exceptions.RequestException:
        logger.warning("classify: network error", exc_info=True)
        return None, None
    except (KeyError, ValueError, TypeError):
        logger.warning("classify: unexpected response structure", exc_info=True)
        return None, None
    except Exception:
        logger.exception("classify: unexpected error")
        return None, None


if __name__ == "__main__":
    pass
