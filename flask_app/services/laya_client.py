"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    HTTP client for the Laya decision model on Ollama
    (LAYA_API_BASE, GpuBroker-Proxy on port 11434). The dedicated
    Laya container is down.

    rank_cards() asks Laya which of several candidate answer cards fits a
    query. The inline dispatcher calls it only when more than one card's
    deterministic extractor accepted the query, so the common path makes no
    network call.

    Fails closed: disabled config, an unreachable service, a timeout, a
    non-2xx response, or a malformed body is logged at WARNING and returns
    None. The caller then keeps its default order. Never raises.
"""
# Imports
import logging
import threading
import time
from typing import Optional

import requests as _requests

# Globals
logger = logging.getLogger(__name__)

# (connect, read). A cold Ollama load can exceed this. The read timeout
# fails the first request fast and falls back while Ollama keeps loading.
_TIMEOUT = (2, 3)
MODEL = "laya"

# Availability cache, same pattern as llm.is_llm_available().
_AVAIL_TTL = 30
_avail_cache: dict = {"available": None, "checked_at": 0.0}
_avail_lock = threading.Lock()

# Option descriptions shown to Laya for each card. Short, distinct phrases
# score best with Laya's per-option marker head.
CARD_CRITERIA = {
    "definition":     "look up what a word means",
    "translation":    "translate words into a foreign language",
    "datetime":       "date, time, weekday, days until a date, week number, or leap year",
    "calculator":     "arithmetic or math to compute",
    "unit_converter": "convert units of measurement such as km to miles or F to C",
    "weather":        "local weather conditions, temperature outside, rain, or forecast",
}


# Functions
def is_laya_available(session=None) -> bool:
    """
    Input:  session - optional requests.Session for injection in tests
    Output: bool - True if the service /health answered 200 within the last
            _AVAIL_TTL seconds; False if disabled, unconfigured, or down
    Details:
        Cached per process and thread-safe. A disabled config never probes.
    """
    from flask_app.config import Config

    if not Config.LAYA_ENABLED or not Config.LAYA_API_BASE:
        return False

    with _avail_lock:
        now = time.monotonic()
        if now - _avail_cache["checked_at"] < _AVAIL_TTL:
            return bool(_avail_cache["available"])
        try:
            r = (session or _requests).get(f"{Config.LAYA_API_BASE.rstrip('/')}/health", timeout=2)
            available = r.ok
            if not available:
                logger.warning("is_laya_available: Laya returned %s at %s", r.status_code, Config.LAYA_API_BASE)
        except _requests.exceptions.RequestException:
            logger.warning("is_laya_available: Laya unreachable at %s", Config.LAYA_API_BASE, exc_info=True)
            available = False
        _avail_cache["available"] = available
        _avail_cache["checked_at"] = now
        return available


def rank_cards(query: str, candidates: list, session=None) -> Optional[list]:
    """
    Input:  query - raw search query
            candidates - card names (keys of CARD_CRITERIA), two or more
            session - optional requests.Session for injection in tests
    Output: candidates sorted by Laya probability, highest first, or None
            when Laya is unavailable or the response is unusable
    Details:
        Sends one "choice" question whose options are only the candidates,
        so Laya decides between cards that already parsed.
    """
    from flask_app.config import Config

    if not query or len(candidates) < 2 or not is_laya_available(session=session):
        return None

    payload = {
        "model": MODEL,
        "state": query,
        "questions": {
            "card": {
                "type": "choice",
                "instructions": "Which tool answers this search query?",
                "criteria": {name: CARD_CRITERIA[name] for name in candidates},
            },
        },
    }
    url = f"{Config.LAYA_API_BASE.rstrip('/')}/v1/systemone"
    try:
        resp = (session or _requests).post(url, json=payload, timeout=_TIMEOUT)
        resp.raise_for_status()
        probs = resp.json()["answers"]["card"]["probabilities"]
        return sorted(candidates, key=lambda name: float(probs[name]), reverse=True)
    except _requests.exceptions.Timeout:
        logger.warning("rank_cards: Laya timed out after %ss", _TIMEOUT)
        return None
    except _requests.exceptions.RequestException:
        logger.warning("rank_cards: Laya request failed", exc_info=True)
        return None
    except (KeyError, TypeError, ValueError):
        logger.warning("rank_cards: unexpected Laya response structure", exc_info=True)
        return None


if __name__ == "__main__":
    pass
