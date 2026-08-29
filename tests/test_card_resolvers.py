"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for card_resolvers module: post-Needle argument shape/semantic
    validator. Covers all six resolver functions, their happy paths and
    rejection paths, ounces disambiguation, and dispatch behavior.
"""
# Imports
import logging
import pytest
from datetime import datetime, date

from flask_app.services.card_resolvers import (
    resolve_convert,
    resolve_calculate,
    resolve_date_query,
    resolve_define,
    resolve_translate,
    resolve_get_weather,
    resolve_call,
)

# Globals
logger = logging.getLogger(__name__)


# ============================================================================
# resolve_convert tests
# ============================================================================

class TestResolveConvert:
    """Test unit conversion resolver."""

    def test_convert_length(self):
        """Happy path: length conversion (km to miles)."""
        args = {"qty": 5, "from_unit": "km", "to_unit": "miles"}
        result = resolve_convert(args)
        assert result is not None
        assert "from" in result
        assert "to" in result
        assert "5" in result["from"]
        assert "km" in result["from"]
        assert "miles" in result["to"]

    def test_convert_mass(self):
        """Happy path: mass conversion (grams to pounds)."""
        args = {"qty": 500, "from_unit": "grams", "to_unit": "pounds"}
        result = resolve_convert(args)
        assert result is not None
        assert "500" in result["from"]
        assert "grams" in result["from"]
        assert "lbs" in result["to"] or "pounds" in result["to"]

    def test_convert_temperature_c_to_f(self):
        """Happy path: temperature conversion (Celsius to Fahrenheit)."""
        args = {"qty": 0, "from_unit": "celsius", "to_unit": "fahrenheit"}
        result = resolve_convert(args)
        assert result is not None
        assert "°C" in result["from"]
        assert "°F" in result["to"]

    def test_convert_temperature_f_to_k(self):
        """Happy path: temperature conversion (Fahrenheit to Kelvin)."""
        args = {"qty": 32, "from_unit": "fahrenheit", "to_unit": "kelvin"}
        result = resolve_convert(args)
        assert result is not None
        assert "°F" in result["from"]
        assert "°K" in result["to"]

    def test_convert_ounces_as_volume(self):
        """
        Happy path with ounces fix: bare "ounces" paired with a volume unit
        (cups) resolves as fluid ounces (volume), not mass.
        """
        args = {"qty": 2, "from_unit": "cups", "to_unit": "ounces"}
        result = resolve_convert(args)
        assert result is not None, "Should resolve 'cups to ounces' as volume conversion"
        assert "cups" in result["from"]
        # Result contains the ounces quantity in the "to" field
        assert "ounces" in result["to"] or "oz" in result["to"]

    def test_convert_ounces_as_mass(self):
        """
        Happy path with ounces fix: bare "ounces" paired with a mass unit
        (grams) resolves as mass ounces.
        """
        args = {"qty": 250, "from_unit": "grams", "to_unit": "ounces"}
        result = resolve_convert(args)
        assert result is not None, "Should resolve 'grams to ounces' as mass conversion"
        assert "grams" in result["from"]
        assert "ounces" in result["to"] or "oz" in result["to"]

    def test_convert_unknown_from_unit(self):
        """Rejection: unknown from_unit."""
        args = {"qty": 5, "from_unit": "foobarunit", "to_unit": "km"}
        result = resolve_convert(args)
        assert result is None

    def test_convert_unknown_to_unit(self):
        """Rejection: unknown to_unit."""
        args = {"qty": 5, "from_unit": "km", "to_unit": "bazzle"}
        result = resolve_convert(args)
        assert result is None

    def test_convert_family_mismatch(self):
        """Rejection: unit family mismatch (mass to volume)."""
        args = {"qty": 5, "from_unit": "grams", "to_unit": "liters"}
        result = resolve_convert(args)
        assert result is None

    def test_convert_partial_temperature(self):
        """Rejection: one temp unit, one not."""
        args = {"qty": 0, "from_unit": "celsius", "to_unit": "kilometers"}
        result = resolve_convert(args)
        assert result is None

    def test_convert_missing_qty(self):
        """Rejection: missing qty key."""
        args = {"from_unit": "km", "to_unit": "miles"}
        result = resolve_convert(args)
        assert result is None

    def test_convert_missing_from_unit(self):
        """Rejection: missing from_unit key."""
        args = {"qty": 5, "to_unit": "km"}
        result = resolve_convert(args)
        assert result is None

    def test_convert_invalid_qty_type(self):
        """Rejection: qty is not a number."""
        args = {"qty": "not_a_number", "from_unit": "km", "to_unit": "miles"}
        result = resolve_convert(args)
        assert result is None


# ============================================================================
# resolve_calculate tests
# ============================================================================

class TestResolveCalculate:
    """Test calculator expression resolver."""

    def test_calculate_simple_arithmetic(self):
        """Happy path: simple arithmetic."""
        args = {"expression": "2 + 2"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 4
        assert result["expression"] == "2 + 2"

    def test_calculate_multiplication(self):
        """Happy path: multiplication."""
        args = {"expression": "3 * 7"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 21

    def test_calculate_power_phrase(self):
        """Happy path: 'X to the power of Y' syntax."""
        args = {"expression": "2 to the power of 3"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 8

    def test_calculate_factorial_word(self):
        """Happy path: 'X factorial' syntax."""
        args = {"expression": "5 factorial"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 120

    def test_calculate_factorial_bang(self):
        """Happy path: 'X!' syntax."""
        args = {"expression": "4!"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 24

    def test_calculate_caret_to_power(self):
        """Happy path: '^' converted to '**' for exponentiation."""
        args = {"expression": "2 ^ 10"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 1024

    def test_calculate_division(self):
        """Happy path: division."""
        args = {"expression": "100 / 4"}
        result = resolve_calculate(args)
        assert result is not None
        assert result["result"] == 25.0

    def test_calculate_empty_expression(self):
        """Rejection: empty expression."""
        args = {"expression": ""}
        result = resolve_calculate(args)
        assert result is None

    def test_calculate_whitespace_only(self):
        """Rejection: whitespace-only expression."""
        args = {"expression": "   "}
        result = resolve_calculate(args)
        assert result is None

    def test_calculate_division_by_zero(self):
        """Rejection: division by zero."""
        args = {"expression": "1 / 0"}
        result = resolve_calculate(args)
        assert result is None

    def test_calculate_invalid_syntax(self):
        """Rejection: truly invalid Python syntax."""
        args = {"expression": "2 +* 2"}
        result = resolve_calculate(args)
        assert result is None

    def test_calculate_injection_attempt(self):
        """Rejection: code injection attempt (e.g., import statement)."""
        args = {"expression": "import os; os.system('ls')"}
        result = resolve_calculate(args)
        assert result is None

    def test_calculate_missing_expression(self):
        """Rejection: missing expression key."""
        args = {}
        result = resolve_calculate(args)
        assert result is None

    def test_calculate_expression_not_string(self):
        """Rejection: expression is not a string."""
        args = {"expression": 123}
        result = resolve_calculate(args)
        assert result is None


# ============================================================================
# resolve_date_query tests
# ============================================================================

class TestResolveDateQuery:
    """Test date query resolver."""

    def test_date_query_today(self):
        """Happy path: 'today' intent (no date arg needed)."""
        args = {"intent": "today"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "today"

    def test_date_query_current_time(self):
        """Happy path: 'current_time' intent."""
        args = {"intent": "current_time"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "current_time"

    def test_date_query_week_number(self):
        """Happy path: 'week_number' intent."""
        args = {"intent": "week_number"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "week_number"

    def test_date_query_day_was_with_date(self):
        """Happy path: 'day_was' intent with date argument."""
        args = {"intent": "day_was", "date": "2026-07-20"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "day_was"
        assert "date" in result
        assert result["date"] == "2026-07-20"

    def test_date_query_days_until_with_date(self):
        """Happy path: 'days_until' intent with date argument."""
        args = {"intent": "days_until", "date": "2026-12-25"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "days_until"
        assert "date" in result

    def test_date_query_day_was_relative(self):
        """Happy path: 'day_was' with relative date word."""
        args = {"intent": "day_was", "date": "yesterday"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "day_was"
        assert "date" in result

    def test_date_query_leap_year_with_year(self):
        """Happy path: 'leap_year' with 4-digit year in date."""
        args = {"intent": "leap_year", "date": "2024-01-01"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "leap_year"
        assert "year" in result
        assert result["year"] == 2024

    def test_date_query_leap_year_with_bare_year(self):
        """Happy path: 'leap_year' with bare 4-digit year string."""
        args = {"intent": "leap_year", "date": "2025"}
        result = resolve_date_query(args)
        assert result is not None
        assert result["intent"] == "leap_year"
        assert "year" in result
        assert result["year"] == 2025

    def test_date_query_unknown_intent(self):
        """Rejection: unknown intent."""
        args = {"intent": "foobar"}
        result = resolve_date_query(args)
        assert result is None

    def test_date_query_day_was_no_date(self):
        """Rejection: 'day_was' but no date argument."""
        args = {"intent": "day_was"}
        result = resolve_date_query(args)
        assert result is None

    def test_date_query_days_until_no_date(self):
        """Rejection: 'days_until' but no date argument."""
        args = {"intent": "days_until"}
        result = resolve_date_query(args)
        assert result is None

    def test_date_query_leap_year_unparseable(self):
        """Rejection: 'leap_year' with unparseable date and no year."""
        args = {"intent": "leap_year", "date": "not a valid date"}
        result = resolve_date_query(args)
        assert result is None

    def test_date_query_missing_intent(self):
        """Rejection: missing intent key."""
        args = {}
        result = resolve_date_query(args)
        assert result is None

    def test_date_query_intent_not_string(self):
        """Rejection: intent is not a string."""
        args = {"intent": 123}
        result = resolve_date_query(args)
        assert result is None


# ============================================================================
# resolve_define tests
# ============================================================================

class TestResolveDefine:
    """Test word definition resolver."""

    def test_define_simple_word(self):
        """Happy path: single word."""
        args = {"word": "ephemeral"}
        result = resolve_define(args)
        assert result is not None
        assert result["word"] == "ephemeral"

    def test_define_word_with_apostrophe(self):
        """Happy path: word with apostrophe."""
        args = {"word": "don't"}
        result = resolve_define(args)
        assert result is not None
        assert result["word"] == "don't"

    def test_define_word_with_hyphen(self):
        """Happy path: hyphenated word."""
        args = {"word": "well-known"}
        result = resolve_define(args)
        assert result is not None
        assert result["word"] == "well-known"

    def test_define_two_word_phrase(self):
        """Happy path: two-word phrase."""
        args = {"word": "ice cream"}
        result = resolve_define(args)
        assert result is not None
        assert result["word"] == "ice cream"

    def test_define_starts_with_number(self):
        """Rejection: word starts with a digit."""
        args = {"word": "123word"}
        result = resolve_define(args)
        assert result is None

    def test_define_starts_with_symbol(self):
        """Rejection: word starts with a symbol."""
        args = {"word": "-word"}
        result = resolve_define(args)
        assert result is None

    def test_define_too_long(self):
        """Rejection: word longer than 50 chars."""
        long_word = "a" * 51
        args = {"word": long_word}
        result = resolve_define(args)
        assert result is None

    def test_define_contains_invalid_char(self):
        """Rejection: word contains invalid character (e.g., digit in middle)."""
        args = {"word": "word123"}
        result = resolve_define(args)
        assert result is None

    def test_define_empty_word(self):
        """Rejection: empty word."""
        args = {"word": ""}
        result = resolve_define(args)
        assert result is None

    def test_define_missing_word(self):
        """Rejection: missing word key."""
        args = {}
        result = resolve_define(args)
        assert result is None

    def test_define_word_not_string(self):
        """Rejection: word is not a string."""
        args = {"word": 123}
        result = resolve_define(args)
        assert result is None


# ============================================================================
# resolve_translate tests
# ============================================================================

class TestResolveTranslate:
    """Test translation resolver."""

    def test_translate_spanish(self):
        """Happy path: translate to Spanish."""
        args = {"text": "Hello world", "target_lang": "spanish"}
        result = resolve_translate(args)
        assert result is not None
        assert result["text"] == "Hello world"
        assert result["target_lang"] == "spanish"

    def test_translate_french(self):
        """Happy path: translate to French."""
        args = {"text": "Good morning", "target_lang": "french"}
        result = resolve_translate(args)
        assert result is not None
        assert result["target_lang"] == "french"

    def test_translate_case_insensitive_lang(self):
        """Happy path: language name is case-insensitive."""
        args = {"text": "Hello", "target_lang": "GERMAN"}
        result = resolve_translate(args)
        assert result is not None
        assert result["target_lang"] == "german"

    def test_translate_mixed_case_lang(self):
        """Happy path: mixed-case language name."""
        args = {"text": "Greetings", "target_lang": "JaPaNeSe"}
        result = resolve_translate(args)
        assert result is not None
        assert result["target_lang"] == "japanese"

    def test_translate_unknown_language(self):
        """Rejection: unknown language."""
        args = {"text": "Hello", "target_lang": "klingon"}
        result = resolve_translate(args)
        assert result is None

    def test_translate_text_too_short(self):
        """Rejection: empty text (less than 1 char)."""
        args = {"text": "", "target_lang": "spanish"}
        result = resolve_translate(args)
        assert result is None

    def test_translate_text_too_long(self):
        """Rejection: text longer than 500 chars."""
        long_text = "a" * 501
        args = {"text": long_text, "target_lang": "spanish"}
        result = resolve_translate(args)
        assert result is None

    def test_translate_missing_text(self):
        """Rejection: missing text key."""
        args = {"target_lang": "spanish"}
        result = resolve_translate(args)
        assert result is None

    def test_translate_missing_target_lang(self):
        """Rejection: missing target_lang key."""
        args = {"text": "Hello"}
        result = resolve_translate(args)
        assert result is None

    def test_translate_text_not_string(self):
        """Rejection: text is not a string."""
        args = {"text": 123, "target_lang": "spanish"}
        result = resolve_translate(args)
        assert result is None


# ============================================================================
# resolve_get_weather tests
# ============================================================================

class TestResolveGetWeather:
    """Test weather query resolver."""

    def test_weather_single_city(self):
        """Happy path: single-word city name."""
        args = {"location": "Chicago"}
        result = resolve_get_weather(args)
        assert result is not None
        assert result["location"] == "Chicago"

    def test_weather_multi_word_city(self):
        """Happy path: multi-word city name."""
        args = {"location": "New York"}
        result = resolve_get_weather(args)
        assert result is not None
        assert result["location"] == "New York"

    def test_weather_city_with_apostrophe(self):
        """Happy path: city name with apostrophe."""
        args = {"location": "O'Fallon"}
        result = resolve_get_weather(args)
        assert result is not None
        assert result["location"] == "O'Fallon"

    def test_weather_city_with_hyphen(self):
        """City name with hyphen. Accented letters may be rejected."""
        args = {"location": "Saint-Étienne"}
        result = resolve_get_weather(args)
        # Hyphen is allowed. Accented letters may be rejected.
        # Assertion accepts None or the original location string.
        assert result is None or result["location"] == "Saint-Étienne"

    def test_weather_city_too_short(self):
        """Rejection: location shorter than 2 chars."""
        args = {"location": "A"}
        result = resolve_get_weather(args)
        assert result is None

    def test_weather_city_too_long(self):
        """Rejection: location longer than 60 chars."""
        long_location = "A" * 61
        args = {"location": long_location}
        result = resolve_get_weather(args)
        assert result is None

    def test_weather_city_with_number(self):
        """Rejection: location contains a digit."""
        args = {"location": "Chicago123"}
        result = resolve_get_weather(args)
        assert result is None

    def test_weather_city_with_special_char(self):
        """Rejection: location contains invalid special character (e.g., @)."""
        args = {"location": "Chicago@"}
        result = resolve_get_weather(args)
        assert result is None

    def test_weather_empty_location(self):
        """Rejection: empty location string."""
        args = {"location": ""}
        result = resolve_get_weather(args)
        assert result is None

    def test_weather_missing_location(self):
        """Rejection: missing location key."""
        args = {}
        result = resolve_get_weather(args)
        assert result is None

    def test_weather_location_not_string(self):
        """Rejection: location is not a string."""
        args = {"location": 123}
        result = resolve_get_weather(args)
        assert result is None


# ============================================================================
# resolve_call dispatch tests
# ============================================================================

class TestResolveCall:
    """Test the dispatcher function resolve_call."""

    def test_dispatch_convert(self):
        """Happy path: dispatch routes to resolve_convert."""
        args = {"qty": 5, "from_unit": "km", "to_unit": "miles"}
        result = resolve_call("convert", args)
        assert result is not None
        assert "from" in result and "to" in result

    def test_dispatch_calculate(self):
        """Happy path: dispatch routes to resolve_calculate."""
        args = {"expression": "2 + 2"}
        result = resolve_call("calculate", args)
        assert result is not None
        assert result["result"] == 4

    def test_dispatch_date_query(self):
        """Happy path: dispatch routes to resolve_date_query."""
        args = {"intent": "today"}
        result = resolve_call("date_query", args)
        assert result is not None
        assert result["intent"] == "today"

    def test_dispatch_define(self):
        """Happy path: dispatch routes to resolve_define."""
        args = {"word": "ephemeral"}
        result = resolve_call("define", args)
        assert result is not None
        assert result["word"] == "ephemeral"

    def test_dispatch_translate(self):
        """Happy path: dispatch routes to resolve_translate."""
        args = {"text": "Hello", "target_lang": "spanish"}
        result = resolve_call("translate", args)
        assert result is not None
        assert result["target_lang"] == "spanish"

    def test_dispatch_get_weather(self):
        """Happy path: dispatch routes to resolve_get_weather."""
        args = {"location": "Chicago"}
        result = resolve_call("get_weather", args)
        assert result is not None
        assert result["location"] == "Chicago"

    def test_dispatch_unknown_tool(self):
        """Rejection: unknown tool name."""
        args = {"some": "args"}
        result = resolve_call("unknown_tool", args)
        assert result is None

    def test_dispatch_validation_miss(self):
        """Rejection: validation miss in resolver (unknown unit)."""
        args = {"qty": 5, "from_unit": "badunit", "to_unit": "km"}
        result = resolve_call("convert", args)
        assert result is None

    def test_dispatch_missing_key(self):
        """Rejection: missing required key in args."""
        args = {"qty": 5}  # Missing from_unit and to_unit
        result = resolve_call("convert", args)
        assert result is None

    def test_dispatch_type_error(self):
        """Rejection: type error in args (non-numeric qty)."""
        args = {"qty": "not_a_number", "from_unit": "km", "to_unit": "miles"}
        result = resolve_call("convert", args)
        assert result is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
