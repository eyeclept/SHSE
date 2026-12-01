"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    LLM API client. Two roles:
      1. Embedding model (qwen3-vl-embedding-2b). Called during indexing
         and deferred vectorization.
      2. Generative model (lfm3-1.7b). Called at query time
         for AI summary generation (RAG).
    Uses a single OpenAI-compatible HTTP endpoint (LLM_API_BASE), typically
    LiteLLM. Falls back when the LLM API is unreachable.
"""
# Imports
import base64
import logging
import os
import threading
import time

import requests

# Globals
logger = logging.getLogger(__name__)
from flask_app.config import Config as _Config  # noqa: E402
_LLM_API_BASE    = _Config.LLM_API_BASE
_LLM_EMBED_MODEL = _Config.LLM_EMBED_MODEL
_LLM_GEN_MODEL   = _Config.LLM_GEN_MODEL
_LLM_REWRITE_MODEL = _Config.LLM_REWRITE_MODEL
_CPU_EMBED_MODEL = "nomic-ai/nomic-embed-text-v1"

_TIMEOUT = 30
# Bound the connect phase so a routable-but-dead LLM host fails fast (~3s)
# instead of blocking the whole _TIMEOUT. The read phase keeps _TIMEOUT so real
# (slow) generation still completes. Used as a (connect, read) tuple.
_CONNECT_TIMEOUT = 3
_IMAGE_MAX_BYTES = 20 * 1024 * 1024

_cpu_model = None
_cpu_model_lock = threading.Lock()

# LLM availability cache. Probed at most once per _LLM_AVAIL_TTL seconds per process.
_LLM_AVAIL_TTL = 30
_llm_avail_cache: dict = {"available": None, "checked_at": 0.0}
_llm_avail_lock = threading.Lock()

# GpuBroker-Proxy (fronting the shared Ollama host at LLM_API_BASE) returns
# HTTP 429 with a Retry-After header when the GPU is at capacity, instead of
# a connection failure — see GpuBroker-Proxy's admission-signaling docstring.
# Respected with exactly one bounded retry, not a polling loop: this is a
# synchronous request-handling path (search -> summary/rewrite/keywords), so
# waiting indefinitely on repeated 429s would hang the user's request. If the
# retry also fails, the caller's existing except Exception block degrades
# gracefully exactly as it does for any other LLM API failure.
_MAX_429_RETRY_WAIT_S = 10.0

_DEFAULT_SUMMARY_TEMPLATE = (
    "You are a search assistant for a private homelab index. Answer using "
    "ONLY the context provided. Rules: (1) no outside knowledge, "
    "(2) 2–4 sentences max, (3) if the answer is not in the context respond "
    'with exactly "The index doesn\'t contain information about that.", '
    "(4) do not speculate or mention you are an AI.\n\n"
    "Context:\n{context}\n\nQuestion: {query}\nAnswer:"
)


# Functions
_LLM_SETTINGS_CACHE_KEY = "shse:llm:settings"
_LLM_SETTINGS_TTL = 30


def _parse_retry_after(value):
    """
    Input:  value - str | None, a Retry-After header value
    Output: float | None - seconds to wait, or None if absent/unparseable
    Details:
        Supports the delta-seconds form GpuBroker-Proxy sends (e.g. "3.0")
        and the HTTP-date form RFC 7231 also allows, for any other
        429-capable upstream sharing this same code path.
    """
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        logger.warning("could not parse Retry-After header value: %r", value)
        return None


def _llm_request_headers():
    """
    Input: none (reads Config.LLM_API_KEY)
    Output: dict of HTTP headers, or None when no key is set
    Details:
        LiteLLM requires a Bearer virtual key. Ollama-compatible backends
        ignore the header. Empty key omits Authorization.
    """
    key = getattr(_Config, "LLM_API_KEY", None)
    if not isinstance(key, str) or not key.strip():
        return None
    return {"Authorization": f"Bearer {key.strip()}"}


def _post_respecting_429(requester, url, payload, timeout):
    """
    Input:
        requester - requests module or injected requests.Session
        url       - str, target URL
        payload   - dict, JSON request body
        timeout   - (connect, read) tuple passed to requests.post
    Output: requests.Response - the final response (success, 429, or any
            other status); callers keep calling resp.raise_for_status()
            exactly as before
    Details:
        GpuBroker-Proxy returns HTTP 429 with a Retry-After header when the
        shared GPU is at capacity (admission denied), not when it is dead —
        a distinct, recoverable condition from a connection failure. Retries
        exactly once, sleeping for the requested delay capped at
        _MAX_429_RETRY_WAIT_S. Any other status, or a second 429, is
        returned as-is for the caller's existing raise_for_status()/except
        Exception handling to degrade gracefully.
    """
    headers = _llm_request_headers()
    post_kw = {"json": payload, "timeout": timeout}
    if headers:
        post_kw["headers"] = headers
    resp = requester.post(url, **post_kw)
    if resp.status_code != 429:
        return resp
    wait_s = _parse_retry_after(resp.headers.get("Retry-After"))
    if wait_s is None:
        wait_s = _MAX_429_RETRY_WAIT_S
    wait_s = min(wait_s, _MAX_429_RETRY_WAIT_S)
    logger.warning(
        "LLM API at %s returned 429 (GPU busy) — retrying once after %.1fs", url, wait_s,
    )
    time.sleep(wait_s)
    return requester.post(url, **post_kw)



def _get_llm_settings(db_session=None):
    """
    Input:  db_session - optional SQLAlchemy session (injectable for tests)
    Output: dict with gen_model, embed_model, rewrite_model, summary_template
    Details:
        Reads from system_settings table. Falls back to env-var values when
        the DB is unreachable or the key is absent. Cached via
        services.cache.cached_json for _LLM_SETTINGS_TTL seconds. A single
        search request can call this up to three times (rewrite_query,
        generate_summary, generate_keywords). An uncached read meant up to
        three identical DB round trips per request. Bypassed under Flask
        TESTING, so a db_session injected for tests still hits the mock
        directly. Short TTL keeps admin changes taking effect within seconds.
    """
    def _read():
        try:
            from flask_app import db
            from flask_app.models.system_setting import SystemSetting
            session = db_session or db.session

            keys = ("llm.gen_model", "llm.embed_model", "llm.rewrite_model", "llm.summary_template")
            vals = {
                row.key: row.value
                for row in session.query(SystemSetting).filter(SystemSetting.key.in_(keys))
            }
            return {
                "gen_model":        vals.get("llm.gen_model")        or _LLM_GEN_MODEL,
                "embed_model":      vals.get("llm.embed_model")      or _LLM_EMBED_MODEL,
                "rewrite_model":    vals.get("llm.rewrite_model")    or _LLM_REWRITE_MODEL,
                "summary_template": vals.get("llm.summary_template") or _DEFAULT_SUMMARY_TEMPLATE,
            }
        except Exception:
            logger.warning("_get_llm_settings: DB read failed, using env-var defaults", exc_info=True)
            return {
                "gen_model":        _LLM_GEN_MODEL,
                "embed_model":      _LLM_EMBED_MODEL,
                "rewrite_model":    _LLM_REWRITE_MODEL,
                "summary_template": _DEFAULT_SUMMARY_TEMPLATE,
            }

    if db_session is not None:
        return _read()

    from flask_app.services.cache import cached_json
    return cached_json(_LLM_SETTINGS_CACHE_KEY, _LLM_SETTINGS_TTL, _read)


def is_llm_available(session=None):
    """
    Input:  session - optional requests.Session for injection in tests
    Output: bool - True if LLM API responded successfully within the last
            _LLM_AVAIL_TTL seconds. False if unreachable or not configured.
    Details:
        Result is cached per-process for _LLM_AVAIL_TTL seconds so that
        every search request does not probe the LLM API. Thread-safe via lock.
        Only exposes a boolean. No hostnames, credentials, or internal paths
        are returned, making it safe to pass to non-admin templates.
    """
    if not _LLM_API_BASE:
        return False
    with _llm_avail_lock:
        now = time.monotonic()
        if now - _llm_avail_cache["checked_at"] < _LLM_AVAIL_TTL:
            return bool(_llm_avail_cache["available"])
        try:
            get_kw = {"timeout": 2}
            headers = _llm_request_headers()
            if headers:
                get_kw["headers"] = headers
            r = (session or requests).get(
                f"{_LLM_API_BASE}/models", **get_kw
            )
            available = r.ok
        except Exception:
            available = False
        _llm_avail_cache["available"] = available
        _llm_avail_cache["checked_at"] = now
        if not available:
            logger.warning("is_llm_available: LLM API unreachable at %s", _LLM_API_BASE)
        return available


def get_embedding(text, session=None):
    """
    Input:
        text    - str, the text to embed
        session - optional requests.Session for injection in tests
    Output:
        list[float] embedding vector, or None if the LLM API is unreachable
    Details:
        POSTs to {LLM_API_BASE}/embeddings using the model in LLM_EMBED_MODEL.
        Returns None (no exception) when the endpoint is unreachable or returns
        an error so that callers can proceed with vectorized=false.
    """
    requester = session or requests
    url = f"{_LLM_API_BASE}/embeddings"
    payload = {"model": _LLM_EMBED_MODEL, "input": text}
    try:
        resp = _post_respecting_429(requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT))
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning("LLM embedding API returned error: %s", data.get("error"))
            return None
        return data["data"][0]["embedding"]
    except Exception:
        logger.warning("get_embedding failed", exc_info=True)
        return None


def get_image_embedding(image_bytes, mime, session=None):
    """
    Input:
        image_bytes - bytes, raw image content
        mime        - str, image MIME type (e.g. image/png)
        session     - optional requests.Session for injection in tests
    Output:
        list[float] embedding vector, or None if the LLM API is unreachable
    Details:
        POSTs a Data URI to {LLM_API_BASE}/embeddings using LLM_EMBED_MODEL.
        Returns None (no exception) when the image is empty, the endpoint is
        unreachable, or the body contains an error field.
    """
    if not image_bytes:
        logger.warning("get_image_embedding: empty image bytes")
        return None
    requester = session or requests
    url = f"{_LLM_API_BASE}/embeddings"
    try:
        data_uri = (
            "data:"
            + (mime or "application/octet-stream")
            + ";base64,"
            + base64.b64encode(image_bytes).decode("ascii")
        )
        payload = {"model": _LLM_EMBED_MODEL, "input": data_uri}
        resp = _post_respecting_429(
            requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT)
        )
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning(
                "LLM image embedding API returned error: %s", data.get("error")
            )
            return None
        return data["data"][0]["embedding"]
    except Exception:
        logger.warning("get_image_embedding failed", exc_info=True)
        return None


def describe_image(image_bytes, mime, session=None):
    """
    Input:
        image_bytes - bytes, raw image content
        mime        - str, image MIME type
        session     - optional requests.Session for injection in tests
    Output:
        str description, or None when the image is empty or the API fails
    Details:
        POSTs one image to {LLM_API_BASE}/chat/completions with CAPTION_MODEL
        and asks for a search-oriented description: objects, setting, and any
        visible text. The description becomes the image document's text, so
        keyword search can find the image and screen readers get a label.
    """
    if not image_bytes:
        logger.warning("describe_image: empty image bytes")
        return None
    requester = session or requests
    url = f"{_LLM_API_BASE}/chat/completions"
    try:
        data_uri = (
            "data:"
            + (mime or "image/png")
            + ";base64,"
            + base64.b64encode(image_bytes).decode("ascii")
        )
        payload = {
            "model": _Config.CAPTION_MODEL,
            "max_tokens": 160,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": (
                        "Describe this image for a search index and for a "
                        "screen reader. Name the main objects, the setting, "
                        "colours, and any visible text. One or two sentences."
                    )},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            }],
        }
        resp = _post_respecting_429(
            requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT)
        )
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning("LLM describe_image returned error: %s", data.get("error"))
            return None
        text = data["choices"][0]["message"]["content"]
        return text.strip() if isinstance(text, str) and text.strip() else None
    except Exception:
        logger.warning("describe_image failed", exc_info=True)
        return None


def get_image_embedding_from_url(url, session=None):
    """
    Input:
        url     - str, HTTP(S) URL of the image
        session - optional requests.Session for injection in tests
    Output:
        list[float] embedding vector, or None if fetch or embed fails
    Details:
        GETs the URL, checks Content-Type is image/*, then embeds the bytes.
        Rejects empty bodies and bodies larger than _IMAGE_MAX_BYTES.
        Returns None (no exception) on fetch, type, size, or embed failure.
    """
    requester = session or requests
    try:
        resp = requester.get(url, timeout=(_CONNECT_TIMEOUT, _TIMEOUT))
        resp.raise_for_status()
    except Exception:
        logger.warning(
            "get_image_embedding_from_url: GET failed for %s", url, exc_info=True
        )
        return None
    mime = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not mime.startswith("image/"):
        logger.warning(
            "get_image_embedding_from_url: non-image Content-Type %s for %s",
            mime,
            url,
        )
        return None
    content = resp.content
    if not content or len(content) > _IMAGE_MAX_BYTES:
        logger.warning(
            "get_image_embedding_from_url: empty or oversized body for %s", url
        )
        return None
    return get_image_embedding(content, mime, session=session)


def get_embeddings_batch(texts, session=None):
    """
    Input:
        texts   - list[str] to embed in a single request
        session - optional requests.Session for injection in tests
    Output:
        list[list[float]] in the same order as texts, or None if the batch
        request fails (caller should fall back to per-text get_embedding)
    Details:
        Sends all texts as one OpenAI-style `input` list to cut HTTP overhead.
        Returns None on any failure or shape mismatch. Not every backend
        accepts batched input, so callers must degrade to single-item calls.
        Each text must already fit the model token limit.
    """
    if not texts:
        return []
    requester = session or requests
    url = f"{_LLM_API_BASE}/embeddings"
    payload = {"model": _LLM_EMBED_MODEL, "input": texts}
    try:
        resp = _post_respecting_429(requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT))
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning("LLM batch embedding API returned error: %s", data.get("error"))
            return None
        items = data.get("data", [])
        if len(items) != len(texts):
            logger.warning(
                "get_embeddings_batch: expected %d embeddings, got %d — falling back",
                len(texts), len(items),
            )
            return None
        # Preserve input order via the response index when the backend sets it.
        ordered = sorted(items, key=lambda it: it.get("index", 0))
        return [it["embedding"] for it in ordered]
    except Exception:
        logger.warning("get_embeddings_batch failed", exc_info=True)
        return None


def get_cpu_embedding(text):
    """
    Input:  text - str, the text to embed
    Output: list[float] embedding vector, or None when disabled or on failure
    Details:
        CPU-based fallback for get_embedding() when the LLM API is unreachable.
        Only active when CPU_EMBED_FALLBACK=true in config.ini [llm]. Requires
        sentence-transformers to be installed (see requirements-cpu-fallback.txt).
        Lazy-loads nomic-ai/nomic-embed-text-v1 on first call (~274 MB download,
        cached in ~/.cache/huggingface/hub).
        Thread-safe: uses a double-checked lock so only one thread loads the model.
    """
    from flask_app.config import Config
    if not Config.CPU_EMBED_FALLBACK:
        return None

    global _cpu_model
    if _cpu_model is None:
        with _cpu_model_lock:
            if _cpu_model is None:
                try:
                    from sentence_transformers import SentenceTransformer
                    _cpu_model = SentenceTransformer(
                        _CPU_EMBED_MODEL, trust_remote_code=True
                    )
                except ImportError:
                    logger.warning(
                        "get_cpu_embedding: sentence-transformers not installed. "
                        "Install requirements-cpu-fallback.txt or set cpu_fallback=false in config.ini"
                    )
                    return None
                except Exception:
                    logger.warning(
                        "get_cpu_embedding: failed to load %s", _CPU_EMBED_MODEL, exc_info=True
                    )
                    return None
    try:
        return _cpu_model.encode(text).tolist()
    except Exception:
        logger.warning("get_cpu_embedding: encode failed", exc_info=True)
        return None


def _record_chat(ok, detail):
    """
    Input: ok - bool; detail - short text
    Output: None
    Details:
        Records the last chat-model outcome for the admin panel. Import is
        local so llm.py keeps no import cycle with the status store.
    """
    try:
        from flask_app.services import llm_status
        llm_status.record("chat", ok, detail)
    except Exception:
        logger.warning("could not record chat status", exc_info=True)


def generate_summary(context_chunks, query, session=None, db_session=None):
    """
    Input:
        context_chunks - list[str], document chunks retrieved by vector search
        query          - str, the user's original search query
        session        - optional requests.Session for injection in tests
        db_session     - optional SQLAlchemy session for _get_llm_settings injection
    Output:
        str summary, or None if the LLM API is unreachable
    Details:
        Reads gen_model and summary_template from system_settings (via
        _get_llm_settings) with env-var fallback.  Formats the template with
        {context} and {query} substitution and sends a single user message.
        Returns None (no exception) when the endpoint is unreachable.
    """
    settings = _get_llm_settings(db_session=db_session)
    requester = session or requests
    url = f"{_LLM_API_BASE}/chat/completions"
    context = "\n\n".join(context_chunks)
    prompt = settings["summary_template"].format(context=context, query=query)
    messages = [{"role": "user", "content": prompt}]
    payload = {"model": settings["gen_model"], "messages": messages}
    try:
        resp = _post_respecting_429(requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT))
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning("LLM generate_summary API returned error: %s", data.get("error"))
            _record_chat(False, "AI summary returned an error")
            return None
        _record_chat(True, "AI summary answered")
        return data["choices"][0]["message"]["content"]
    except Exception:
        logger.warning("generate_summary failed", exc_info=True)
        _record_chat(False, "AI summary request failed")
        return None


def rewrite_query(raw_query, session=None):
    """
    Input:
        raw_query - str, the user's raw natural-language query
        session   - optional requests.Session for injection in tests
    Output:
        str - rewritten terse search query, or raw_query unchanged on any failure
    Details:
        POSTs to {LLM_API_BASE}/chat/completions using the rewrite_model from
        _get_llm_settings. The system prompt instructs the model to strip
        conversational preamble and return only a concise 2-6 word search query.
        Always returns a usable string. Falls back to raw_query on connection
        error, HTTP error, empty response, or any other exception.
    """
    settings = _get_llm_settings()
    requester = session or requests
    url = f"{_LLM_API_BASE}/chat/completions"
    messages = [
        {
            "role": "system",
            "content": (
                "You are a search query optimizer. Rewrite the user's input as a "
                "concise search query of 2-6 words. Remove conversational preamble, "
                "filler, and politeness. Preserve the core intent. Return ONLY the "
                "rewritten query — no explanation, no leading/trailing punctuation."
            ),
        },
        {"role": "user", "content": raw_query},
    ]
    payload = {"model": settings["rewrite_model"], "messages": messages}
    try:
        resp = _post_respecting_429(requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT))
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning("LLM rewrite_query API returned error: %s", data.get("error"))
            return raw_query
        rewritten = data["choices"][0]["message"]["content"].strip()
        if not rewritten:
            return raw_query
        return rewritten
    except Exception:
        logger.warning("rewrite_query failed", exc_info=True)
        return raw_query


def generate_keywords(query, context_chunks, session=None):
    """
    Input:
        query          - str, the user's original search query
        context_chunks - list[str], document text from vector search results
        session        - optional requests.Session for injection in tests
    Output:
        list[str] of 4-6 related search terms, or [] if the LLM API is unreachable
    Details:
        Asks the generative model to suggest related search queries the user
        could try to explore the topic further. Returns plain terms only.
        No bullets, numbers, or explanation. Empty lines and duplicates are
        removed. Falls back to [] without raising.
    """
    settings = _get_llm_settings()
    requester = session or requests
    url = f"{_LLM_API_BASE}/chat/completions"
    context = "\n\n".join(context_chunks[:3]) if context_chunks else ""
    messages = [
        {
            "role": "system",
            "content": (
                "You are a search assistant. Your only job is to suggest related "
                "search terms. Return ONLY the terms themselves — no numbers, "
                "no bullets, no explanation. One term per line. 2-4 words each. "
                "Maximum 6 terms."
            ),
        },
        {
            "role": "user",
            "content": (
                f'The user searched for: "{query}"\n\n'
                f"Context from results:\n{context}\n\n"
                "Suggest 5 related search terms:"
            ),
        },
    ]
    payload = {"model": settings["rewrite_model"], "messages": messages}
    try:
        resp = _post_respecting_429(requester, url, payload, timeout=(_CONNECT_TIMEOUT, _TIMEOUT))
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            logger.warning("LLM generate_keywords API returned error: %s", data.get("error"))
            _record_chat(False, "suggested searches returned an error")
            return []
        raw = data["choices"][0]["message"]["content"]
        seen = set()
        chips = []
        for line in raw.splitlines():
            term = line.strip().lstrip("-•*0123456789.) ")
            if term and term.lower() != query.lower() and term not in seen:
                seen.add(term)
                chips.append(term)
            if len(chips) >= 6:
                break
        _record_chat(True, "suggested searches answered")
        return chips
    except Exception:
        logger.warning("generate_keywords failed", exc_info=True)
        _record_chat(False, "suggested searches request failed")
        return []


if __name__ == "__main__":
    pass
