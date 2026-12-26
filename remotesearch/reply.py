"""Turning one text into one answer, and sending a long answer a page at a time."""

import logging
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from . import ai, commands, net
from .commands.calc import implicit_calc, implicit_convert
from .commands.news import DEFAULT_REGION, edition
from .commands.reference import duckduckgo, wikipedia
from .config import beside_config, word_list
from .net import SourceError
from .places import extract_coords_footer, place_words
from .search import snippet_answer, web_results
from .state import State
from .text import MAX_QUERY_CHARS, STOPWORDS, paginate, sms_text, truncate, words

logger = logging.getLogger("remotesearch")

DEFAULT_SMS_CHARS = 300  # two GSM-7 segments hold 306
EMAIL_MAX_CHARS = 4000  # an email or Telegram reply has room for the whole answer
DEFAULT_PLUGINS = "plugins"

HELP_WORDS = frozenset({"help", "h", "?", "commands", "cmds"})
MORE_WORDS = frozenset({"more", "m", "next"})
PING_WORDS = frozenset({"ping", "status"})
LOC_WORDS = frozenset({"loc", "location"})
PLACE_COMMANDS = frozenset(
    {"weather", "forecast", "sun", "time", "tide", "avy", "road", "aqi", "marine"}
)
EMPTY_TEXT = "Your text came through empty. Text ? or help to see the commands."
NO_RESULT_TEXT = (
    "Couldn't find a good answer for '{target}'. Try a keyword instead of a whole "
    "question, or text help for the commands."
)
DOWN_TEXT = "{name} isn't answering right now ({why}). Try again in a few minutes."
NOTHING_MORE_TEXT = "There's nothing more to send. Text a new question, or help for the commands."
ONLINE_TEXT = "Remote search is running. Text ? or help to see the commands."


@dataclass(frozen=True)
class Incoming:
    """One question from one sender, and the way its answer goes back to them."""

    sender: str
    text: str
    channel: str  # "sms", "email", or "telegram"
    send: Callable[[str], bool]
    # Who a "more" for this answer comes from, when the answer goes somewhere other than
    # the sender. Gateway mail answered through Twilio gets its "more" from PHONE_TO.
    replies_to: str = ""


def down_text(exc: SourceError) -> str:
    return DOWN_TEXT.format(name=exc.name[:1].upper() + exc.name[1:], why=exc.why)


def attempt(source: Callable[[str], Any], arg: str) -> tuple[Any, SourceError | None]:
    """Call a source, returning its result and any outage instead of raising."""
    try:
        return source(arg), None
    except SourceError as exc:
        logger.warning("%s is down: %s", exc.name, exc.why)
        return None, exc
    except Exception as exc:  # a bug in one source still leaves the others to answer
        logger.warning("%s failed on %r: %s", getattr(source, "__name__", source), arg, exc)
        return None, None


def _split_command(query: str) -> tuple[str, str]:
    """Split ``query`` into (command_word, rest), handling 'w:Port Hardy' as well as 'w Tofino'."""
    first, _, rest = query.partition(" ")
    if first == "?":
        return "?", rest.strip()
    if ":" in first and not first.lower().startswith(("http:", "https:")):
        head, _, tail = first.partition(":")
        if head and tail and head.isalpha():
            return head.lower(), f"{tail} {rest}".strip()
    return first.lower().strip(":,?!."), rest.strip()


class Answerer:
    """Turns one question into one answer, with no idea who asked or how it'll be sent.

    Commands that take a second parameter get this, for ``config``, ``model``,
    ``limit``, ``search()`` and ``site_search()``.
    """

    def __init__(self, config: dict[str, str] | None = None, limit: int = DEFAULT_SMS_CHARS):
        self.config = config or {}
        self.limit = limit
        self.model = ai.model_from_config(self.config)
        try:
            edition(self.config.get("NEWS_REGION") or DEFAULT_REGION)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        plugins = beside_config(self.config, "PLUGINS_DIR", DEFAULT_PLUGINS)
        self.commands = commands.table(word_list(self.config, "COMMANDS_OFF"), plugins)

    def help_text(self) -> str:
        listed = dict.fromkeys(c.words[0] for c in self.commands.values() if c.listed)
        return f"Ask anything, or start with {' '.join(listed)}. help <word> for more"

    def _ai_limit(self, channel: str, limit: int, *, explicit_limit: bool) -> int:
        if channel != "sms" and not explicit_limit:
            return min(EMAIL_MAX_CHARS, 1200)
        return max(limit - 12, 80)

    def answer(
        self,
        query: str,
        *,
        location: str = "",
        channel: str = "sms",
        limit: int | None = None,
    ) -> str:
        """The whole answer to one text, before it's cut to fit an SMS."""
        query = re.sub(r"\s+", " ", query).strip()[:MAX_QUERY_CHARS].strip()
        if not query:
            return EMPTY_TEXT
        query, footer_coords = extract_coords_footer(query)
        if not query:
            return EMPTY_TEXT
        effective_loc = footer_coords or location or self.config.get("DEFAULT_LOCATION", "").strip()
        effective_limit = limit or self.limit
        ai_limit = self._ai_limit(channel, effective_limit, explicit_limit=limit is not None)

        key, rest = _split_command(query)
        if key in HELP_WORDS:
            if not rest:
                return self.help_text()
            asked = self.commands.get(rest.lower().strip(":,?!."))
            if asked:
                return asked.help
            # "help me ..." is a real question, so it goes on to the search.
        if key in PING_WORDS and not rest:
            now = net.now().astimezone()
            return f"ok, {now:%H:%M %Z}"
        if key == "ai" and rest:
            if not self.model:
                return "AI answers aren't set up. Add AI_API_KEY or AI_BASE_URL in config.txt."
            written = ai.direct_answer(self.model, rest, ai_limit)
            return f"ai: {written}" if written else self.web(rest, ai_limit=ai_limit)
        if key == "web" and rest and self.model is not None:
            return self.web(rest, use_ai=False)

        command = self.commands.get(key)
        if command:
            if not rest and not command.bare:
                if command.words[0] in PLACE_COMMANDS and effective_loc:
                    rest = effective_loc
                else:
                    return command.help
            if command.words[0] in PLACE_COMMANDS and rest.lower().strip("?!.") in (
                "here",
                "my location",
                "home",
            ):
                if effective_loc:
                    rest = effective_loc
                else:
                    return (
                        "No saved location yet. Text 'loc <place>' or 'loc 49.15,-125.90' "
                        "(or set DEFAULT_LOCATION in config.txt)."
                    )
            if not self._reads_as_prose(command, rest):
                result, down = attempt(lambda text: command(text, self), rest)
                if down:
                    return down_text(down)
                if result:
                    return f"{command.words[0]}: {result}"
                return self.web(rest or query, skip=command.run, ai_limit=ai_limit)

        # Offline shortcuts for unambiguous math or unit conversions without the command word.
        if (converted := implicit_convert(query)) is not None:
            return f"convert: {converted}"
        if (computed := implicit_calc(query)) is not None:
            return f"calc: {computed}"
        return self.web(query, ai_limit=ai_limit)

    @staticmethod
    def _reads_as_prose(command: commands.Command, rest: str) -> bool:
        if not command.loose or not rest:
            return False
        lowered = rest.lower()
        # "drive from Vancouver to Whistler" is a valid drive command, not prose.
        if command.words[0] == "drive" and lowered.startswith("from "):
            return False
        # "hours A&W Squamish" or "hours The Keg Vancouver" shouldn't trip stopword checks.
        if command.words[0] == "hours" and re.match(r"^[a-z]&[a-z]\b", lowered):
            return False
        first_token = place_words(rest).split()[:1]
        # "I" is a stopword, but "road I-75 GA" or "road A 15 QC" isn't a sentence.
        if first_token and any(c.isdigit() for c in first_token[0]):
            return False
        tokens = place_words(rest).split()
        if command.words[0] == "road" and len(tokens) >= 2 and any(c.isdigit() for c in tokens[1]):
            return False
        following = words(place_words(rest))[:1]
        return bool(following) and following[0] in STOPWORDS

    def web(
        self,
        query: str,
        skip: Callable[..., Any] | None = None,
        *,
        use_ai: bool = True,
        ai_limit: int | None = None,
    ) -> str:
        """Ask the instant answers, Wikipedia and a web search, and pick the best."""
        lookups = [s for s in (duckduckgo, wikipedia) if s != skip]
        want_ai = use_ai and self.model is not None
        # Without a model, check fast keyless lookups first so Brave/ddgs aren't burned or
        # stalled when DuckDuckGo Instant Answer or Wikipedia already answers.
        if not want_ai and lookups:
            with ThreadPoolExecutor(max_workers=len(lookups)) as pool:
                ref_results = list(pool.map(lambda s: attempt(s, query), lookups))
            reference = [found for found, _ in ref_results if found]
            if reference:
                return f"web: {reference[0]}"
            ref_downs = [down for _, down in ref_results if down]
            hits, search_down = attempt(self.search, query)
            found = snippet_answer(query, hits or [])
            if found:
                return f"web: {found}"
            if search_down:
                return down_text(search_down)
            if ref_downs:
                return down_text(ref_downs[0])
            return NO_RESULT_TEXT.format(target=truncate(query, 60))

        sources = [*lookups, self.search]
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            results = list(pool.map(lambda s: attempt(s, query), sources))
        # DuckDuckGo's instant answer beats Wikipedia, and both beat a search snippet.
        reference = [found for found, _ in results[:-1] if found]
        hits = results[-1][0] or []
        downs = [down for _, down in results if down]

        if want_ai and self.model and (reference or hits):
            written = ai.answer_from_results(
                self.model, query, hits, reference, ai_limit or self.limit
            )
            if written:
                return f"ai: {written}"
        found = reference[0] if reference else snippet_answer(query, hits)
        if found:
            return f"web: {found}"
        if downs:
            return down_text(downs[0])
        # The question is shortened so the advice after it still fits in the reply.
        return NO_RESULT_TEXT.format(target=truncate(query, 60))

    def search(self, query: str) -> list[Any]:
        return web_results(
            query,
            self.config.get("BRAVE_API_KEY", ""),
            self.config.get("NEWS_REGION", ""),
        )

    def site_search(self, site: str, query: str) -> str | None:
        """The best result for ``query`` from one site, written by the model when there is one."""
        hits = self.search(f"site:{site} {query}")
        if self.model and hits:
            written = ai.answer_from_results(self.model, query, hits, [], self.limit)
            if written:
                return written
        return snippet_answer(query, hits)

    def pages(
        self,
        query: str,
        channel: str = "sms",
        *,
        location: str = "",
        limit: int | None = None,
    ) -> list[str]:
        """Every message the answer to ``query`` goes out as."""
        effective_limit = limit or self.limit
        full = self.answer(query, location=location, channel=channel, limit=effective_limit)
        if channel in ("email", "telegram") and not limit:
            return [truncate(full, EMAIL_MAX_CHARS)]
        return paginate(sms_text(full), effective_limit)


def is_more(text: str) -> bool:
    return text.strip().lower().rstrip(".!?") in MORE_WORDS


def _is_utility(query: str) -> bool:
    key, rest = _split_command(query)
    if key in HELP_WORDS and (not rest or len(rest.split()) == 1):
        return True
    return key in PING_WORDS or key in LOC_WORDS


class Responder:
    """Answers each sender, and keeps the rest of a long SMS answer for when they text "more"."""

    def __init__(self, answerer: Answerer, state: State | None) -> None:
        self.answerer = answerer
        self.state = state

    def prepare(
        self,
        sender: str,
        text: str,
        channel: str = "sms",
        *,
        limit: int | None = None,
    ) -> tuple[str, Callable[[], None]]:
        """Build the reply and a commit callback so failed sends never lose pending pages."""

        def noop() -> None:
            return None

        if is_more(text):
            page = self.state.peek_page(sender) if self.state else None
            if not page:
                return NOTHING_MORE_TEXT, noop

            def consume() -> None:
                if self.state:
                    self.state.next_page(sender)

            return page, consume

        cleaned = re.sub(r"\s+", " ", text).strip()[:MAX_QUERY_CHARS].strip()
        cleaned, footer_coords = extract_coords_footer(cleaned)
        key, rest = _split_command(cleaned)
        if key in LOC_WORDS:
            reply_text = self._handle_loc(sender, rest, footer_coords=footer_coords)
            effective_limit = limit or self.answerer.limit
            if channel == "sms" or limit:
                reply_text = paginate(sms_text(reply_text), effective_limit)[0]
            return reply_text, noop

        saved_loc = self.state.location(sender) if self.state else ""
        pages = self.answerer.pages(text, channel, location=saved_loc, limit=limit)
        if (
            self.state
            and (channel == "sms" or limit)
            and (len(pages) > 1 or not _is_utility(cleaned))
        ):
            remainder = pages[1:]

            def store() -> None:
                if self.state:
                    self.state.set_pages(sender, remainder)

            return pages[0], store
        return pages[0], noop

    def _handle_loc(self, sender: str, rest: str, *, footer_coords: str = "") -> str:
        if rest.lower().strip("?!.") in ("here", "my location", "home"):
            if footer_coords:
                rest = footer_coords
            else:
                return (
                    "loc: include a place or coordinates, like 'loc Tofino' or 'loc 49.15,-125.9'."
                )
        if not rest and footer_coords:
            rest = footer_coords
        if not rest:
            current = (
                self.state.location(sender) if self.state else ""
            ) or self.answerer.config.get("DEFAULT_LOCATION", "").strip()
            if current:
                return (
                    f"loc: saved location is {current}. "
                    "Text 'loc <place>' to change or 'loc clear'."
                )
            return "loc: no saved location. Text 'loc Tofino' or 'loc 49.15,-125.90'."
        if rest.lower().strip("?!.") in ("clear", "off", "none", "reset"):
            if self.state:
                self.state.set_location(sender, "")
            return "loc: cleared your saved location."
        if self.state:
            self.state.set_location(sender, rest)
        return (
            f"loc: saved '{rest}'. Now 'weather here', 'tide here' or bare 'weather' will use it."
        )

    def reply(
        self,
        sender: str,
        text: str,
        channel: str = "sms",
        *,
        limit: int | None = None,
    ) -> str:
        text_out, commit = self.prepare(sender, text, channel, limit=limit)
        commit()
        return text_out
