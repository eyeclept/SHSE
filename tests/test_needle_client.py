"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for the Epic 38 Needle gate/tool-call pipeline HTTP client
    (flask_app/services/needle_client.py). All HTTP calls are mocked with
    unittest.mock.patch. No real network requests are made, and no live
    Needle container is required to run these tests.
"""
# Imports
import logging
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from flask_app.services import needle_client
from flask_app.services.needle_client import classify, is_needle_available

# Globals
logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def _reset_avail_cache():
    """is_needle_available() caches per-process. Reset before and after every
    test so results do not leak across tests."""
    needle_client._avail_cache["available"] = None
    needle_client._avail_cache["checked_at"] = 0.0
    yield
    needle_client._avail_cache["available"] = None
    needle_client._avail_cache["checked_at"] = 0.0


def _enabled_config():
    cfg = MagicMock()
    cfg.NEEDLE_ENABLED = True
    cfg.NEEDLE_API_BASE = "http://needle.test:8791"
    return cfg


def _make_ok_response(tool, args):
    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.json.return_value = {"tool": tool, "args": args}
    mock_resp.raise_for_status = MagicMock()
    return mock_resp


# ── is_needle_available ──────────────────────────────────────────────────────

def test_available_false_when_disabled():
    cfg = _enabled_config()
    cfg.NEEDLE_ENABLED = False
    with patch("flask_app.config.Config", cfg):
        assert is_needle_available() is False


def test_available_false_when_no_api_base():
    cfg = _enabled_config()
    cfg.NEEDLE_API_BASE = ""
    with patch("flask_app.config.Config", cfg):
        assert is_needle_available() is False


def test_available_true_on_200():
    cfg = _enabled_config()
    mock_resp = MagicMock(ok=True)
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=mock_resp):
        assert is_needle_available() is True


def test_available_false_on_network_error(caplog):
    cfg = _enabled_config()
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get",
               side_effect=requests.exceptions.ConnectionError("refused")):
        with caplog.at_level(logging.WARNING, logger="flask_app.services.needle_client"):
            assert is_needle_available() is False
    assert any("unreachable" in r.message for r in caplog.records)


def test_available_result_is_cached():
    cfg = _enabled_config()
    mock_resp = MagicMock(ok=True)
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=mock_resp) as mock_get:
        assert is_needle_available() is True
        assert is_needle_available() is True
    mock_get.assert_called_once()


def test_available_cache_expires():
    cfg = _enabled_config()
    mock_resp = MagicMock(ok=True)
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=mock_resp) as mock_get, \
         patch("flask_app.services.needle_client._AVAIL_TTL", 0):
        assert is_needle_available() is True
        time.sleep(0.01)
        assert is_needle_available() is True
    assert mock_get.call_count == 2


# ── classify ──────────────────────────────────────────────────────────────────

def test_classify_empty_query_returns_none_none():
    assert classify("") == (None, None)
    assert classify(None) == (None, None)


def test_classify_returns_none_when_unavailable():
    cfg = _enabled_config()
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get",
               side_effect=requests.exceptions.ConnectionError):
        assert classify("weather in Chicago") == (None, None)


def test_classify_resolves_tool_and_args():
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    classify_resp = _make_ok_response("get_weather", {"location": "Chicago"})
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post", return_value=classify_resp):
        result = classify("weather in Chicago")
    assert result == ("get_weather", {"location": "Chicago"})


def test_classify_no_card_returns_none_none():
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    classify_resp = _make_ok_response(None, None)
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post", return_value=classify_resp):
        result = classify("tell me a joke")
    assert result == (None, None)


def test_classify_timeout_returns_none_none(caplog):
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post",
               side_effect=requests.exceptions.Timeout):
        with caplog.at_level(logging.WARNING, logger="flask_app.services.needle_client"):
            result = classify("weather in Chicago")
    assert result == (None, None)
    assert any("timed out" in r.message for r in caplog.records)


def test_classify_network_error_returns_none_none(caplog):
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post",
               side_effect=requests.exceptions.ConnectionError("refused")):
        with caplog.at_level(logging.WARNING, logger="flask_app.services.needle_client"):
            result = classify("weather in Chicago")
    assert result == (None, None)
    assert any("network" in r.message.lower() for r in caplog.records)


def test_classify_bad_json_returns_none_none(caplog):
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    bad_resp = MagicMock()
    bad_resp.raise_for_status = MagicMock()
    bad_resp.json.side_effect = ValueError("not JSON")
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post", return_value=bad_resp):
        with caplog.at_level(logging.WARNING, logger="flask_app.services.needle_client"):
            result = classify("weather in Chicago")
    assert result == (None, None)


# ── card: bypass prefix ──────────────────────────────────────────────────────

def test_classify_bypass_prefix_strips_and_sets_flag():
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    classify_resp = _make_ok_response("get_weather", {"location": "Chicago"})
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post", return_value=classify_resp) as mock_post:
        result = classify("card: weather in Chicago")
    assert result == ("get_weather", {"location": "Chicago"})
    sent_payload = mock_post.call_args.kwargs["json"]
    assert sent_payload["query"] == "weather in Chicago"
    assert sent_payload["bypass_gate"] is True


def test_classify_bypass_case_insensitive_and_whitespace():
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    classify_resp = _make_ok_response("define", {"word": "ephemeral"})
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post", return_value=classify_resp) as mock_post:
        classify("CARD:   define ephemeral")
    sent_payload = mock_post.call_args.kwargs["json"]
    assert sent_payload["query"] == "define ephemeral"
    assert sent_payload["bypass_gate"] is True


def test_classify_no_bypass_sets_flag_false():
    cfg = _enabled_config()
    health_resp = MagicMock(ok=True)
    classify_resp = _make_ok_response("get_weather", {"location": "Chicago"})
    with patch("flask_app.config.Config", cfg), \
         patch("flask_app.services.needle_client._requests.get", return_value=health_resp), \
         patch("flask_app.services.needle_client._requests.post", return_value=classify_resp) as mock_post:
        classify("weather in Chicago")
    sent_payload = mock_post.call_args.kwargs["json"]
    assert sent_payload["bypass_gate"] is False


def test_classify_bypass_prefix_alone_returns_none_none():
    """"card:" with nothing after it is an empty query once stripped.
    No lookup is attempted."""
    cfg = _enabled_config()
    with patch("flask_app.config.Config", cfg):
        assert classify("card:") == (None, None)
        assert classify("card:   ") == (None, None)
