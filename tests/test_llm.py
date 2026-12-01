"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for flask_app/services/llm.py.
    All tests use a mock session; no live LLM API required.
"""
# Imports
from unittest.mock import MagicMock, patch
import base64

import pytest

from flask_app.services.llm import (
    get_embedding,
    get_image_embedding,
    get_image_embedding_from_url,
    generate_summary,
    rewrite_query,
)

# Globals


# Functions
class _FakeRedis:
    """Minimal in-memory stand-in for redis.Redis get/setex. Exercises
    cached_json real (non-TESTING-bypassed) read-through path. Same pattern
    as tests/test_search_service.py _FakeRedis."""

    def __init__(self):
        self._store = {}

    def get(self, key):
        return self._store.get(key)

    def setex(self, key, ttl, value):
        self._store[key] = value.encode() if isinstance(value, str) else value


def _mock_session(json_body, status_code=200, raise_exc=None):
    """
    Input:
        json_body   - dict to return from resp.json()
        status_code - int HTTP status
        raise_exc   - if set, post() raises this exception instead
    Output:
        MagicMock requests.Session
    Details:
        Builds a minimal mock that satisfies the call pattern in llm.py.
    """
    session = MagicMock()
    if raise_exc:
        session.post.side_effect = raise_exc
        return session
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body
    if status_code >= 400:
        resp.raise_for_status.side_effect = Exception(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    session.post.return_value = resp
    return session


def test_embedding_returns_vector():
    """
    Input: None
    Output: None
    Details:
        get_embedding returns a float list of the expected dimension.
    """
    vector = [0.1] * 2048
    session = _mock_session({"data": [{"embedding": vector}]})
    result = get_embedding("test text", session=session)
    assert isinstance(result, list)
    assert len(result) == 2048
    assert result[0] == pytest.approx(0.1)


def test_embedding_returns_none_on_connection_error():
    """
    Input: None
    Output: None
    Details:
        get_embedding returns None (no exception) when endpoint is unreachable.
    """
    session = _mock_session({}, raise_exc=ConnectionError("refused"))
    result = get_embedding("test text", session=session)
    assert result is None


def test_embedding_returns_none_on_http_error():
    """
    Input: None
    Output: None
    Details:
        get_embedding returns None when the server returns 4xx/5xx.
    """
    session = _mock_session({}, status_code=503)
    result = get_embedding("test text", session=session)
    assert result is None


def test_embedding_returns_none_on_error_field():
    """
    Input: None
    Output: None
    Details:
        get_embedding returns None when the response body contains an error field.
    """
    session = _mock_session({"error": {"message": "model not found"}})
    result = get_embedding("test text", session=session)
    assert result is None


def test_image_embedding_returns_vector():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding returns a 2048-float vector and posts a Data URI.
    """
    vector = [0.1] * 2048
    image_bytes = b"\x89PNG\r\n\x1a\n"
    session = _mock_session({"data": [{"embedding": vector}]})
    result = get_image_embedding(image_bytes, "image/png", session=session)
    assert isinstance(result, list)
    assert len(result) == 2048
    assert result[0] == pytest.approx(0.1)
    expected = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    assert session.post.call_args.kwargs["json"]["input"] == expected


def test_image_embedding_returns_none_on_connection_error():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding returns None when the endpoint is unreachable.
    """
    session = _mock_session({}, raise_exc=ConnectionError("refused"))
    result = get_image_embedding(b"png", "image/png", session=session)
    assert result is None


def test_image_embedding_returns_none_on_http_error():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding returns None when the server returns HTTP 500.
    """
    session = _mock_session({}, status_code=500)
    result = get_image_embedding(b"png", "image/png", session=session)
    assert result is None


def test_image_embedding_returns_none_on_error_field():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding returns None when the body has an error field.
    """
    session = _mock_session({"error": {"message": "model not found"}})
    result = get_image_embedding(b"png", "image/png", session=session)
    assert result is None


def test_image_embedding_returns_none_for_empty_bytes():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding returns None for empty bytes and does not POST.
    """
    session = _mock_session({"data": [{"embedding": [0.1] * 2048}]})
    result = get_image_embedding(b"", "image/png", session=session)
    assert result is None
    session.post.assert_not_called()


def test_image_embedding_from_url_gets_then_posts():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding_from_url GETs the URL then POSTs the embedding.
    """
    vector = [0.1] * 2048
    image_bytes = b"\x89PNG\r\n\x1a\n"
    image_url = "http://example.test/a.png"
    session = _mock_session({"data": [{"embedding": vector}]})
    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.raise_for_status.return_value = None
    get_resp.headers = {"Content-Type": "image/png"}
    get_resp.content = image_bytes
    session.get.return_value = get_resp
    result = get_image_embedding_from_url(image_url, session=session)
    assert isinstance(result, list)
    assert len(result) == 2048
    session.get.assert_called()
    assert session.get.call_args.args[0] == image_url
    session.post.assert_called()


def test_image_embedding_from_url_skips_non_image_content_type():
    """
    Input: None
    Output: None
    Details:
        Returns None for text/html and does not call the embeddings endpoint.
    """
    session = _mock_session({"data": [{"embedding": [0.1] * 2048}]})
    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.raise_for_status.return_value = None
    get_resp.headers = {"Content-Type": "text/html"}
    get_resp.content = b"<html></html>"
    session.get.return_value = get_resp
    result = get_image_embedding_from_url(
        "http://example.test/page", session=session
    )
    assert result is None
    session.post.assert_not_called()


def test_image_embedding_from_url_returns_none_when_get_raises():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding_from_url returns None when GET raises.
    """
    session = _mock_session({"data": [{"embedding": [0.1] * 2048}]})
    session.get.side_effect = ConnectionError("refused")
    result = get_image_embedding_from_url(
        "http://example.test/a.png", session=session
    )
    assert result is None
    session.post.assert_not_called()


def test_image_embedding_from_url_returns_none_when_content_empty():
    """
    Input: None
    Output: None
    Details:
        get_image_embedding_from_url returns None when the GET body is empty.
    """
    session = _mock_session({"data": [{"embedding": [0.1] * 2048}]})
    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.raise_for_status.return_value = None
    get_resp.headers = {"Content-Type": "image/png"}
    get_resp.content = b""
    session.get.return_value = get_resp
    result = get_image_embedding_from_url(
        "http://example.test/a.png", session=session
    )
    assert result is None
    session.post.assert_not_called()



def test_summary_returns_string():
    """
    Input: None
    Output: None
    Details:
        generate_summary returns a non-empty string on success.
    """
    body = {"choices": [{"message": {"content": "This is the summary."}}]}
    session = _mock_session(body)
    result = generate_summary(["chunk one", "chunk two"], "what is x?", session=session)
    assert isinstance(result, str)
    assert len(result) > 0


def test_summary_returns_none_on_connection_error():
    """
    Input: None
    Output: None
    Details:
        generate_summary returns None (no exception) when endpoint unreachable.
    """
    session = _mock_session({}, raise_exc=ConnectionError("refused"))
    result = generate_summary(["chunk"], "query", session=session)
    assert result is None


def test_summary_returns_none_on_error_field():
    """
    Input: None
    Output: None
    Details:
        generate_summary returns None when the response contains an error field.
    """
    session = _mock_session({"error": {"message": "quota exceeded"}})
    result = generate_summary(["chunk"], "query", session=session)
    assert result is None


def test_rewrite_query_returns_model_response():
    """
    Input: None
    Output: None
    Details:
        rewrite_query returns the model's stripped response on success.
    """
    body = {"choices": [{"message": {"content": "  server config  "}}]}
    session = _mock_session(body)
    result = rewrite_query("please tell me about how to configure a server", session=session)
    assert result == "server config"


def test_rewrite_query_returns_raw_on_connection_failure():
    """
    Input: None
    Output: None
    Details:
        rewrite_query returns raw_query unchanged when the endpoint is unreachable.
    """
    session = _mock_session({}, raise_exc=ConnectionError("refused"))
    raw = "please find me server info"
    result = rewrite_query(raw, session=session)
    assert result == raw


def test_rewrite_query_returns_raw_on_empty_response():
    """
    Input: None
    Output: None
    Details:
        rewrite_query returns raw_query when the model returns an empty string.
    """
    body = {"choices": [{"message": {"content": "   "}}]}
    session = _mock_session(body)
    raw = "what is dns"
    result = rewrite_query(raw, session=session)
    assert result == raw


def test_rewrite_query_returns_raw_on_error_field():
    """
    Input: None
    Output: None
    Details:
        rewrite_query returns raw_query when the response body contains an error field.
    """
    session = _mock_session({"error": {"message": "model not found"}})
    raw = "show me all containers"
    result = rewrite_query(raw, session=session)
    assert result == raw


def test_get_llm_settings_falls_back_to_env_vars():
    """
    Input:  no Flask app context (DB unavailable)
    Output: dict with env-var defaults, no exception raised
    Details:
        Patches services.cache.get_redis with an in-memory fake so the cache
        wrapper's real (non-TESTING-bypassed) path runs deterministically
        without touching production Redis.
    """
    from flask_app.services.llm import _get_llm_settings, _DEFAULT_SUMMARY_TEMPLATE
    with patch("flask_app.services.cache.get_redis", return_value=_FakeRedis()):
        result = _get_llm_settings()
    assert "gen_model" in result
    assert "embed_model" in result
    assert "summary_template" in result
    assert result["summary_template"] == _DEFAULT_SUMMARY_TEMPLATE


def test_get_llm_settings_caches_across_calls():
    """
    Input:  _get_llm_settings() called twice with no db_session, real (fake)
            Redis read-through path
    Output: the DB is queried only once; both calls return the same dict
    Details:
        Regression test for the Set-10 efficiency fix. A single search
        request can call _get_llm_settings() up to three times (rewrite_query,
        generate_summary, generate_keywords). Caching the result means only
        the first call reaches the DB.
    """
    from flask_app.services.llm import _get_llm_settings

    mock_row = MagicMock()
    mock_row.key = "llm.gen_model"
    mock_row.value = "custom-model"

    mock_session = MagicMock()
    mock_session.query.return_value.filter.return_value = [mock_row]

    with patch("flask_app.services.cache.get_redis", return_value=_FakeRedis()), \
         patch("flask_app.db.session", mock_session):
        first = _get_llm_settings()
        second = _get_llm_settings()

    assert first == second
    assert first["gen_model"] == "custom-model"
    assert mock_session.query.call_count == 1


def test_get_llm_settings_reads_from_db_session():
    """
    Input:  mock db_session returning a SystemSetting row
    Output: dict with value from DB, not env var
    """
    from flask_app.services.llm import _get_llm_settings
    from unittest.mock import MagicMock

    mock_row = MagicMock()
    mock_row.key = "llm.gen_model"
    mock_row.value = "custom-model"

    # _get_llm_settings now fetches all keys in one query: query(...).filter(...)
    mock_session = MagicMock()
    mock_session.query.return_value.filter.return_value = [mock_row]

    result = _get_llm_settings(db_session=mock_session)
    assert result["gen_model"] == "custom-model"


def test_generate_summary_uses_db_template():
    """
    Input:  mock db_session with a custom summary_template
    Output: generate_summary sends the formatted template as the prompt
    """
    custom_template = "Context: {context}\nQ: {query}\nA:"
    mock_row = MagicMock()
    mock_row.value = custom_template

    def _get(model_cls, key):
        if key == "llm.summary_template":
            return mock_row
        if key == "llm.gen_model":
            m = MagicMock()
            m.value = "testmodel"
            return m
        return None

    mock_db_session = MagicMock()
    mock_db_session.get.side_effect = _get

    captured = {}

    def _fake_post(url, json=None, timeout=None):
        captured["payload"] = json
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = lambda: None
        resp.json.return_value = {"choices": [{"message": {"content": "answer"}}]}
        return resp

    http_session = MagicMock()
    http_session.post.side_effect = _fake_post

    result = generate_summary(
        ["chunk one"], "my query",
        session=http_session, db_session=mock_db_session,
    )

    assert result == "answer"
    prompt = captured["payload"]["messages"][0]["content"]
    assert "chunk one" in prompt
    assert "my query" in prompt


def _resp(status_code, json_body=None, headers=None):
    """
    Input:  status_code - int HTTP status; json_body - dict for resp.json();
            headers - dict of response headers (e.g. Retry-After)
    Output: MagicMock standing in for a single requests.Response
    Details:
        Companion to _mock_session, but returns one Response object directly
        so a test can chain several of them via session.post.side_effect —
        needed to exercise the 429-then-retry sequence.
    """
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_body or {}
    if status_code >= 400:
        resp.raise_for_status.side_effect = Exception(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def test_get_embedding_retries_once_on_429_then_succeeds():
    """
    Input:  first post() returns 429 with Retry-After: 0.01, second post()
            returns 200 with a valid embedding
    Output: get_embedding waits (bounded, honoring Retry-After) then returns
            the embedding from the successful retry
    Details:
        Regression test for GpuBroker-Proxy's admission-signaling contract:
        a 429 with Retry-After means "GPU busy, retry me", distinct from a
        connection failure — must not be treated identically to a dead host.
    """
    vector = [0.2] * 2048
    busy = _resp(429, headers={"Retry-After": "0.01"})
    ok = _resp(200, json_body={"data": [{"embedding": vector}]})
    session = MagicMock()
    session.post.side_effect = [busy, ok]

    with patch("flask_app.services.llm.time.sleep") as mock_sleep:
        result = get_embedding("test text", session=session)

    assert result == vector
    assert session.post.call_count == 2
    mock_sleep.assert_called_once_with(0.01)


def test_get_embedding_degrades_gracefully_after_second_429():
    """
    Input:  both post() calls return 429 (GPU still busy after the one retry)
    Output: get_embedding returns None (existing degraded path); does not
            raise, and does not retry a second time (no polling loop)
    """
    busy = _resp(429, headers={"Retry-After": "0.01"})
    busy2 = _resp(429, headers={"Retry-After": "0.01"})
    session = MagicMock()
    session.post.side_effect = [busy, busy2]

    with patch("flask_app.services.llm.time.sleep"):
        result = get_embedding("test text", session=session)

    assert result is None
    assert session.post.call_count == 2


def test_post_respecting_429_caps_wait_at_max():
    """
    Input:  Retry-After header far exceeding _MAX_429_RETRY_WAIT_S
    Output: the actual sleep is capped at _MAX_429_RETRY_WAIT_S, not the
            full header value — a misbehaving/huge header must not pin a
            Flask request-handling thread open indefinitely
    """
    from flask_app.services.llm import _post_respecting_429, _MAX_429_RETRY_WAIT_S

    busy = _resp(429, headers={"Retry-After": "600"})
    ok = _resp(200, json_body={})
    session = MagicMock()
    session.post.side_effect = [busy, ok]

    with patch("flask_app.services.llm.time.sleep") as mock_sleep:
        resp = _post_respecting_429(session, "http://x/embeddings", {}, timeout=(3, 30))

    assert resp is ok
    mock_sleep.assert_called_once_with(_MAX_429_RETRY_WAIT_S)


def test_parse_retry_after_seconds_and_invalid():
    """
    Input:  a plain delta-seconds string, an unparseable string, and None
    Output: float seconds, None, None respectively
    """
    from flask_app.services.llm import _parse_retry_after

    assert _parse_retry_after("3.0") == pytest.approx(3.0)
    assert _parse_retry_after("not-a-number-or-date") is None
    assert _parse_retry_after(None) is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
