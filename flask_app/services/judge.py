"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    HTTP client for the card-ranking judge on LiteLLM. rank_cards() POSTs
    /v1/systemone with Config.JUDGE_MODEL (default d1-mini). The base URL is
    Config.LLM_API_BASE without its /v1 suffix; the bearer key is
    Config.LLM_API_KEY.

    rank_cards() asks the judge which of several candidate answer cards fits
    a query. The inline dispatcher calls it only when more than one card's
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

# (connect, read). A cold model load can exceed this. The read timeout
# fails the first request fast and falls back while the backend loads.
_TIMEOUT = (2, 3)
DEFAULT_MODEL = "d1-mini"
# Availability cache, same pattern as llm.is_llm_available().
_AVAIL_TTL = 30
_avail_cache: dict = {"available": None, "checked_at": 0.0}
_avail_lock = threading.Lock()

# Option descriptions sent to the judge for each card. Short, distinct
# phrases discriminate best between the candidate cards.
CARD_CRITERIA = {
    "definition":     "look up what a word means",
    "translation":    "translate words into a foreign language",
    "datetime":       "date, time, weekday, days until a date, week number, or leap year",
    "calculator":     "arithmetic or math to compute",
    "unit_converter": "convert units of measurement such as km to miles or F to C",
    "weather":        "local weather conditions, temperature outside, rain, or forecast",
}


# Functions
def _base_url() -> str:
    """
    Input: None
    Output: str - LiteLLM root with any trailing /v1 removed
    Details:
        LLM_API_BASE is the OpenAI-compatible root (.../v1) shared with the
        embedding and generation models. The system-one endpoint lives one
        level up, so the /v1 suffix is stripped here.
    """
    from flask_app.config import Config

    base = (getattr(Config, "LLM_API_BASE", "") or "").rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base


def _model() -> str:
    """
    Input: None
    Output: str - judge model alias from Config.JUDGE_MODEL
    """
    from flask_app.config import Config

    return getattr(Config, "JUDGE_MODEL", "") or DEFAULT_MODEL


def is_judge_available(session=None) -> bool:
    """
    Input:  session - optional requests.Session for injection in tests
    Output: bool - True if GET /v1/models answered 200 within the last
            _AVAIL_TTL seconds; False if disabled, unconfigured, or down
    Details:
        Cached per process and thread-safe. A disabled config never probes.
        Uses the LiteLLM models list, not GpuBroker /health.
    """
    from flask_app.config import Config

    base = _base_url()
    if not getattr(Config, "JUDGE_ENABLED", False) or not base:
        return False

    with _avail_lock:
        now = time.monotonic()
        if now - _avail_cache["checked_at"] < _AVAIL_TTL:
            return bool(_avail_cache["available"])
        try:
            url = f"{base}/v1/models"
            get_kw = {"timeout": 2}
            key = getattr(Config, "LLM_API_KEY", None)
            if isinstance(key, str) and key.strip():
                get_kw["headers"] = {"Authorization": f"Bearer {key.strip()}"}
            r = (session or _requests).get(url, **get_kw)
            available = r.ok
            if not available:
                logger.warning("is_judge_available: judge returned %s at %s", r.status_code, base)
        except _requests.exceptions.RequestException:
            logger.warning("is_judge_available: judge unreachable at %s", base, exc_info=True)
            available = False
        _avail_cache["available"] = available
        _avail_cache["checked_at"] = now
        return available


def rank_cards(query: str, candidates: list, session=None) -> Optional[list]:
    """
    Input:  query - raw search query
            candidates - card names (keys of CARD_CRITERIA), two or more
            session - optional requests.Session for injection in tests
    Output: candidates sorted by judge probability, highest first, or None
            when the judge is unavailable or the response is unusable
    Details:
        Sends one "choice" question whose options are only the candidates,
        so the judge decides between cards that already parsed.
    """
    base = _base_url()
    if not query or len(candidates) < 2 or not base or not is_judge_available(session=session):
        return None

    payload = {
        "model": _model(),
        "state": query,
        "questions": {
            "card": {
                "type": "choice",
                "instructions": "Which tool answers this search query?",
                "criteria": {name: CARD_CRITERIA[name] for name in candidates},
            },
        },
    }
    url = f"{base}/v1/systemone"
    from flask_app.config import Config

    key = getattr(Config, "LLM_API_KEY", None)
    try:
        post_kw = {"json": payload, "timeout": _TIMEOUT}
        if isinstance(key, str) and key.strip():
            post_kw["headers"] = {"Authorization": f"Bearer {key.strip()}"}
        resp = (session or _requests).post(url, **post_kw)
        resp.raise_for_status()
        probs = resp.json()["answers"]["card"]["probabilities"]
        return sorted(candidates, key=lambda name: float(probs[name]), reverse=True)
    except _requests.exceptions.Timeout:
        logger.warning("rank_cards: judge timed out after %ss", _TIMEOUT)
        return None
    except _requests.exceptions.RequestException:
        logger.warning("rank_cards: judge request failed", exc_info=True)
        return None
    except (KeyError, TypeError, ValueError):
        logger.warning("rank_cards: unexpected judge response structure", exc_info=True)
        return None


if __name__ == "__main__":
    pass
