"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Deterministic argument extractors for the six inline answer cards.
    Each extract_<card>(q) returns the argument dict that card's
    render_<card>_card() consumes, or None when the query does not state
    that card's arguments. No model and no network call runs here.

    Patterns are anchored to the whole (normalised) query. A query only
    yields arguments when every word is accounted for by the pattern, so
    "the weather channel history" or "rfc 2616" never produce a card.

    The legacy regex detectors in each card module stay unchanged; these
    extractors cover more phrasings and reuse the legacy unit tables,
    language list, safe evaluator, and date parser.

    Argument contracts:
      definition      {"word": str}
      translation     {"text": str, "target_lang": str}
      datetime        detect_date_query() dict (intent, label, date|year)
      calculator      {"expression": str}  (evaluates via evaluate_expression)
      unit_converter  {"value": float, "from_unit": str, "to_unit": str}
      weather         {}
"""
# Imports
import logging
import re
from typing import Optional

from flask_app.services.calculator_cards import evaluate_expression
from flask_app.services.datetime_cards import detect_date_query
from flask_app.services.translate import _KNOWN_LANGUAGES
from flask_app.services.unit_converter_cards import _TEMP_ALIASES, _find_factor

# Globals
logger = logging.getLogger(__name__)

_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00d7": "*", "\u00f7": "/"})
_RE_WS = re.compile(r"\s+")
_RE_TRAILING_PUNCT = re.compile(r"[\s?!.]+$")


# Functions
def _normalise(q: str) -> str:
    """
    Input: q - raw query
    Output: lowercase query with straight quotes, single spaces, no trailing
            ?/!/., and "what's"/"whats" expanded to "what is"
    """
    s = q.translate(_QUOTES).strip().lower()
    s = _RE_TRAILING_PUNCT.sub("", s)
    s = _RE_WS.sub(" ", s)
    s = re.sub(r"^(?:what's|whats)\b", "what is", s)
    s = re.sub(r"\s+please$", "", s)
    return s


def _strip_quotes(text: str) -> str:
    """Remove surrounding single or double quotes and whitespace."""
    return text.strip().strip("\"'").strip()


# ---- number words ----

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_NUMBER_WORDS = set(_UNITS) | set(_TENS) | set(_SCALES)
_RE_NUMBER_PHRASE = re.compile(
    r"\b(?:" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")"
    r"(?:[\s-]+(?:and[\s-]+)?(?:" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r"))*\b"
)


def _words_to_int(phrase: str) -> Optional[int]:
    """
    Input: phrase - number words such as "one hundred twenty-five"
    Output: int value, or None if a token is not a number word
    """
    total = 0
    current = 0
    for tok in re.split(r"[\s-]+", phrase):
        if tok in ("", "and"):
            continue
        if tok in _UNITS:
            current += _UNITS[tok]
        elif tok in _TENS:
            current += _TENS[tok]
        elif tok == "hundred":
            current = max(current, 1) * 100
        elif tok in _SCALES:
            total += max(current, 1) * _SCALES[tok]
            current = 0
        else:
            return None
    return total + current


def _replace_number_words(s: str) -> str:
    """Replace every run of number words in s with its digits."""
    def repl(m):
        value = _words_to_int(m.group(0))
        return str(value) if value is not None else m.group(0)
    return _RE_NUMBER_PHRASE.sub(repl, s)


# ---- definition ----

_DEF_PATTERNS = [
    re.compile(r"^define:? (?:the word |the term )?(?P<w>.+)$"),
    re.compile(r"^(?:what is )?(?:the )?(?:dictionary )?(?:definition|meaning) (?:of|for) (?:the word |the term )?(?P<w>.+)$"),
    re.compile(r"^what does (?:the word |the term )?(?P<w>.+?) mean$"),
    re.compile(r"^how (?:do you|would you|do i) define (?:the word )?(?P<w>.+)$"),
    re.compile(r"^(?:the word )?(?P<w>.+?) (?:definition|meaning|defined|dictionary definition)$"),
    re.compile(r"^(?:dictionary|dictionary entry|dictionary definition) (?:for|of) (?P<w>.+)$"),
]
_RE_WORD = re.compile(r"^[a-z][a-z'\-]*(?: [a-z][a-z'\-]*){0,2}$")


def extract_definition(q: str) -> Optional[dict]:
    """
    Input: q - raw query
    Output: {"word": str} or None
    Details:
        Matches "define X", "X definition", "meaning of X", "what does X
        mean", "dictionary entry for X". X is one to three alphabetic words.
    """
    s = _normalise(q)
    for pattern in _DEF_PATTERNS:
        m = pattern.match(s)
        if m:
            word = _strip_quotes(m.group("w"))
            if _RE_WORD.match(word):
                return {"word": word}
    return None


# ---- translation ----

_LANG = r"(?P<l>[a-z]+)"
_TRANSLATE_PATTERNS = [
    re.compile(r"^translate (?:the word |the phrase )?(?P<t>.+?) from [a-z]+ (?:to|into) " + _LANG + r"$"),
    re.compile(r"^translate from [a-z]+ (?:to|into) " + _LANG + r":? (?P<t>.+)$"),
    re.compile(r"^translate (?:to|into) " + _LANG + r":? (?P<t>.+)$"),
    re.compile(r"^(?P<t>.+?) ?(?:->|=>|>) ?" + _LANG + r"$"),
    re.compile(r"^(?P<t>.+?) " + _LANG + r" translation$"),
    re.compile(r"^translate (?:the word |the phrase )?(?P<t>.+?) (?:to|into|in) " + _LANG + r"$"),
    re.compile(r"^how (?:do you|do i|would you|would i|to|can i|does one) say (?P<t>.+?) in " + _LANG + r"$"),
    re.compile(r"^(?:say|what is|how is) (?P<t>.+?) in " + _LANG + r"$"),
    re.compile(r"^(?P<t>.+?) (?:translated|translation) (?:to|into|in) " + _LANG + r"$"),
    re.compile(r"^" + _LANG + r" (?:word|translation|term) (?:for|of) (?P<t>.+)$"),
    re.compile(r"^(?P<t>[^\s]+(?: [^\s]+){0,3}) (?:in|to) " + _LANG + r"$"),
]


def extract_translation(q: str) -> Optional[dict]:
    """
    Input: q - raw query
    Output: {"text": str, "target_lang": str} or None
    Details:
        The target must be a language in translate._KNOWN_LANGUAGES, which
        keeps "boiling point in celsius" out. The bare "X in <language>"
        form only accepts up to four words of X.
    """
    s = _normalise(q)
    for pattern in _TRANSLATE_PATTERNS:
        m = pattern.match(s)
        if not m:
            continue
        lang = m.group("l")
        text = _strip_quotes(re.sub(r" (?:meaning|translation|translated)$", "", m.group("t")))
        if lang in _KNOWN_LANGUAGES and text and len(text) <= 500 and text not in _KNOWN_LANGUAGES:
            return {"text": text, "target_lang": lang}
    return None


# ---- datetime ----

_TIME_TAIL = r"(?: now| right now| today| currently)?"
_DATE_CANONICAL = [
    (re.compile(r"^(?:what is )?(?:the )?(?:current |today's |todays )?date(?: is it)?(?: today| now| right now)?$"), "today's date"),
    (re.compile(r"^what date is it(?: today)?$"), "today's date"),
    (re.compile(r"^(?:what is )?today's date$|^what is today$|^what day is (?:it )?today$"), "today's date"),
    (re.compile(r"^(?:what is )?(?:the )?(?:current |local )?time(?: is it)?" + _TIME_TAIL + r"$"), "current time"),
    (re.compile(r"^what time is it" + _TIME_TAIL + r"$"), "current time"),
    (re.compile(r"^(?:how many )?days? (?:left )?(?:until|till|til|to|before) (?P<x>.+)$"), "how many days until {x}"),
    (re.compile(r"^how long (?:until|till|is it until|is it till) (?P<x>.+)$"), "how many days until {x}"),
    (re.compile(r"^(?:how many )?days? (?:since|ago) (?P<x>.+)$"), "how many days since {x}"),
    (re.compile(r"^how (?:long|many days) ago was (?P<x>.+)$"), "how many days since {x}"),
    (re.compile(r"^(?:is|was|will) (?P<y>\d{4}) (?:be )?(?:a )?leap year$"), "is {y} a leap year"),
    (re.compile(r"^(?:is )?(?P<y>\d{4}) (?:a )?leap year$"), "is {y} a leap year"),
    (re.compile(r"^leap year (?:check )?(?:for |in )?(?P<y>\d{4})$"), "is {y} a leap year"),
    (re.compile(r"^what day (?:of the week )?(?:is|was|will be|did|does|falls on|fell on) (?P<x>.+?)(?: fall on| fall| be| on)?$"), "what day was {x}"),
    (re.compile(r"^(?:weekday|day of the week|day of week) (?:of |for |on )?(?P<x>.+)$"), "what day was {x}"),
    (re.compile(r"^(?:what is )?(?:the )?(?:current |iso )?week number(?: is it| today| now| this week)?$"), "week number"),
    (re.compile(r"^what week (?:number )?(?:of the year )?is (?:it|this)(?: now)?$"), "week number"),
]


def extract_datetime(q: str) -> Optional[dict]:
    """
    Input: q - raw query
    Output: detect_date_query() dict or None
    Details:
        Rewrites a matched phrasing to the canonical form the legacy
        datetime_cards.detect_date_query() parses, so date parsing, named
        holidays, and labels stay in one place.
    """
    s = _normalise(q)
    for pattern, template in _DATE_CANONICAL:
        m = pattern.match(s)
        if m:
            canonical = template.format(**m.groupdict())
            return detect_date_query(canonical)
    return None


# ---- calculator ----

_CALC_PREAMBLE = re.compile(
    r"^(?:what is|calculate|compute|evaluate|solve|how much is|what does|what do you get for)\s+"
)
_CALC_TRAILER = re.compile(r"\s*(?:=|equals?|equal to|is equal to)\s*$")
_CALC_REWRITES = [
    (re.compile(r"(\d)\s*,\s*(?=\d{3}\b)"), r"\1"),
    (re.compile(r"\bsum of (\S+) and (\S+)"), r"(\1 + \2)"),
    (re.compile(r"\bproduct of (\S+) and (\S+)"), r"(\1 * \2)"),
    (re.compile(r"\bdifference between (\S+) and (\S+)"), r"(\1 - \2)"),
    (re.compile(r"\bsubtract (\S+) from (\S+)"), r"(\2 - \1)"),
    (re.compile(r"\badd (\S+) (?:and|to) (\S+)"), r"(\1 + \2)"),
    (re.compile(r"\b(\S+)\s*(?:percent|%) off (\S+)"), r"(\2 - \1/100*\2)"),
    (re.compile(r"\b(\S+)\s*(?:percent|%) of (\S+)"), r"(\1/100*\2)"),
    (re.compile(r"\b(\S+) (?:as|in|to) (?:a )?(?:percent|percentage)\b"), r"(\1 * 100)"),
    (re.compile(r"\bsquare root of (\S+)"), r"sqrt(\1)"),
    (re.compile(r"\bcube root of (\S+)"), r"(\1 ** (1/3))"),
    (re.compile(r"\bfactorial of (\S+)"), r"factorial(\1)"),
    (re.compile(r"\b(sqrt|log10|log|sin|cos|tan|abs) of (\S+)"), r"\1(\2)"),
    (re.compile(r"(\S+) squared\b"), r"\1 ** 2"),
    (re.compile(r"(\S+) cubed\b"), r"\1 ** 3"),
    (re.compile(r"\b(?:to the power of|raised to(?: the power of)?|to the)\b"), "**"),
    (re.compile(r"\b(?:multiplied by|times)\b"), "*"),
    (re.compile(r"(?<=\d)\s*x\s*(?=[\d(])"), " * "),
    (re.compile(r"\b(?:divided by|over)\b"), "/"),
    (re.compile(r"\bplus\b"), "+"),
    (re.compile(r"\bminus\b"), "-"),
    (re.compile(r"\b(?:mod|modulo)\b"), "%"),
]
_CALC_NAMES = re.compile(r"\b(?:sqrt|abs|round|floor|ceil|factorial|log10|log|sin|cos|tan|pi|e)\b")
_CALC_ALLOWED = re.compile(r"^[\d\s.+\-*/%()^!]+$")
_CALC_OPERATOR = re.compile(r"[+\-*/%^!]|\b(?:sqrt|abs|round|floor|ceil|factorial|log10|log|sin|cos|tan)\b")
# ISO dates, phone numbers, and "3-2-1" look like subtraction but are not.
_CALC_DASH_GROUPS = re.compile(r"^\d+(?:-\d+){2,}$")


def extract_calculator(q: str) -> Optional[dict]:
    """
    Input: q - raw query
    Output: {"expression": str} or None
    Details:
        Converts number words and operator words ("twelve times eight",
        "15 percent of 80", "square root of 81") into a Python-syntax
        expression. Every remaining character must be a digit, operator,
        bracket, or whitelisted math function, so ordinary queries that
        merely contain numbers ("rfc 2616", "windows 11") never qualify.
        The expression must evaluate with calculator_cards' safe evaluator.
    """
    s = _normalise(q)
    s = _CALC_TRAILER.sub("", s)
    s = _CALC_PREAMBLE.sub("", s)
    if _CALC_DASH_GROUPS.match(s.replace(" ", "")):
        return None
    s = _replace_number_words(s)
    for pattern, repl in _CALC_REWRITES:
        s = pattern.sub(repl, s)
    s = _RE_WS.sub(" ", s).strip()
    if not re.search(r"\d", s) or not _CALC_OPERATOR.search(s):
        return None
    if not _CALC_ALLOWED.match(_CALC_NAMES.sub("", s) or "x"):
        return None
    if evaluate_expression(s) is None:
        return None
    return {"expression": s}


# ---- unit converter ----

_NUM = r"(?P<n>[\d.,]+|a|an|one)"
_U1 = r"(?P<u1>[a-z°²/][a-z°²/ .]{0,24}?)"
_U2 = r"(?P<u2>[a-z°²/][a-z°²/ .]{0,24}?)"
_UNIT_PATTERNS = [
    re.compile(r"^(?:convert |what is |how much is )?" + _NUM + r" ?" + _U1 + r" (?:to|in|into|as|in to|=) " + _U2 + r"$"),
    re.compile(r"^how many " + _U2 + r" (?:are |is )?(?:there )?in (?:" + _NUM + r" )?" + _U1 + r"$"),
    re.compile(r"^how many " + _U2 + r" (?:is|are|make|makes|equals?|in) " + _NUM + r" ?" + _U1 + r"$"),
    re.compile(r"^" + _NUM + r" ?" + _U1 + r" (?:is |equals )?how many " + _U2 + r"$"),
]
_UNIT_PREFIXES = re.compile(r"^(?:us |u\.s\. |imperial |metric )")
_OUNCE_NAMES = {"oz", "ounce", "ounces"}


def _resolve_unit(raw: str) -> Optional[tuple]:
    """
    Input: raw - unit phrase from the query
    Output: (name, kind) where name is accepted by convert_units() and kind
            is "temp" or the factor family dict; None if unknown
    Details:
        Tries the phrase as written, then without a plural "s"/"es", then
        with "square <unit>" rewritten to "<unit>2".
    """
    unit = _UNIT_PREFIXES.sub("", raw.strip().rstrip("."))
    unit = re.sub(r"^degrees? ", "degrees ", unit)
    candidates = [unit]
    if unit.startswith("degrees "):
        candidates.append(unit[len("degrees "):])
    if unit.endswith("es"):
        candidates.append(unit[:-2])
    if unit.endswith("s"):
        candidates.append(unit[:-1])
    m = re.match(r"^square (\w+?)(?:e?s)?$", unit)
    if m:
        abbrev = {"meter": "m", "metre": "m", "kilometer": "km", "kilometre": "km",
                  "centimeter": "cm", "centimetre": "cm", "millimeter": "mm",
                  "foot": "ft", "feet": "ft", "inch": "in", "mile": "mi"}
        if m.group(1) in abbrev:
            candidates.append(abbrev[m.group(1)] + "2")
    for cand in candidates:
        if cand in _TEMP_ALIASES:
            return cand, "temp"
        factor, fam = _find_factor(cand)
        if factor is not None:
            return cand, fam
    return None


def _parse_quantity(raw: Optional[str]) -> Optional[float]:
    """Parse a quantity token: digits with optional commas, or a/an/one."""
    if raw is None or raw in ("a", "an", "one"):
        return 1.0
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def extract_unit_converter(q: str) -> Optional[dict]:
    """
    Input: q - raw query
    Output: {"value": float, "from_unit": str, "to_unit": str} or None
    Details:
        Accepts "5 km to miles", "how many ounces in 2 pounds", "how many
        feet is 1.8 meters", "what is 30 celsius in fahrenheit". Both units
        must resolve in unit_converter_cards' tables and belong to the same
        family. "ounces" against a volume unit is read as fluid ounces,
        matching card_resolvers.resolve_convert.
    """
    s = _replace_number_words(_normalise(q))
    for pattern in _UNIT_PATTERNS:
        m = pattern.match(s)
        if not m:
            continue
        value = _parse_quantity(m.group("n"))
        src = _resolve_unit(m.group("u1"))
        dst = _resolve_unit(m.group("u2"))
        if value is None or src is None or dst is None:
            continue
        (src_name, src_kind), (dst_name, dst_kind) = src, dst
        if src_kind == "temp" or dst_kind == "temp":
            if src_kind == dst_kind:
                return {"value": value, "from_unit": src_name, "to_unit": dst_name}
            continue
        if src_kind is not dst_kind:
            fluid = _resolve_unit("fluid ounce")
            if src_name in _OUNCE_NAMES and fluid and fluid[1] is dst_kind:
                src_name, src_kind = fluid
            elif dst_name in _OUNCE_NAMES and fluid and fluid[1] is src_kind:
                dst_name, dst_kind = fluid
            else:
                continue
        return {"value": value, "from_unit": src_name, "to_unit": dst_name}
    return None


# ---- weather ----

_WHEN = (r"(?: (?:today|tonight|tomorrow|now|right now|currently|outside|out|here|near me|where i am|around here|"
         r"this (?:morning|afternoon|evening|week|weekend)|for (?:today|tomorrow|tonight|the week|this week|the weekend)))*")
_WHERE = r"(?: (?:in|for|at|near) (?!me\b)[a-z][a-z .'\-]{1,30}?)?"
_WEATHER_PATTERNS = [
    re.compile(r"^(?:what is |how is |hows |check )?(?:the )?(?:current |local |today's |todays |tomorrow's |tomorrows )?"
               r"weather(?: forecast| report| like| conditions| update)?" + _WHERE + _WHEN + _WHERE + r"$"),
    re.compile(r"^(?:what is )?(?:the )?(?:weather |rain |snow )?forecast" + _WHERE + _WHEN + _WHERE + r"$"),
    re.compile(r"^(?:what is )?(?:the )?(?:current |local )?(?:temperature|temp|humidity|wind speed|wind chill|uv index|dew point)"
               r"(?: (?:outside|out|now|right now|today|here|currently|near me))+" + _WHERE + r"$"),
    re.compile(r"^(?:current|local) (?:temperature|temp|humidity|wind speed|wind chill|uv index|dew point)" + _WHERE + _WHEN + r"$"),
    re.compile(r"^what is the (?:current )?(?:temperature|temp|humidity|wind speed)(?: like)?" + _WHERE + _WHEN + r"$"),
    re.compile(r"^how (?:hot|cold|warm|humid|windy|chilly) is it" + _WHEN + _WHERE + _WHEN + r"$"),
    re.compile(r"^(?:is it|will it|is it going to|is it gonna|will it be|is it going to be|gonna) "
               r"(?:rain|snow|storm|sunny|cloudy|windy|hot|cold|warm|freezing|hail|raining|snowing|storming|pouring)"
               + _WHEN + _WHERE + _WHEN + r"$"),
    re.compile(r"^(?:do i need|should i (?:bring|take|grab)) (?:an umbrella|a jacket|a coat|sunscreen)" + _WHEN + _WHERE + _WHEN + r"$"),
    re.compile(r"^(?:chance|odds|probability) of (?:rain|snow|storms?|showers|thunderstorms|precipitation)" + _WHEN + _WHERE + _WHEN + r"$"),
    re.compile(r"^(?:current |weather )?conditions(?: (?:outside|now|right now|today))+$|^current conditions$"),
    re.compile(r"^(?:rain|snow)(?: (?:today|tomorrow|tonight|this week|this weekend))+$"),
    re.compile(r"^what is it like (?:outside|out)" + _WHEN + r"$"),
    re.compile(r"^(?:what is )?(?:the )?(?:high|low|high and low|highs and lows)(?: temperature)?" + _WHEN + r"$"),
]


def extract_weather(q: str) -> Optional[dict]:
    """
    Input: q - raw query
    Output: {} when the query asks for current or forecast weather, else None
    Details:
        Requires a weather-intent phrasing that spans the whole query, with
        only time words and an optional "in <place>" around it. Topic
        searches that merely contain a weather word ("sunny day real estate
        band", "the weather channel history") do not match.
    """
    s = _normalise(q)
    for pattern in _WEATHER_PATTERNS:
        if pattern.match(s):
            return {}
    return None


EXTRACTORS = {
    "definition": extract_definition,
    "translation": extract_translation,
    "datetime": extract_datetime,
    "calculator": extract_calculator,
    "unit_converter": extract_unit_converter,
    "weather": extract_weather,
}


if __name__ == "__main__":
    pass
