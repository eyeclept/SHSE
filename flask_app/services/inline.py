"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Inline answer card dispatcher. Two stages:
      1. Every card's deterministic extractor (card_extractors.py) tries
         to read that card's arguments from the query. A card is a
         candidate only if its extractor succeeds.
      2. With one candidate, it renders. With several, Laya
         (laya_client.rank_cards) orders them; if Laya is unavailable the
         default priority order below applies.
    The first candidate whose renderer returns a card wins.

    Default priority order: definition, translation, datetime, calculator,
    unit converter, weather.

    All renderers share the return contract (dict|None, str|None).
    Callers import build_inline_card() from this module.
"""
# Imports
import logging

from flask_app.services import laya_client
from flask_app.services.calculator_cards import render_calculator_card
from flask_app.services.card_extractors import EXTRACTORS
from flask_app.services.datetime_cards import render_datetime_card
from flask_app.services.stardict import render_definition_card
from flask_app.services.translate import render_translate_card
from flask_app.services.unit_converter_cards import render_unit_converter_card
from flask_app.services.weather_cards import render_weather_card

# Globals
logger = logging.getLogger(__name__)

_RENDERERS = {
    "definition":     render_definition_card,
    "translation":    render_translate_card,
    "datetime":       render_datetime_card,
    "calculator":     render_calculator_card,
    "unit_converter": render_unit_converter_card,
    "weather":        render_weather_card,
}
_DEFAULT_ORDER = list(_RENDERERS)


# Functions
def build_inline_card(q: str) -> tuple:
    """
    Input: q - raw search query string
    Output: (answer_card dict, ai_context str) or (None, None)
    Details:
        Runs every extractor, asks Laya to order multiple candidates, then
        renders in that order. Extractor and renderer failures are logged
        at WARNING and skipped, never raised.
    """
    if not q:
        return None, None

    candidates = {}
    for name in _DEFAULT_ORDER:
        try:
            args = EXTRACTORS[name](q)
        except Exception:
            logger.warning("card extractor '%s' raised unexpectedly", name, exc_info=True)
            continue
        if args is not None:
            candidates[name] = args

    if not candidates:
        return None, None

    order = list(candidates)
    if len(order) > 1:
        order = laya_client.rank_cards(q, order) or order

    for name in order:
        try:
            card, ctx = _RENDERERS[name](candidates[name])
        except Exception:
            logger.warning("card renderer '%s' raised unexpectedly", name, exc_info=True)
            continue
        if card is not None:
            return card, ctx

    return None, None


if __name__ == "__main__":
    pass
