"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for the card-ranking judge HTTP client (flask_app/services/judge.py).
    HTTP calls are mocked; no judge service is required.
"""
# Imports
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests

from flask_app.services import judge
from flask_app.services.judge import is_judge_available, rank_cards

# Globals
logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def _reset_avail_cache():
    """is_judge_available() caches per process; isolate every test."""
    judge._avail_cache.update(available=None, checked_at=0.0)
    yield
    judge._avail_cache.update(available=None, checked_at=0.0)


def _config(enabled=True, base="http://judge.test:4000/v1", api_key="", model="d1-mini"):
    cfg = MagicMock()
    cfg.JUDGE_ENABLED = enabled
    cfg.LLM_API_BASE = base
    cfg.LLM_API_KEY = api_key
    cfg.JUDGE_MODEL = model
    return cfg


def _response(status=200, body=None):
    resp = MagicMock()
    resp.ok = status < 400
    resp.status_code = status
    resp.json.return_value = body or {}
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(str(status))
    return resp


def _judge_body(probs):
    return {"answers": {"card": {"type": "choice", "probabilities": probs}}}


# ── is_judge_available ───────────────────────────────────────────────────────

def test_disabled_config_never_probes():
    with patch("flask_app.config.Config", _config(enabled=False)), \
         patch.object(judge._requests, "get") as get:
        assert is_judge_available() is False
    get.assert_not_called()


def test_health_result_is_cached():
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", return_value=_response()) as get:
        assert is_judge_available() is True
        assert is_judge_available() is True
    get.assert_called_once()


def test_health_probe_strips_v1_from_api_base():
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", return_value=_response()) as get:
        assert is_judge_available() is True
    assert get.call_args.args[0] == "http://judge.test:4000/v1/models"


def test_health_probe_sends_bearer_key_when_configured():
    with patch("flask_app.config.Config", _config(api_key="sk-test")), \
         patch.object(judge._requests, "get", return_value=_response()) as get:
        assert is_judge_available() is True
    assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer sk-test"}


def test_unreachable_service_is_unavailable_and_logged(caplog):
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", side_effect=requests.exceptions.ConnectionError("refused")), \
         caplog.at_level(logging.WARNING, logger="flask_app.services.judge"):
        assert is_judge_available() is False
    assert any("unreachable" in r.message for r in caplog.records)


# ── rank_cards ───────────────────────────────────────────────────────────────

def test_rank_orders_candidates_by_probability_and_sends_only_candidates():
    body = _judge_body({"calculator": 0.2, "unit_converter": 0.8})
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", return_value=_response()), \
         patch.object(judge._requests, "post", return_value=_response(body=body)) as post:
        assert rank_cards("30 c in f", ["calculator", "unit_converter"]) == ["unit_converter", "calculator"]
    assert post.call_args.args[0] == "http://judge.test:4000/v1/systemone"
    body_sent = post.call_args.kwargs["json"]
    assert body_sent["model"] == "d1-mini"
    criteria = body_sent["questions"]["card"]["criteria"]
    assert set(criteria) == {"calculator", "unit_converter"}


def test_rank_uses_configured_model():
    body = _judge_body({"calculator": 0.9, "weather": 0.1})
    with patch("flask_app.config.Config", _config(model="OtherModel")), \
         patch.object(judge._requests, "get", return_value=_response()), \
         patch.object(judge._requests, "post", return_value=_response(body=body)) as post:
        assert rank_cards("q", ["calculator", "weather"]) == ["calculator", "weather"]
    assert post.call_args.kwargs["json"]["model"] == "OtherModel"


def test_rank_needs_two_candidates_and_skips_network():
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "post") as post:
        assert rank_cards("2+2", ["calculator"]) is None
    post.assert_not_called()


def test_rank_returns_none_when_disabled_without_probe():
    with patch("flask_app.config.Config", _config(enabled=False)), \
         patch.object(judge._requests, "get") as get, \
         patch.object(judge._requests, "post") as post:
        assert rank_cards("q", ["calculator", "weather"]) is None
    get.assert_not_called()
    post.assert_not_called()


@pytest.mark.parametrize("failure", [
    requests.exceptions.Timeout("slow"),
    requests.exceptions.ConnectionError("down"),
])
def test_rank_returns_none_on_network_failure(failure):
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", return_value=_response()), \
         patch.object(judge._requests, "post", side_effect=failure):
        assert rank_cards("q", ["calculator", "weather"]) is None


def test_rank_returns_none_on_http_error():
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", return_value=_response()), \
         patch.object(judge._requests, "post", return_value=_response(status=503)):
        assert rank_cards("q", ["calculator", "weather"]) is None


def test_rank_returns_none_when_a_candidate_is_missing_from_response():
    body = _judge_body({"calculator": 0.9})
    with patch("flask_app.config.Config", _config()), \
         patch.object(judge._requests, "get", return_value=_response()), \
         patch.object(judge._requests, "post", return_value=_response(body=body)):
        assert rank_cards("q", ["calculator", "weather"]) is None
