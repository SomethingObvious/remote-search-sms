"""Cleaning up what comes in, telling whether a result matches, and fitting replies into SMS."""

import re
import unicodedata

from bs4 import BeautifulSoup

MAX_QUERY_CHARS = 200  # anything longer is a signature or boilerplate, not a question
MOST_PAGES = 6  # nobody pages through a novel by SMS

# Rogers puts "Rogers MMS" in front of the text itself, but a bare "Rogers" only
# counts as noise on its own line, or "who is Fred Rogers" would lose its answer.
# Garmin inReach appends a tracking URL when location sharing is enabled.
CARRIER_NOISE = re.compile(
    r"Rogers MMS|^\s*Rogers\s*$|This message is brought to you by[^\n]*"
    r"|Sent from my [^\n]*|https?://(?:inreachlink\.com|inreach\.garmin\.com)/\S+",
    re.IGNORECASE | re.MULTILINE,
)

# Words that carry no topic, so they never count as evidence that a result matches.
STOPWORDS = frozenset(
    """a an and are as at be been but by can did do does for from had has have how i if in
    is it its me my of on or that the their there these they this to was were what when
    where which who why will with you your""".split()  # noqa: SIM905 - reads better as prose
)


def clean_query(text: str) -> str:
    """Drop carrier boilerplate and collapse the rest to one line."""
    text = CARRIER_NOISE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def html_to_text(markup: str) -> str:
    soup = BeautifulSoup(markup, "html.parser")
    for tag in soup(["style", "script", "head"]):
        tag.decompose()
    return clean_query(soup.get_text("\n"))


def inline_text(markup: str) -> str:
    """The text of an HTML snippet whose tags sit mid-sentence, with nothing added between them."""
    return re.sub(r"\s+", " ", BeautifulSoup(markup, "html.parser").get_text()).strip()


def strip_refs(text: str) -> str:
    """Remove reference markers like [2] or [note] from prose."""
    return re.sub(r"\[[A-Za-z0-9]+\]", "", text).strip()


def words(text: str) -> list[str]:
    """Lowercase words with their accents dropped, so "Forêt" matches "foret"."""
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode("ascii")
    return re.findall(r"[a-z0-9]+", plain)


def content_words(text: str) -> set[str]:
    """Lowercase words of three or more letters that aren't stopwords."""
    return {w for w in words(text) if len(w) >= 3 and w not in STOPWORDS}


INFLECTIONS = ("s", "es", "ed", "d", "er", "ers", "ing", "ings", "ly", "y", "ies", "ied")


def _shares_stem(a: str, b: str) -> bool:
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 4:
        return False
    if len(short) >= 5 and a[:5] == b[:5]:
        return True
    if long.startswith(short) and long[len(short) :] in INFLECTIONS:
        return True
    # Also match paired inflections sharing a 4+ letter root, like purify/purified.
    prefix = 0
    while prefix < len(short) and a[prefix] == b[prefix]:
        prefix += 1
    return prefix >= 4 and a[prefix:] in INFLECTIONS and b[prefix:] in INFLECTIONS


def looks_relevant(query: str, title: str) -> bool:
    """True when a result's title overlaps what was asked.

    Wikipedia's search returns a hit for any query built from real words, so without
    this "how do I treat a blister" gets a summary of a memoir that mentions blisters.
    On a trail with no data, a confident wrong answer is worse than none.
    """
    # A query made only of short words ("AC/DC", "UV") still has to match something.
    asked = content_words(query) or set(words(query))
    return any(_shares_stem(t, q) for t in words(title) for q in asked)


def truncate(text: str, limit: int) -> str:
    """Trim to at most ``limit`` characters on a word boundary, ending in a plain '...'."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    if limit <= 3:  # no room for the dots, and text[:limit - 3] would slice from the end
        return text[: max(limit, 0)]
    cut = text[: limit - 3]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip() + "..."


GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM7_EXTENSION = frozenset("^{}\\[~]|€\f")

# One character outside GSM-7 makes Twilio send the whole reply as UCS-2, where a
# segment holds 67 characters and not 153, so a 300-character answer bills as 5.
# The brackets and the rest of GSM-7's extension table cost two characters each, so
# they're swapped too, which keeps a 300-character reply at two segments.
SMS_PUNCTUATION = str.maketrans(
    {
        "\N{LEFT SINGLE QUOTATION MARK}": "'",
        "\N{RIGHT SINGLE QUOTATION MARK}": "'",
        "\N{LEFT DOUBLE QUOTATION MARK}": '"',
        "\N{RIGHT DOUBLE QUOTATION MARK}": '"',
        "\N{MINUS SIGN}": "-",
        "\N{MULTIPLICATION SIGN}": "x",
        "\N{DIVISION SIGN}": "/",
        "\N{VULGAR FRACTION ONE HALF}": "1/2",
        "\N{VULGAR FRACTION ONE QUARTER}": "1/4",
        "\N{VULGAR FRACTION THREE QUARTERS}": "3/4",
        "\N{EURO SIGN}": "EUR",
        "\N{LATIN SMALL LIGATURE OE}": "oe",
        "\N{LATIN CAPITAL LIGATURE OE}": "OE",
        "\N{LATIN SMALL LETTER L WITH STROKE}": "l",
        "\N{LATIN CAPITAL LETTER L WITH STROKE}": "L",
        "\N{LATIN SMALL LETTER D WITH STROKE}": "d",
        "\N{LATIN CAPITAL LETTER D WITH STROKE}": "D",
        "\N{LATIN SMALL LETTER ETH}": "d",
        "\N{LATIN SMALL LETTER THORN}": "th",
        "\N{MICRO SIGN}": "u",
        "`": "'",
        "[": "(",
        "]": ")",
        "{": "(",
        "}": ")",
        "~": "-",
        "|": "/",
        "\\": "/",
        "\r": "",
        "\f": " ",
    }
)


def _is_ipa(char: str) -> bool:
    cp = ord(char)
    return 0x0250 <= cp <= 0x02FF or 0x1D00 <= cp <= 0x1DBF


def sms_text(text: str) -> str:
    """Fold text into GSM-7, keeping the accents it has (like é) and dropping the rest.

    Text in a script GSM-7 can't hold (like Japanese or Hindi) is sent as it is instead,
    as folding would empty it. Stray IPA phonetic symbols in an English reply are dropped
    rather than bumping the whole text into UCS-2.
    """
    text = text.translate(SMS_PUNCTUATION)
    out = []
    for c in text:
        if c in GSM7_BASIC:
            out.append(c)
        elif unicodedata.category(c) == "Pd":  # every dash Unicode knows of
            out.append("-")
        else:
            plain = unicodedata.normalize("NFKD", c).encode("ascii", "ignore").decode("ascii")
            if unicodedata.category(c).startswith("L"):
                if _is_ipa(c):
                    continue
                if not plain:
                    return text
            out.append(plain)
    return "".join(out)


def is_gsm7(text: str) -> bool:
    return all(c in GSM7_BASIC or c in GSM7_EXTENSION for c in text)


def sms_units(text: str) -> int:
    """Carrier billing units: GSM-7 septets (extension chars count twice) or UTF-16 code units."""
    if is_gsm7(text):
        return len(text) + sum(c in GSM7_EXTENSION for c in text)
    return len(text.encode("utf-16-le")) // 2


def sms_segments(text: str) -> int:
    """How many SMS a carrier bills ``text`` as, going by its encoding and length."""
    units = sms_units(text)
    single, multi = (160, 153) if is_gsm7(text) else (70, 67)
    return 1 if units <= single else -(-units // multi)


def more_marker(page: int, total: int) -> str:
    """What ends every page but the last, which says how many are left and how to get them."""
    return f" (more {page}/{total})"


def _fit(text: str, budget: int, gsm7: bool) -> str:
    """Longest prefix of ``text`` that fits in ``budget`` carrier units."""
    if gsm7 and not any(c in GSM7_EXTENSION for c in text[:budget]):
        return text[:budget]
    used = 0
    end = 0
    for ch in text:
        cost = (2 if ch in GSM7_EXTENSION else 1) if gsm7 else (2 if ord(ch) > 0xFFFF else 1)
        if used + cost > budget:
            break
        used += cost
        end += 1
    return text[:end]


def paginate(text: str, limit: int, most: int = MOST_PAGES) -> list[str]:
    """Split ``text`` into pages of at most ``limit`` units, each but the last marked.

    Past ``most`` pages the last one is cut short with '...'.
    """
    text = re.sub(r"\s+", " ", text).strip()
    room = limit - len(more_marker(most, most))
    if room < 20:  # too small to page, so it's just cut
        return [truncate(text, limit)]
    pages: list[str] = []
    while sms_units(text) > limit and len(pages) < most - 1:
        cut = _fit(text, room, is_gsm7(text))
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        if not cut:
            cut = text[:1]
        pages.append(cut.rstrip())
        text = text[len(cut) :].lstrip()
    if sms_units(text) > limit:
        cut = _fit(text, max(limit - 3, 0), is_gsm7(text))
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        pages.append((cut.rstrip() + "...") if limit > 3 else cut)
    else:
        pages.append(text)
    total = len(pages)
    return [p + more_marker(n, total) for n, p in enumerate(pages[:-1], 1)] + pages[-1:]
