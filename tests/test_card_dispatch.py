"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Regression tests for answer-card routing: deterministic extractors
    (card_extractors.py) and the inline dispatcher (inline.py).

    tests/fixtures/card_queries.json was written alongside the extractors.
    tests/fixtures/card_queries_holdout.json was written separately, without
    access to the extractor code, then used to find phrasing gaps. Both hold
    real-world phrasings plus hard negatives that share card vocabulary but
    want ordinary search results; every negative must yield no card.
"""
# Imports
import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from flask_app.services import inline
from flask_app.services.calculator_cards import evaluate_expression
from flask_app.services.card_extractors import EXTRACTORS
from flask_app.services.unit_converter_cards import convert_units

# Globals
logger = logging.getLogger(__name__)

_FIXTURES = Path(__file__).parent / "fixtures"
_ROWS = [
    row
    for name in ("card_queries.json", "card_queries_holdout.json")
    for row in json.loads((_FIXTURES / name).read_text())
]
_ORDER = ["definition", "translation", "datetime", "calculator", "unit_converter", "weather"]

# Deliberately unsupported: a bare word or "explain X" is an ordinary search
# far more often than a dictionary request.
_UNSUPPORTED = {"explain sonder", "laconic", "pulchritude"}


def _route(q):
    """Return (first matching card or "none", its args)."""
    for name in _ORDER:
        args = EXTRACTORS[name](q)
        if args is not None:
            return name, args
    return "none", None


def _args_match(card, args, expected):
    """Compare extracted args with the fixture's expected args."""
    if card == "definition":
        return args["word"] == expected["word"]
    if card == "translation":
        return args["target_lang"] == expected["target_lang"] and args["text"] == expected.get("text", args["text"])
    if card == "datetime":
        return (args["intent"] == expected["intent"]
                and args.get("year", expected.get("year")) == expected.get("year", args.get("year"))
                and ("date" not in expected or str(args.get("date")) == expected["date"]))
    if card == "calculator":
        return evaluate_expression(args["expression"])["result"] == expected["result"]
    if card == "unit_converter":
        to_text = convert_units(args["value"], args["from_unit"], args["to_unit"])["to"]
        if "to_contains" in expected:
            return expected["to_contains"] in to_text
        got = float(to_text.split()[0].replace("\u00b0", ""))
        return abs(got - float(expected["result"])) <= max(1e-3, abs(float(expected["result"])) * 1e-3)
    return True


def _param(row):
    marks = []
    if row["q"] in _UNSUPPORTED:
        marks.append(pytest.mark.xfail(strict=True, reason="intentionally unsupported phrasing"))
    return pytest.param(row, marks=marks, id=row["q"])


# ── Extractor routing over the fixture queries ───────────────────────────────

@pytest.mark.parametrize("row", [_param(r) for r in _ROWS])
def test_extractors_route_fixture_query(row):
    card, args = _route(row["q"])
    assert card == row["card"]
    if card != "none":
        assert _args_match(card, args, row.get("args") or {}), args



# ── Dispatcher behaviour ─────────────────────────────────────────────────────

def _fake(name, args):
    return lambda q: args


def test_single_candidate_renders_without_calling_laya():
    with patch.object(inline.laya_client, "rank_cards") as rank:
        card, ctx = inline.build_inline_card("what is 12 times 8")
    rank.assert_not_called()
    assert card["type"] == "calculator"
    assert card["body"] == "12 * 8 = 96"


def test_no_candidate_returns_none_without_calling_laya():
    with patch.object(inline.laya_client, "rank_cards") as rank:
        assert inline.build_inline_card("sunny day real estate band") == (None, None)
    rank.assert_not_called()


def test_multiple_candidates_follow_laya_order():
    extractors = {n: (lambda q: None) for n in _ORDER}
    extractors["calculator"] = lambda q: {"expression": "2+2"}
    extractors["unit_converter"] = lambda q: {"value": 1.0, "from_unit": "km", "to_unit": "m"}
    with patch.dict(inline.EXTRACTORS, extractors), \
         patch.object(inline.laya_client, "rank_cards", return_value=["unit_converter", "calculator"]) as rank:
        card, _ = inline.build_inline_card("ambiguous")
    rank.assert_called_once_with("ambiguous", ["calculator", "unit_converter"])
    assert card["type"] == "unit_converter"


def test_multiple_candidates_use_default_order_when_laya_unavailable():
    extractors = {n: (lambda q: None) for n in _ORDER}
    extractors["calculator"] = lambda q: {"expression": "2+2"}
    extractors["unit_converter"] = lambda q: {"value": 1.0, "from_unit": "km", "to_unit": "m"}
    with patch.dict(inline.EXTRACTORS, extractors), \
         patch.object(inline.laya_client, "rank_cards", return_value=None):
        card, _ = inline.build_inline_card("ambiguous")
    assert card["type"] == "calculator"


def test_renderer_without_result_falls_through_to_next_candidate():
    extractors = {n: (lambda q: None) for n in _ORDER}
    extractors["weather"] = lambda q: {}
    extractors["calculator"] = lambda q: {"expression": "2+2"}
    with patch.dict(inline.EXTRACTORS, extractors), \
         patch.object(inline.laya_client, "rank_cards", return_value=["weather", "calculator"]), \
         patch.dict(inline._RENDERERS, {"weather": lambda args: (None, None)}):
        card, _ = inline.build_inline_card("ambiguous")
    assert card["type"] == "calculator"


def test_raising_extractor_is_logged_and_skipped(caplog):
    def boom(q):
        raise RuntimeError("bad pattern")
    with patch.dict(inline.EXTRACTORS, {"definition": boom}), \
         caplog.at_level(logging.WARNING, logger="flask_app.services.inline"):
        card, _ = inline.build_inline_card("2 + 3")
    assert card["type"] == "calculator"
    assert any("definition" in r.message for r in caplog.records)


# ── Extractor boundaries not covered by the fixtures ─────────────────────────

@pytest.mark.parametrize("q", ["2024-01-15", "1-800-555-0199", "3-2-1"])
def test_calculator_rejects_dash_separated_numbers(q):
    assert EXTRACTORS["calculator"](q) is None


def test_translation_rejects_non_language_target():
    assert EXTRACTORS["translation"]("boiling point in celsius") is None


def test_unit_converter_rejects_cross_family_units():
    assert EXTRACTORS["unit_converter"]("5 km to pounds") is None


def test_unit_converter_reads_ounces_against_volume_as_fluid_ounces():
    assert EXTRACTORS["unit_converter"]("2 cups to ounces") == {
        "value": 2.0, "from_unit": "cup", "to_unit": "fluid ounce",
    }
