"""Checking every inbox on a timer and within the reply caps, for the command and the page."""

import logging
import os
import threading
import time
from collections import deque
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from .android import Phone, PhoneAuthError, PhoneInbox, make_phone_texter
from .config import (
    ANDROID_KEYS,
    MAIL_KEYS,
    TELEGRAM_KEYS,
    TWILIO_KEYS,
    beside_config,
    phone_number,
    require,
    sender_entries,
    sender_list,
    setting,
)
from .mail import FolderError, LoginError, Mailbox, MailInbox, servers
from .reply import DEFAULT_SMS_CHARS, ONLINE_TEXT, Answerer, Incoming, Responder
from .sms import TwilioInbox, make_texter, twilio_client
from .state import DEFAULT_STATE_FILE, State, hold
from .telegram import Bot, TelegramAuthError, TelegramInbox, make_telegram_sender

logger = logging.getLogger("remotesearch")

TWILIO_MAX_CHARS = 1600  # Twilio rejects a longer body outright
DEFAULT_MAX_REPLIES = 10  # per poll, and every reply is a billed SMS
DEFAULT_MAX_PER_HOUR = 30
DEFAULT_INTERVAL = 5
MOST_BACKOFF = 300
FATAL_ERRORS = (LoginError, FolderError, PhoneAuthError, TelegramAuthError)


class Inbox(Protocol):
    def fetch(self) -> Iterable[Incoming]: ...


class HourlyCap:
    """Replies sent in the last hour across every inbox, kept in the state file.

    The per-poll cap alone lets a steady trickle of texts run up the bill, and a
    restart would reset a count kept in memory.
    """

    def __init__(self, state: State, most: int) -> None:
        self.state = state
        self.most = most
        self.warned = False

    def _recent(self) -> list[str]:
        cutoff = datetime.now(UTC) - timedelta(hours=1)
        sent = [t for t in self.state.data.get("sent", []) if datetime.fromisoformat(t) > cutoff]
        self.state.data["sent"] = sent
        return sent

    def reached(self) -> bool:
        if len(self._recent()) < self.most:
            self.warned = False
            return False
        if not self.warned:  # once per stretch at the cap, not once per poll
            logger.warning(
                "Sent %d replies in the last hour, which is MAX_REPLIES_PER_HOUR, so new "
                "questions wait until the hour has room again",
                self.most,
            )
            self.warned = True
        return True

    def count(self) -> None:
        self._recent().append(datetime.now(UTC).isoformat())
        self.state.save()


class Poller:
    """The inboxes a config sets up, and the loop that answers them.

    Building one checks the config, so a mistake stops it here with a SystemExit
    that says what to change, before anything is polled.
    """

    def __init__(
        self,
        config: dict[str, str],
        *,
        source: str | Path = "config.txt",
        dry_run: bool = False,
        catch_up: bool = False,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.limit = setting(config, "MAX_SMS_CHARS", DEFAULT_SMS_CHARS)
        if self.limit > TWILIO_MAX_CHARS:
            raise SystemExit(
                f"MAX_SMS_CHARS is {self.limit}, but Twilio won't send more than "
                f"{TWILIO_MAX_CHARS} characters in one text."
            )
        self.allowed, self.sender_limits = sender_entries(config)
        self.passcode = config.get("PASSCODE", "").strip()
        use_mail = any(config.get(k) for k in MAIL_KEYS)
        use_texts = any(s.startswith("+") for s in self.allowed)
        use_twilio = any(config.get(k) for k in TWILIO_KEYS)
        use_android = any(config.get(k) for k in ANDROID_KEYS)
        use_telegram = any(config.get(k) for k in TELEGRAM_KEYS)
        if not self.allowed and not self.passcode and not use_telegram:
            raise SystemExit(
                "ALLOWED_SENDERS is empty, so anyone who found the address or number would get "
                "replies. Set it to your +phone number, your carrier's gateway domain, a "
                "tg:123456789 Telegram ID or the email addresses that can ask."
            )
        if (
            not use_mail
            and not use_texts
            and not use_telegram
            and not (self.passcode and (use_twilio or use_android))
        ):
            raise SystemExit(
                f"{source} doesn't set up anything to watch. Set MAIL_ADDRESS and MAIL_PASSWORD "
                "to read email, TELEGRAM_BOT_TOKEN for Telegram, or put your +phone number in "
                "ALLOWED_SENDERS and set up Twilio or an Android phone to answer texts."
            )
        if use_texts and not use_twilio and not use_android:
            raise SystemExit(
                f"ALLOWED_SENDERS has a phone number, but {source} sets up nothing to text "
                "with. Fill in the Twilio settings or the Android phone's."
            )
        require(
            config,
            (MAIL_KEYS if use_mail else ())
            + (TWILIO_KEYS if use_twilio else ())
            + (ANDROID_KEYS if use_android else ())
            + (TELEGRAM_KEYS if use_telegram else ()),
            source,
        )
        self.interval = setting(config, "POLL_INTERVAL", DEFAULT_INTERVAL)
        self.max_replies = setting(config, "MAX_REPLIES_PER_POLL", DEFAULT_MAX_REPLIES)
        state_path = beside_config(config, "STATE_FILE", DEFAULT_STATE_FILE)
        # Lock before loading state or opening IMAP so a second instance fails cleanly.
        self._lock = None if dry_run else hold(state_path)
        self._closers: list[Any] = []
        try:
            self.state = State(state_path, dry_run=dry_run)
            self.responder = Responder(Answerer(config, self.limit), self.state)
            per_hour = setting(config, "MAX_REPLIES_PER_HOUR", DEFAULT_MAX_PER_HOUR)
            # Dry runs send nothing, so they don't use up the hour's replies.
            self.hourly = None if dry_run else HourlyCap(self.state, per_hour)
            self._data_lock = threading.Lock()
            self.recent: deque[dict[str, Any]] = deque(maxlen=50)
            self.blocked: deque[dict[str, Any]] = deque(maxlen=20)
            self.inboxes: list[Inbox] = []
            self._inbox_backoff: dict[int, tuple[int, float]] = {}

            client = twilio_client(config) if use_twilio else None
            phone = (
                Phone(config["ANDROID_URL"], config["ANDROID_USER"], config["ANDROID_PASSWORD"])
                if use_android
                else None
            )
            raw_from = config.get("TWILIO_PHONE_FROM", "").strip()
            twilio_from = phone_number(raw_from) or raw_from
            twilio_text = make_texter(None if dry_run else client, twilio_from)
            phone_text = make_phone_texter(None if dry_run else phone)
            # The phone's texts cost nothing past its plan, so it's used when both are set up.
            text = phone_text if phone else twilio_text
            raw_to = config.get("PHONE_TO", "").strip()
            to = phone_number(raw_to) or raw_to
            text_phone = partial(text, to) if (client or phone) and to else None
            text_number = text if (client or phone) else None
            # Someone texting by email gateway can't see the log, so a text says it's up.
            self.announce = text_phone if use_mail else None
            if use_mail:
                self.inboxes.append(self._mail_inbox(text_phone, text_number, catch_up))
            if (use_texts or self.passcode) and client:
                logger.info("Checking texts to %s", twilio_from)
                self.inboxes.append(
                    TwilioInbox(
                        client,
                        twilio_from,
                        self.state,
                        twilio_text,
                        allowed=self.allowed,
                        catch_up=catch_up,
                        passcode=self.passcode,
                        on_blocked=self._record_blocked,
                    )
                )
            if (use_texts or self.passcode) and phone:
                logger.info("Checking texts to the phone at %s", phone.display_url)
                self.inboxes.append(
                    PhoneInbox(
                        phone,
                        self.state,
                        phone_text,
                        allowed=self.allowed,
                        catch_up=catch_up,
                        passcode=self.passcode,
                        on_blocked=self._record_blocked,
                    )
                )
            if use_telegram:
                bot = Bot(config["TELEGRAM_BOT_TOKEN"])
                logger.info("Checking Telegram bot updates")
                self.inboxes.append(
                    TelegramInbox(
                        bot,
                        self.state,
                        make_telegram_sender(None if dry_run else bot),
                        allowed=self.allowed,
                        catch_up=catch_up,
                        passcode=self.passcode,
                        on_blocked=self._record_blocked,
                    )
                )
            if self.allowed:
                logger.info("Answering %s only", ", ".join(sorted(self.allowed)))
            elif self.passcode:
                logger.info("Answering senders with PASSCODE only")
            else:
                logger.info("Waiting for Telegram senders to be allowed on the Activity page")
        except BaseException:
            self.close()
            raise

    def _record_blocked(self, sender: str, via: str, preview: str) -> None:
        with self._data_lock:
            self.blocked.appendleft(
                {
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "sender": sender,
                    "via": via,
                    "question": preview[:120],
                }
            )

    def allow_sender(self, sender: str) -> None:
        """Live-allow a sender for SMS/Telegram inboxes and drop it from the blocked list."""
        with self._data_lock:
            self.allowed.add(sender)
            self.blocked = deque(
                (b for b in self.blocked if b["sender"] != sender), maxlen=self.blocked.maxlen
            )

    def snapshot_recent(self) -> list[dict[str, Any]]:
        with self._data_lock:
            return list(self.recent)

    def snapshot_blocked(self) -> list[dict[str, Any]]:
        with self._data_lock:
            return list(self.blocked)

    def _mail_inbox(self, text_phone: Any, text_number: Any, catch_up: bool) -> MailInbox:
        imap, smtp = servers(self.config)
        box = Mailbox(
            self.config["MAIL_ADDRESS"],
            self.config["MAIL_PASSWORD"],
            imap,
            self.config.get("MAIL_FOLDER") or "INBOX",
        )
        self._closers.append(box)
        inbox = MailInbox(
            box,
            smtp,
            allowed=self.allowed,
            sms_senders=sender_list(self.config, "REPLY_BY_SMS"),
            text_phone=text_phone,
            text_number=text_number,
            phone=phone_number(self.config.get("PHONE_TO", "")) or "",
            dry_run=self.dry_run,
            on_blocked=self._record_blocked,
        )
        if not catch_up:
            waiting = inbox.skip_waiting()
            if waiting:
                logger.info("Leaving %d unread messages from before the start alone", waiting)
        logger.info("Checking %s in %s", box.folder, box.address)
        return inbox

    def poll(self) -> int:
        """Answer what's waiting in every inbox, up to the caps, and return how many went out.

        Both caps are checked before the next message is taken, so whatever's left stays
        unread or unseen, and gets its answer on a later poll. When multiple inboxes are
        configured, a transient outage in one inbox backs off without starving the others.
        """
        replied = 0
        multi = len(self.inboxes) > 1
        now_m = time.monotonic()
        for idx, inbox in enumerate(self.inboxes):
            if self.hourly and self.hourly.reached():
                return replied
            if multi:
                fails, until = self._inbox_backoff.get(idx, (0, 0.0))
                if fails and now_m < until:
                    continue
            try:
                for incoming in inbox.fetch():
                    replied += self.answer(incoming)
                    if replied >= self.max_replies:
                        logger.warning(
                            "Sent %d replies this poll, which is the cap, so the rest wait",
                            self.max_replies,
                        )
                        return replied
                    if self.hourly and self.hourly.reached():
                        return replied
                self._inbox_backoff.pop(idx, None)
            except FATAL_ERRORS:
                raise
            except Exception as exc:
                if not multi:
                    raise
                fails = self._inbox_backoff.get(idx, (0, 0.0))[0] + 1
                delay = min(self.interval * 2**fails, MOST_BACKOFF)
                self._inbox_backoff[idx] = (fails, time.monotonic() + delay)
                logger.error(
                    "%s poll failed (%d in a row, retrying in %ds): %s",
                    type(inbox).__name__,
                    fails,
                    delay,
                    exc,
                )
        return replied

    def answer(self, incoming: Incoming) -> bool:
        """Reply to one question, returning whether the reply went out."""
        try:
            logger.info("Question from %s: %s", incoming.sender or "someone", incoming.text)
            asker = incoming.replies_to or incoming.sender
            limit = self.sender_limits.get(asker) or self.sender_limits.get(incoming.sender)
            reply, commit = self.responder.prepare(
                asker, incoming.text, incoming.channel, limit=limit
            )
            sent = incoming.send(reply)
            if sent:
                commit()
        except Exception as exc:  # one bad question shouldn't hold up the rest
            logger.error("Couldn't answer %s: %s", incoming.sender, exc)
            return False
        with self._data_lock:
            self.recent.appendleft(
                {
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "sender": incoming.sender,
                    "question": incoming.text,
                    "reply": reply,
                    "sent": sent,
                }
            )
        if sent and self.hourly:
            self.hourly.count()
        return sent

    def run(self, stop: threading.Event | None = None) -> None:
        """Poll until ``stop`` is set, backing off while polls keep failing."""
        stop = stop or threading.Event()
        if self.announce:
            self.announce(ONLINE_TEXT)
        failures = 0
        while not stop.is_set():
            try:
                self.poll()
                failures = 0
            except FATAL_ERRORS:
                raise  # retrying can't fix a refused password or missing folder
            except Exception as exc:  # mail servers and Twilio have short outages
                failures += 1
                logger.error("Poll failed (%d in a row): %s", failures, exc)
            pause(stop, max(self.interval, min(self.interval * 2**failures, MOST_BACKOFF)))

    def close(self) -> None:
        for closer in self._closers:
            closer.close()
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None


def pause(stop: threading.Event, seconds: float) -> None:
    """Wait until ``stop`` is set or ``seconds`` pass."""
    # A long Event.wait can't be interrupted by Ctrl-C on Windows, so it waits a second
    # at a time.
    end = time.monotonic() + seconds
    while not stop.is_set() and (left := end - time.monotonic()) > 0:
        stop.wait(min(left, 1))
