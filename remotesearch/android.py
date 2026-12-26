"""An Android phone with a SIM as the texting gateway, through SMS Gateway for Android.

That app (https://sms-gate.app) serves a small API on the phone's address on the home
network. Texts in are listed from its /inbox, so there's no webhook here either.
"""

import logging
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import requests

from .config import phone_number
from .net import REQUEST_TIMEOUT, safe_url
from .reply import Incoming
from .state import Seen, State, authorize_sender
from .text import clean_query

logger = logging.getLogger("remotesearch")

# The inbox lists texts by when the phone got them, and a day's overlap covers a
# phone that was off for a while.
LOOKBACK = timedelta(days=1)
MOST_LISTED = 500  # the most /inbox gives back at once
INBOX_VERSION = "1.59"  # the first version of the app with /inbox


class PhoneError(Exception):
    """The phone didn't answer, or turned the request down."""


class PhoneAuthError(PhoneError):
    """The phone refused the username and password."""


class Phone:
    def __init__(self, url: str, user: str, password: str) -> None:
        self.url = url.strip().rstrip("/")
        if "://" not in self.url:
            self.url = f"http://{self.url}"
        self.display_url = safe_url(self.url)
        self.auth = (user, password)

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = requests.request(
                method,
                self.url + path,
                auth=self.auth,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
                **kwargs,
            )
        except requests.RequestException as exc:
            raise PhoneError(
                f"The phone at {self.display_url} didn't answer. Check that SMS Gateway's local "
                f"server is on and the phone is on this network ({type(exc).__name__})"
            ) from None
        if response.status_code == 401:
            raise PhoneAuthError(
                f"The phone at {self.display_url} turned down the username and password"
            )
        if response.status_code == 404 and path.startswith("/inbox"):
            raise PhoneError(
                f"SMS Gateway on the phone can't list texts. Update it to {INBOX_VERSION} or newer"
            )
        if not response.ok:
            raise PhoneError(
                f"The phone at {self.display_url} answered {response.status_code} to {path}: "
                f"{response.text[:200]}"
            )
        try:
            return response.json() if response.content else None
        except ValueError:
            raise PhoneError(
                f"The phone at {self.display_url} sent back something that isn't JSON"
            ) from None

    def inbox(self, since: datetime, limit: int = MOST_LISTED) -> list[dict[str, Any]]:
        """Texts the phone got since ``since``, newest first."""
        listed = self.call(
            "GET",
            "/inbox",
            params={
                "type": "SMS",
                "from": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "limit": limit,
            },
        )
        if not isinstance(listed, list):
            raise PhoneError(f"The phone's inbox came back as {type(listed).__name__}, not a list")
        return [m for m in listed if isinstance(m, dict)]

    def send(self, to: str, body: str, sim_number: int | None = None) -> None:
        payload: dict[str, Any] = {"textMessage": {"text": body}, "phoneNumbers": [to]}
        if isinstance(sim_number, int) and sim_number > 1:
            payload["simNumber"] = sim_number
        self.call("POST", "/messages", json=payload)


def make_phone_texter(phone: Phone | None) -> Callable[..., bool]:
    """Return ``text(to, body, sim_number=None) -> sent``, logging only when there's no phone."""

    def text(to: str, body: str, sim_number: int | None = None) -> bool:
        if phone is None:
            logger.info("Dry run, so not texting %s: %s", to or "PHONE_TO", body)
            return True
        try:
            phone.send(to, body, sim_number=sim_number)
        except PhoneError as exc:
            logger.error("Couldn't text %s: %s", to, exc)
            return False
        return True

    return text


def _match_national(raw: str, allowed: set[str]) -> str:
    """Match a national / '+'-less Android sender uniquely against E.164 numbers in allowed."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 10:
        return ""
    matches = [n for n in list(allowed) if n.startswith("+") and n[1:].endswith(digits)]
    return matches[0] if len(matches) == 1 else ""


def _received(message: dict[str, Any]) -> datetime:
    try:
        return datetime.fromisoformat(str(message.get("createdAt"))).astimezone(UTC)
    except ValueError:
        return datetime.now(UTC)


def _key(message: dict[str, Any]) -> str:
    # The app's id is a 32-bit hash of the text, so the time and sender come along with it.
    return f"{message.get('id')}|{message.get('createdAt')}|{message.get('sender')}"


class PhoneInbox:
    """Texts to the Android phone that haven't been handled yet, oldest first."""

    def __init__(
        self,
        phone: Phone,
        state: State,
        text: Callable[..., bool],
        *,
        allowed: set[str],
        catch_up: bool = False,
        passcode: str = "",
        on_blocked: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.phone = phone
        self.state = state
        self.text = text
        self.allowed = allowed
        self.catch_up = catch_up
        self.passcode = passcode
        self.on_blocked = on_blocked

    def fetch(self) -> Iterator[Incoming]:
        seen = Seen(self.state, "android", LOOKBACK)
        listed = self.phone.inbox(seen.since)
        if len(listed) >= MOST_LISTED:
            # A day of texts to one person's phone is nowhere near 500, so there's no paging.
            logger.warning(
                "The phone listed %d texts at once, so older ones may be missed", MOST_LISTED
            )
        for message in seen.fresh(listed, _key, _received, catch_up=self.catch_up):
            seen.handled(_key(message), _received(message))
            raw = str(message.get("sender") or "")
            sender = phone_number(raw) or _match_national(raw, self.allowed)
            query = clean_query(str(message.get("contentPreview") or ""))
            ok, query = authorize_sender(
                sender,
                raw,
                query,
                via="Android phone",
                allowed=self.allowed,
                state=self.state,
                passcode=self.passcode,
                on_blocked=self.on_blocked,
            )
            if not ok:
                continue
            if not query:
                logger.warning("A text from %s had nothing in it to answer", sender)
                continue
            sim = message.get("simNumber")
            send = (
                partial(self.text, sender, sim_number=sim)
                if isinstance(sim, int) and sim > 1
                else partial(self.text, sender)
            )
            yield Incoming(sender, query, "sms", send)
        seen.finish()
