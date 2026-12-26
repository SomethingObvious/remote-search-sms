"""Translation through the model when there is one, and MyMemory when there isn't."""

import html
import re
from typing import TYPE_CHECKING

from .. import ai, net
from . import command

if TYPE_CHECKING:
    from ..reply import Answerer

USAGE = "Text it as translate <words> to <language>, like 'translate where is the bus to french'."

# MyMemory wants ISO 639-1 codes, and people text the language's name.
LANGUAGES = {
    "arabic": "ar",
    "chinese": "zh",
    "mandarin": "zh",
    "cantonese": "zh-HK",
    "croatian": "hr",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "finnish": "fi",
    "french": "fr",
    "german": "de",
    "greek": "el",
    "hebrew": "he",
    "hindi": "hi",
    "hungarian": "hu",
    "icelandic": "is",
    "indonesian": "id",
    "italian": "it",
    "japanese": "ja",
    "korean": "ko",
    "norwegian": "no",
    "persian": "fa",
    "farsi": "fa",
    "polish": "pl",
    "portuguese": "pt",
    "punjabi": "pa",
    "romanian": "ro",
    "russian": "ru",
    "spanish": "es",
    "swedish": "sv",
    "tagalog": "tl",
    "thai": "th",
    "turkish": "tr",
    "ukrainian": "uk",
    "vietnamese": "vi",
}


CODE_TO_NAME = {code.lower(): name.capitalize() for name, code in LANGUAGES.items()}


def translation_request(text: str, *, allow_any: bool = False) -> tuple[str, str, str] | None:
    """Split "where is the bus to french" into the words, the language and its code."""
    match = re.fullmatch(r"(.+?)\s+(?:to|into|in)\s+([a-z-]+)[.?!]*", text.strip(), re.IGNORECASE)
    if not match:
        return None
    words, raw_lang = match.group(1), match.group(2).lower()
    if raw_lang in LANGUAGES:
        return words, raw_lang.capitalize(), LANGUAGES[raw_lang]
    if raw_lang in CODE_TO_NAME:
        return words, CODE_TO_NAME[raw_lang], raw_lang
    if allow_any and re.fullmatch(r"[a-z]{3,20}", raw_lang):
        return words, raw_lang.capitalize(), ""
    return None


def mymemory(words: str, code: str) -> str | None:
    if not code:
        return None
    found = net.get_json(
        "https://api.mymemory.translated.net/get",
        "MyMemory",
        params={"q": words, "langpair": f"autodetect|{code}"},
    )
    found = found if isinstance(found, dict) else {}
    if found.get("quotaFinished"):
        raise net.SourceError("MyMemory", "it's out of free translations for today")
    if str(found.get("responseStatus")) != "200":
        raise net.SourceError("MyMemory", str(found.get("responseDetails") or "it sent an error"))
    translated = (found.get("responseData") or {}).get("translatedText")
    return html.unescape(translated) if translated else None


@command(
    "translate",
    "tr",
    help="translate <words> to <language>, like 'translate where is the bus to french' or "
    "'tr hello to es'.",
)
def translate(text: str, answerer: "Answerer") -> str | None:
    request = translation_request(text, allow_any=answerer.model is not None)
    if not request:
        return USAGE
    words, language, code = request
    result = ai.translate(answerer.model, words, language) if answerer.model else None
    result = result or mymemory(words, code)
    return f"{language}: {result}" if result else None
