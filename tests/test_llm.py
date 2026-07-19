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

import pytest

from flask_app.services.llm import get_embedding, generate_summary, rewrite_query

# Globals


# Functions
class _FakeRedis:
    """Minimal in-memory stand-in for redis.Redis's get/setex, used to exercise
    cached_json's real (non-TESTING-bypassed) read-through path. Same pattern
    as tests/test_search_service.py's _FakeRedis."""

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
    vector = [0.1] * 768
    session = _mock_session({"data": [{"embedding": vector}]})
    result = get_embedding("test text", session=session)
    assert isinstance(result, list)
    assert len(result) == 768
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
        Regression test for the Set-10 efficiency fix — a single search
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


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
