"""Web search through Brave when there's a key, then the engines the ddgs package scrapes."""

import logging
import time
from dataclasses import dataclass

from . import net
from .net import SourceError
from .text import inline_text, looks_relevant

logger = logging.getLogger("remotesearch")

# The ddgs backends, tried in this order. DuckDuckGo blocks automated searches after a
# burst, and the others scrape result pages that block or change now and then too.
# wikipedia and grokipedia are left out because they aren't web searches.
BACKENDS = ("duckduckgo", "brave", "mojeek", "yahoo", "google", "startpage")
# Seconds to wait before each retry once none of them answers. A backend that failed
# is left alone for 2 minutes after that, because asking it again on every text in
# between gets it blocked for longer.
RETRY_WAITS = (2, 5)
COOLDOWN = 120
_resting: dict[str, float] = {}  # backend name to the time.monotonic() it can be asked again


@dataclass(frozen=True)
class Hit:
    title: str
    snippet: str
    url: str


def ddgs_region(news_region: str = "") -> str:
    country, _, language = (news_region or "CA").partition(":")
    country = country.strip().lower() or "ca"
    language = language.strip().lower() or "en"
    return f"{country}-{language}"


def ddgs_search(query: str, region: str = "ca-en") -> list[Hit]:
    """Top five results from the first ddgs backend that answers."""
    from ddgs import DDGS

    down = SourceError("the web search", "it's limiting requests")
    ready = [b for b in BACKENDS if _resting.get(b, 0) <= time.monotonic()]
    if not ready:
        raise down
    for wait in (0, *RETRY_WAITS):
        time.sleep(wait)
        for n, backend in enumerate(ready):
            try:
                rows = DDGS(timeout=net.REQUEST_TIMEOUT).text(
                    query, region=region, max_results=5, backend=backend
                )
            except Exception as exc:
                # ddgs reports a block as "No results found" or a scraper error.
                logger.warning("The %s search failed (%s)", backend, exc)
                continue
            _resting.update(dict.fromkeys(ready[:n], time.monotonic() + COOLDOWN))
            return [
                Hit(
                    str(r.get("title") or ""),
                    str(r.get("body") or ""),
                    str(r.get("href") or ""),
                )
                for r in rows or []
                if isinstance(r, dict)
            ]
    _resting.update(dict.fromkeys(ready, time.monotonic() + COOLDOWN))
    raise down


def brave(query: str, key: str) -> list[Hit]:
    """Top five results from the Brave Search API."""
    data = net.get_json(
        "https://api.search.brave.com/res/v1/web/search",
        "Brave Search",
        params={"q": query, "count": 5},
        headers={"Accept": "application/json", "X-Subscription-Token": key},
    )
    results = ((data or {}).get("web") or {}).get("results") or []
    # Brave marks the matched words with <strong>, and those tags sit mid-sentence.
    return [
        Hit(
            inline_text(str(r.get("title") or "")),
            inline_text(str(r.get("description") or "")),
            str(r["url"]),
        )
        for r in results
        if isinstance(r, dict) and r.get("url")
    ]


def web_results(query: str, brave_key: str = "", news_region: str = "") -> list[Hit]:
    """Brave's API when there's a key, and the ddgs backends without one or when it fails."""
    if brave_key:
        try:
            return brave(query, brave_key)
        except SourceError as exc:
            logger.warning("Brave Search failed (%s), so trying the other engines", exc.why)
    return ddgs_search(query, region=ddgs_region(news_region))


def best_hit(query: str, hits: list[Hit]) -> Hit | None:
    """The first hit whose title or snippet overlaps what was asked."""
    return next((h for h in hits if looks_relevant(query, f"{h.title} {h.snippet}")), None)


def snippet_answer(query: str, hits: list[Hit]) -> str | None:
    hit = best_hit(query, hits)
    if not hit:
        return None
    title = hit.title.rstrip(" .")
    return f"{title}: {hit.snippet}" if hit.snippet else title
