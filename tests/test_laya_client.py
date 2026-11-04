"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for the Laya service HTTP client (flask_app/services/laya_client.py).
    HTTP calls are mocked; no Laya service is required.
"""
# Imports
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests

from flask_app.services import laya_client
from flask_app.services.laya_client import is_laya_available, rank_cards

# Globals
logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def _reset_avail_cache():
    """is_laya_available() caches per process; isolate every test."""
    laya_client._avail_cache.update(available=None, checked_at=0.0)
    yield
    laya_client._avail_cache.update(available=None, checked_at=0.0)


def _config(enabled=True, base="http://laya.test:11434"):
    cfg = MagicMock()
    cfg.LAYA_ENABLED = enabled
    cfg.LAYA_API_BASE = base
    return cfg


def _response(status=200, body=None):
    resp = MagicMock()
    resp.ok = status < 400
    resp.status_code = status
    resp.json.return_value = body or {}
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(str(status))
    return resp


def _laya_body(probs):
    return {"answers": {"card": {"type": "choice", "probabilities": probs}}}


# ── is_laya_available ────────────────────────────────────────────────────────

def test_disabled_config_never_probes():
    with patch("flask_app.config.Config", _config(enabled=False)), \
         patch.object(laya_client._requests, "get") as get:
        assert is_laya_available() is False
    get.assert_not_called()


def test_health_result_is_cached():
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "get", return_value=_response()) as get:
        assert is_laya_available() is True
        assert is_laya_available() is True
    get.assert_called_once()


def test_unreachable_service_is_unavailable_and_logged(caplog):
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "get", side_effect=requests.exceptions.ConnectionError("refused")), \
         caplog.at_level(logging.WARNING, logger="flask_app.services.laya_client"):
        assert is_laya_available() is False
    assert any("unreachable" in r.message for r in caplog.records)


# ── rank_cards ───────────────────────────────────────────────────────────────

def test_rank_orders_candidates_by_probability_and_sends_only_candidates():
    body = _laya_body({"calculator": 0.2, "unit_converter": 0.8})
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "get", return_value=_response()), \
         patch.object(laya_client._requests, "post", return_value=_response(body=body)) as post:
        assert rank_cards("30 c in f", ["calculator", "unit_converter"]) == ["unit_converter", "calculator"]
    body_sent = post.call_args.kwargs["json"]
    assert body_sent["model"] == "laya"
    criteria = body_sent["questions"]["card"]["criteria"]
    assert set(criteria) == {"calculator", "unit_converter"}


def test_rank_needs_two_candidates_and_skips_network():
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "post") as post:
        assert rank_cards("2+2", ["calculator"]) is None
    post.assert_not_called()


@pytest.mark.parametrize("failure", [
    requests.exceptions.Timeout("slow"),
    requests.exceptions.ConnectionError("down"),
])
def test_rank_returns_none_on_network_failure(failure):
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "get", return_value=_response()), \
         patch.object(laya_client._requests, "post", side_effect=failure):
        assert rank_cards("q", ["calculator", "weather"]) is None


def test_rank_returns_none_on_http_error():
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "get", return_value=_response()), \
         patch.object(laya_client._requests, "post", return_value=_response(status=503)):
        assert rank_cards("q", ["calculator", "weather"]) is None


def test_rank_returns_none_when_a_candidate_is_missing_from_response():
    body = _laya_body({"calculator": 0.9})
    with patch("flask_app.config.Config", _config()), \
         patch.object(laya_client._requests, "get", return_value=_response()), \
         patch.object(laya_client._requests, "post", return_value=_response(body=body)):
        assert rank_cards("q", ["calculator", "weather"]) is None
