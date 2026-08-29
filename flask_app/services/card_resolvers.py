"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Deterministic post-Needle shape and semantic-structure validator for tool call
    arguments. This module checks that Needle extracted arguments meet the
    syntactic and referential requirements of each tool (valid unit names,
    parseable dates, valid expression syntax, known languages, and similar).

    This is not a semantic plausibility checker. It validates structural shape
    only (for example, it rejects unknown language names, but not "super bowl"
    as a location string). Plausibility filtering is out of scope.

    Each resolve_<tool> function takes Needle extracted-args dict and returns
    a normalized dict on success, or None on any validation miss. All
    misses are logged at WARNING with enough context to trace the
    original query and tool.

    Reuses only three pieces of existing SHSE code as pure reference data:
      - calculator_cards._safe_eval: AST-whitelist evaluator (security control)
      - unit_converter_cards._find_factor, _TEMP_ALIASES, _convert_temperature:
        physical unit-conversion tables and formulas
      - translate._KNOWN_LANGUAGES: frozenset of language names
"""
# Imports
import logging
import re
from dateutil import parser as dateutil_parser
from dateutil.parser import ParserError

from flask_app.services.calculator_cards import _safe_eval
from flask_app.services.unit_converter_cards import (
    _find_factor, _TEMP_ALIASES, _convert_temperature,
)
from flask_app.services.translate import _KNOWN_LANGUAGES

# Globals
logger = logging.getLogger(__name__)


# ---- convert ----

def _normalize_unit(unit):
    """Normalize unit string: strip whitespace, lowercase, collapse spaces."""
    return " ".join(unit.strip().lower().split())


def _resolve_unit_with_plural(unit):
    """
    Try to resolve a unit name, optionally stripping trailing 's' if exact
    match fails. Returns (factor, family) or (None, None) on miss.
    """
    factor, fam = _find_factor(unit)
    if factor is not None:
        return factor, fam
    if unit.endswith("s"):
        return _find_factor(unit[:-1])
    return None, None


def resolve_convert(args):
    """
    Validate and normalize a unit conversion request.

    Input: args dict with keys: qty (float), from_unit (str), to_unit (str)
    Output: {"from": "X Y", "to": "A B"} on success, None on any miss

    Handles:
      - Temperature conversions (C/F/K)
      - Physical unit conversions (length, mass, volume, etc)
      - Ounces disambiguation: if one unit is ounce-family and the other is
        volume-family (a mismatch), retry the ounce as "fluid <ounce>" before
        giving up. This resolves queries like "2 cups to ounces" (should give
        fluid ounces, not mass) and "250 grams to ounces" (should give mass).
    """
    try:
        value = float(args["qty"])
        from_unit = _normalize_unit(args["from_unit"])
        to_unit = _normalize_unit(args["to_unit"])
    except (KeyError, ValueError, TypeError) as e:
        logger.warning("resolve_convert: failed to parse qty/units", exc_info=True)
        return None

    # Check for temperature conversion
    from_temp = _TEMP_ALIASES.get(from_unit)
    to_temp = _TEMP_ALIASES.get(to_unit)
    if from_temp or to_temp:
        if not (from_temp and to_temp):
            logger.warning(
                "resolve_convert: partial temperature alias (one found, not both)",
                extra={"from_unit": from_unit, "to_unit": to_unit}
            )
            return None
        try:
            result = _convert_temperature(value, from_temp, to_temp)
            return {"from": f"{value:g} °{from_temp}", "to": f"{result:.6g} °{to_temp}"}
        except (ValueError, ZeroDivisionError) as e:
            logger.warning("resolve_convert: temperature conversion failed", exc_info=True)
            return None

    # Physical unit conversion
    from_factor, from_fam = _resolve_unit_with_plural(from_unit)
    to_factor, to_fam = _resolve_unit_with_plural(to_unit)

    # Ounces disambiguation: if one unit is ounce-family and the other is
    # volume-family, retry the ounce unit as "fluid <ounce>" to resolve as volume
    if from_factor is not None and to_factor is not None and from_fam != to_fam:
        # Check if this is an ounce × volume mismatch
        ounce_family_names = {"oz", "ounce", "ounces"}
        from_is_ounce = from_unit in ounce_family_names or from_unit.split()[-1] in ounce_family_names
        to_is_ounce = to_unit in ounce_family_names or to_unit.split()[-1] in ounce_family_names

        if from_is_ounce and not to_is_ounce:
            # Try from_unit as fluid oz
            try:
                fluid_from_unit = "fluid " + from_unit if not from_unit.startswith("fluid") else from_unit
                fluid_from_factor, fluid_from_fam = _resolve_unit_with_plural(fluid_from_unit)
                if fluid_from_factor is not None and fluid_from_fam == to_fam:
                    from_factor = fluid_from_factor
                    from_fam = fluid_from_fam
            except Exception as e:
                logger.warning("resolve_convert: ounce disambiguation for from_unit failed", exc_info=True)

        elif to_is_ounce and not from_is_ounce:
            # Try to_unit as fluid oz
            try:
                fluid_to_unit = "fluid " + to_unit if not to_unit.startswith("fluid") else to_unit
                fluid_to_factor, fluid_to_fam = _resolve_unit_with_plural(fluid_to_unit)
                if fluid_to_factor is not None and fluid_to_fam == from_fam:
                    to_factor = fluid_to_factor
                    to_fam = fluid_to_fam
            except Exception as e:
                logger.warning("resolve_convert: ounce disambiguation for to_unit failed", exc_info=True)

    if from_factor is None or to_factor is None or from_fam != to_fam:
        if from_factor is None or to_factor is None:
            logger.warning(
                "resolve_convert: unit not found",
                extra={"from_unit": from_unit, "to_unit": to_unit, "from_found": from_factor is not None, "to_found": to_factor is not None}
            )
        else:
            logger.warning(
                "resolve_convert: unit family mismatch",
                extra={"from_unit": from_unit, "to_unit": to_unit, "from_fam": from_fam, "to_fam": to_fam}
            )
        return None

    try:
        result = value * from_factor / to_factor
        return {"from": f"{value:g} {args['from_unit']}", "to": f"{result:.6g} {args['to_unit']}"}
    except (ZeroDivisionError, ValueError) as e:
        logger.warning("resolve_convert: conversion calculation failed", exc_info=True)
        return None


# ---- calculate ----

_RE_POWER_PHRASE = re.compile(r"\bto\s+the\s+power\s+of\b", re.IGNORECASE)
_RE_FACTORIAL_WORD = re.compile(r"(\d+(?:\.\d+)?)\s+factorial\b", re.IGNORECASE)
_RE_FACTORIAL_BANG = re.compile(r"(\d+(?:\.\d+)?)!")


def resolve_calculate(args):
    """
    Validate and normalize a calculator expression request.

    Input: args dict with key: expression (str)
    Output: {"expression": "<original>", "result": <float|int>} on success, None on miss

    Handles:
      - "X to the power of Y" becomes "X ** Y"
      - "X factorial" and "X!" become "factorial(X)"
      - "X ^ Y" becomes "X ** Y"
      - Expression parsing and safe evaluation via _safe_eval
    """
    try:
        expr = args["expression"].strip()
    except (KeyError, AttributeError, TypeError) as e:
        logger.warning("resolve_calculate: no expression key or not string", exc_info=True)
        return None

    if not expr:
        logger.warning("resolve_calculate: empty expression")
        return None

    # Normalize syntax
    try:
        expr = _RE_FACTORIAL_WORD.sub(lambda m: f"factorial({int(float(m.group(1)))})", expr)
        expr = _RE_FACTORIAL_BANG.sub(lambda m: f"factorial({int(float(m.group(1)))})", expr)
        expr = _RE_POWER_PHRASE.sub("**", expr)
        expr = expr.replace("^", "**")
    except Exception as e:
        logger.warning("resolve_calculate: expression normalization failed", exc_info=True)
        return None

    try:
        result = _safe_eval(expr)
    except (ValueError, ZeroDivisionError, SyntaxError, AttributeError) as e:
        logger.warning("resolve_calculate: expression evaluation failed", extra={"expr": expr}, exc_info=True)
        return None

    return {"expression": args["expression"], "result": result}


# ---- date_query ----

_NO_ARG_INTENTS = {"today", "current_time", "week_number"}
_DATE_ARG_INTENTS = {"day_was", "days_until"}
_YEAR_RE = re.compile(r"\b(\d{4})\b")
_RELATIVE_WORDS = {"today", "yesterday", "tomorrow"}


def _parse_date_arg(text):
    """
    Try to parse a date string, handling relative words and dateutil parsing.
    Returns a date object or None on parse failure.

    Handles:
      - "today" / "yesterday" / "tomorrow" (relative words)
      - Any date string that dateutil can parse
    """
    text = str(text).strip()

    # Relative words
    if text.lower() in _RELATIVE_WORDS:
        from datetime import datetime, timedelta
        today = datetime.now().date()
        if text.lower() == "today":
            return today
        elif text.lower() == "yesterday":
            return today - timedelta(days=1)
        elif text.lower() == "tomorrow":
            return today + timedelta(days=1)

    # Parse with dateutil
    try:
        parsed = dateutil_parser.parse(text, default=dateutil_parser.parse("1900-01-01")).date()
        return parsed
    except (ParserError, ValueError, TypeError) as e:
        logger.warning("_parse_date_arg: dateutil parse failed", extra={"text": text}, exc_info=True)
        return None


def resolve_date_query(args):
    """
    Validate and normalize a date query request.

    Input: args dict with keys:
      - intent (str, required): one of {today, current_time, week_number, day_was,
                                          days_until, leap_year}
      - date (str, optional): reference date if needed

    Output: {"intent": <intent>, ...} with additional date/year fields as needed
    Output: None on any miss

    Handles:
      - Intent validation
      - Optional date argument parsing for different intent types
      - Year extraction with regex fallback for leap_year
    """
    try:
        intent = args["intent"].strip().lower()
    except (KeyError, AttributeError, TypeError) as e:
        logger.warning("resolve_date_query: no intent key or not string", exc_info=True)
        return None

    # Intents that take no date argument
    if intent in _NO_ARG_INTENTS:
        return {"intent": intent}

    # Intents that require a date argument
    if intent in _DATE_ARG_INTENTS:
        date_arg = args.get("date")
        if not date_arg:
            logger.warning("resolve_date_query: intent requires date but none provided", extra={"intent": intent})
            return None
        try:
            parsed = _parse_date_arg(str(date_arg))
        except Exception as e:
            logger.warning("resolve_date_query: date parsing failed", extra={"intent": intent, "date": date_arg}, exc_info=True)
            parsed = None

        if parsed is None:
            logger.warning("resolve_date_query: could not parse date", extra={"intent": intent, "date": date_arg})
            return None
        return {"intent": intent, "date": parsed.isoformat()}

    # leap_year: date is optional, but can extract year from it or use regex
    if intent == "leap_year":
        date_arg = str(args.get("date", ""))
        try:
            parsed = _parse_date_arg(date_arg)
        except Exception as e:
            logger.warning("resolve_date_query: leap_year date parsing raised", exc_info=True)
            parsed = None

        if parsed is not None:
            return {"intent": intent, "year": parsed.year}

        # Try regex extraction
        m = _YEAR_RE.search(date_arg)
        if m is None:
            logger.warning("resolve_date_query: leap_year could not extract year", extra={"date": date_arg})
            return None
        try:
            year = int(m.group(1))
            return {"intent": intent, "year": year}
        except (ValueError, IndexError) as e:
            logger.warning("resolve_date_query: leap_year year extraction failed", exc_info=True)
            return None

    logger.warning("resolve_date_query: unknown intent", extra={"intent": intent})
    return None


# ---- define ----

_RE_WORD = re.compile(r"^[A-Za-z][A-Za-z\s'\-]{0,49}$")


def resolve_define(args):
    """
    Validate and normalize a word definition request.

    Input: args dict with key: word (str)
    Output: {"word": <normalized>} on success, None on miss

    Validation:
      - Word must start with a letter
      - May contain letters, spaces, apostrophes, hyphens
      - Max 50 chars total
    """
    try:
        word = args["word"].strip()
    except (KeyError, AttributeError, TypeError) as e:
        logger.warning("resolve_define: no word key or not string", exc_info=True)
        return None

    if not _RE_WORD.match(word):
        logger.warning("resolve_define: word does not match pattern", extra={"word": word})
        return None

    return {"word": word}


# ---- translate ----

def resolve_translate(args):
    """
    Validate and normalize a translation request.

    Input: args dict with keys: text (str), target_lang (str)
    Output: {"text": <text>, "target_lang": <lang>} on success, None on miss

    Validation:
      - Text: 1-500 chars
      - target_lang: must be in _KNOWN_LANGUAGES (case-insensitive)
    """
    try:
        text = args["text"].strip()
        lang = args["target_lang"].strip().lower()
    except (KeyError, AttributeError, TypeError) as e:
        logger.warning("resolve_translate: missing text or target_lang", exc_info=True)
        return None

    if not (1 <= len(text) <= 500):
        logger.warning("resolve_translate: text length out of range", extra={"len": len(text)})
        return None

    if lang not in _KNOWN_LANGUAGES:
        logger.warning("resolve_translate: unknown language", extra={"lang": lang})
        return None

    return {"text": text, "target_lang": lang}


# ---- get_weather ----

_RE_LOCATION = re.compile(r"^[A-Za-z\s'\-]{2,60}$")


def resolve_get_weather(args):
    """
    Validate and normalize a weather query request.

    Input: args dict with key: location (str)
    Output: {"location": <location>} on success, None on miss

    Validation:
      - Location: 2-60 chars, letters, spaces, apostrophes, hyphens only
      - Does not check that the location is a real place. That is out of scope.
    """
    try:
        location = args["location"].strip()
    except (KeyError, AttributeError, TypeError) as e:
        logger.warning("resolve_get_weather: no location key or not string", exc_info=True)
        return None

    if not _RE_LOCATION.match(location):
        logger.warning("resolve_get_weather: location does not match pattern", extra={"location": location})
        return None

    return {"location": location}


# ---- dispatch ----

_RESOLVERS = {
    "convert": resolve_convert,
    "calculate": resolve_calculate,
    "date_query": resolve_date_query,
    "define": resolve_define,
    "translate": resolve_translate,
    "get_weather": resolve_get_weather,
}


def resolve_call(tool_name, args):
    """
    Dispatch resolver for a tool call. Routes to the appropriate resolver based
    on tool_name, catches validation misses, and logs them.

    Input: tool_name (str), args (dict)
    Output: resolved args dict on success, None on any miss or unknown tool

    Any of these conditions logs at WARNING and returns None:
      - Unknown tool_name
      - Missing required key in args
      - Type error (wrong type for a field)
      - Validation failure (bad value, out of range, etc)
      - Any exception during resolution (ValueError, ZeroDivisionError, etc)
    """
    resolver = _RESOLVERS.get(tool_name)
    if resolver is None:
        logger.warning("resolve_call: unknown tool", extra={"tool": tool_name})
        return None

    try:
        result = resolver(args)
        return result
    except (KeyError, TypeError, ValueError, AttributeError, ZeroDivisionError) as e:
        logger.warning(
            "resolve_call: resolver raised exception",
            extra={"tool": tool_name},
            exc_info=True
        )
        return None
    except Exception as e:
        logger.exception("resolve_call: unexpected exception in resolver", extra={"tool": tool_name})
        return None
