"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Offline translation answer card service. Detects translation queries
    and calls the local Ollama instance via the standard LLM API
    /chat/completions endpoint. The model returns only the translated text;
    no surrounding explanation is included. A 15-second timeout is enforced.
    If Ollama is unreachable or the model exceeds the timeout, the card is
    silently suppressed and BM25 results render normally.
"""
# Imports
import logging
import os
import re
from typing import Optional

import requests as _requests

# Globals
logger = logging.getLogger(__name__)

_TIMEOUT = 15  # seconds

# Detection regexes (mutually exclusive, matched in order)
_RE_TRANSLATE = re.compile(
    r"translate\s+(.+?)\s+to\s+(\w[\w\s]*)",
    re.IGNORECASE,
)
_RE_HOW_DO_YOU_SAY = re.compile(
    r"how\s+do\s+you\s+say\s+(.+?)\s+in\s+(\w[\w\s]*)",
    re.IGNORECASE,
)
_RE_WHAT_IS_IN = re.compile(
    r"what\s+is\s+(.+?)\s+in\s+(\w[\w\s]*)",
    re.IGNORECASE,
)

# "what is X in Y" also matches plain factual questions ("what is the boiling
# point in Celsius", "what is the shortest war in recorded history") where Y
# is not a language. Requiring Y to be a recognized language name prevents
# those from being misrouted into a translation call.
_KNOWN_LANGUAGES = frozenset({
    "spanish", "french", "german", "italian", "portuguese", "dutch", "greek",
    "russian", "polish", "swedish", "norwegian", "danish", "finnish", "icelandic",
    "turkish", "romanian", "hungarian", "czech", "slovak", "ukrainian", "bulgarian",
    "serbian", "croatian", "bosnian", "slovenian", "japanese", "chinese",
    "mandarin", "cantonese", "korean", "vietnamese", "thai", "hindi", "urdu",
    "bengali", "punjabi", "tamil", "telugu", "marathi", "gujarati", "arabic",
    "hebrew", "persian", "farsi", "swahili", "amharic", "hausa", "yoruba",
    "igbo", "zulu", "afrikaans", "indonesian", "malay", "tagalog", "filipino",
    "latin", "esperanto", "gaelic", "irish", "welsh", "catalan", "basque",
    "albanian", "estonian", "latvian", "lithuanian", "georgian", "armenian",
    "azerbaijani", "kazakh", "uzbek", "mongolian", "burmese", "khmer", "lao",
    "nepali", "sinhala", "somali", "english",
})


# Functions
def detect_translate_query(q: str) -> Optional[dict]:
    """
    Input: q - raw search query string
    Output: dict {text, target_lang} or None
    Details:
        Matches translation trigger phrases. Plain queries with no trigger
        word always return None. Strips trailing punctuation from both fields.
    """
    q = q.strip()
    for pattern in (_RE_TRANSLATE, _RE_HOW_DO_YOU_SAY, _RE_WHAT_IS_IN):
        m = pattern.search(q)
        if m:
            text = m.group(1).strip().strip("\"'")
            lang = m.group(2).strip().rstrip("?.")
            if text and lang and lang.lower() in _KNOWN_LANGUAGES:
                return {"text": text, "target_lang": lang}
    return None


def translate_text(text: str, target_lang: str, session=None) -> Optional[str]:
    """
    Input: text (str), target_lang (str), session (unused for test injection)
    Output: translated string or None
    Details:
        POSTs to LLM_API_BASE/chat/completions using LLM_TRANSLATE_MODEL.
        The system prompt instructs the model to return only the translation.
        No explanation, notes, or quotation marks. Returns None on any
        failure (network error, timeout, bad JSON, missing content).
        All failures are logged at WARNING.
    """
    from flask_app.config import Config

    api_base = Config.LLM_API_BASE.rstrip("/")
    model = Config.LLM_TRANSLATE_MODEL
    url = f"{api_base}/chat/completions"

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a translation engine. "
                    "Translate the user's text into the requested language. "
                    "Return ONLY the translation — no explanation, no notes, "
                    "no quotation marks, no extra text."
                ),
            },
            {
                "role": "user",
                "content": f"Translate into {target_lang}: {text}",
            },
        ],
        "stream": False,
    }

    requester = session or _requests
    try:
        resp = requester.post(url, json=payload, timeout=_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
        return content.strip() if content else None
    except _requests.exceptions.Timeout:
        logger.warning("translate_text: request timed out after %ss (model=%s)", _TIMEOUT, model)
        return None
    except _requests.exceptions.RequestException:
        logger.warning("translate_text: network error", exc_info=True)
        return None
    except (KeyError, IndexError, ValueError):
        logger.warning("translate_text: unexpected response structure", exc_info=True)
        return None
    except Exception:
        logger.warning("translate_text: unexpected error", exc_info=True)
        return None


def render_translate_card(args: dict) -> tuple:
    """
    Input: args - {"text": str, "target_lang": str}
    Output: (answer_card dict, ai_context str) or (None, None)
    Details:
        Translates through the LLM API and formats the card.
        answer_card keys: type, word, body, target_lang, source.
    """
    translation = translate_text(args["text"], args["target_lang"])
    if not translation:
        return None, None

    from flask_app.config import Config
    model = Config.LLM_TRANSLATE_MODEL
    answer_card = {
        "type":        "translation",
        "word":        args["text"],
        "body":        translation,
        "target_lang": args["target_lang"],
        "source":      f"Translated offline by {model}",
    }
    ai_context = f"Translation of '{args['text']}' in {args['target_lang']}: {translation}"
    return answer_card, ai_context


def build_translate_card(q: str) -> tuple:
    """
    Input: q - raw search query string
    Output: (answer_card dict, ai_context str) or (None, None)
    Details:
        Legacy regex entry point: detect_translate_query() then
        render_translate_card().
    """
    query = detect_translate_query(q)
    if not query:
        return None, None
    return render_translate_card(query)


if __name__ == "__main__":
    pass
