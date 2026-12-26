"""Trying each account and key in a config without answering anything."""

import imaplib
import smtplib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from . import ai
from .android import Phone, PhoneError, make_phone_texter
from .config import (
    ANDROID_KEYS,
    MAIL_KEYS,
    TELEGRAM_KEYS,
    TWILIO_KEYS,
    phone_number,
    sender_list,
)
from .mail import LoginError, Mailbox, MailboxError, search_terms, servers, smtp_login, split_host
from .net import SourceError
from .reply import Answerer
from .search import brave
from .telegram import Bot, TelegramError


@dataclass(frozen=True)
class Result:
    name: str
    ok: bool | None  # None when it isn't set up, so there was nothing to try
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def senders(config: dict[str, str]) -> Result:
    allowed = sender_list(config)
    if not allowed:
        if config.get("PASSCODE", "").strip():
            return Result("Allowed senders", True, "Passcode only.")
        if config.get("TELEGRAM_BOT_TOKEN", "").strip():
            return Result(
                "Allowed senders",
                True,
                "None yet. Message the Telegram bot and click Allow on Activity.",
            )
        return Result("Allowed senders", False, "Nobody is allowed yet, so nothing gets answered.")
    return Result("Allowed senders", True, ", ".join(sorted(allowed)))


def unfinished(name: str, keys: tuple[str, ...], config: dict[str, str]) -> Result | None:
    """A result for a part that's empty or half filled in, or None when it's all there."""
    if not any(config.get(k) for k in keys):
        return Result(name, None, "Not set up.")
    missing = [k for k in keys if not config.get(k)]
    if missing:
        return Result(
            name,
            False,
            f"{' and '.join(missing)} still {'needs' if len(missing) == 1 else 'need'} filling in.",
        )
    return None


def twilio(config: dict[str, str]) -> Result:
    if gap := unfinished("Twilio", TWILIO_KEYS, config):
        return gap
    from twilio.base.exceptions import TwilioException

    from .sms import twilio_client

    raw = config.get("TWILIO_PHONE_FROM", "").strip()
    number = phone_number(raw) or raw
    try:
        owned = twilio_client(config).incoming_phone_numbers.list(phone_number=number, limit=1)
    except TwilioException as exc:
        return Result("Twilio", False, f"Twilio turned down the SID and token ({exc}).")
    except OSError as exc:
        return Result("Twilio", False, f"Couldn't reach Twilio ({exc}).")
    if not owned:
        return Result("Twilio", False, f"The account has no number {number or '(none set)'}.")
    return Result("Twilio", True, f"Logged in, and {number} belongs to the account.")


def android(config: dict[str, str]) -> Result:
    if gap := unfinished("Android phone", ANDROID_KEYS, config):
        return gap
    phone = Phone(config["ANDROID_URL"], config["ANDROID_USER"], config["ANDROID_PASSWORD"])
    try:
        phone.inbox(datetime.now(UTC) - timedelta(days=1), limit=1)
    except PhoneError as exc:
        return Result("Android phone", False, f"{exc}.")
    return Result(
        "Android phone", True, f"Reached the phone at {phone.display_url}, and it lists texts."
    )


def telegram(config: dict[str, str]) -> Result:
    if gap := unfinished("Telegram", TELEGRAM_KEYS, config):
        return gap
    bot = Bot(config["TELEGRAM_BOT_TOKEN"])
    try:
        info = bot.me()
    except TelegramError as exc:
        return Result("Telegram", False, f"{exc}.")
    username = info.get("username")
    label = f"@{username}" if username else "the bot"
    return Result("Telegram", True, f"Connected as {label}.")


def mail(config: dict[str, str]) -> Result:
    if gap := unfinished("Email", MAIL_KEYS, config):
        return gap
    imap, smtp = servers(config)
    address, password = config.get("MAIL_ADDRESS", ""), config.get("MAIL_PASSWORD", "")
    box = Mailbox(address, password, imap, config.get("MAIL_FOLDER") or "INBOX")
    try:
        box.open()  # unseen() doesn't connect when no email address is allowed
        waiting = len(box.unseen(search_terms(sender_list(config))))
    except LoginError as exc:
        return Result("Email", False, f"{exc}. It needs an app password, not the normal one.")
    except (MailboxError, imaplib.IMAP4.error, OSError) as exc:
        return Result("Email", False, f"Couldn't read {box.folder} on {box.host} ({exc}).")
    finally:
        box.close()
    host = split_host(smtp, 465)[0]
    try:
        smtp_login(smtp, address, password).close()
    except (smtplib.SMTPException, OSError) as exc:
        return Result("Email", False, f"Reading works, but {host} won't send ({exc}).")
    return Result("Email", True, f"Reading {box.folder} and sending work. {waiting} waiting now.")


def model(config: dict[str, str]) -> Result:
    found = ai.model_from_config(config)
    if not found:
        return Result("AI answers", None, "Not set up.")
    said = ai.ask(found, "Reply with the word ready.", "Are you there?")
    if not said:
        return Result(
            "AI answers", False, f"{found.name} at {found.url} didn't answer. See the log."
        )
    return Result("AI answers", True, f"{found.name} at {found.provider} answered.")


def brave_search(config: dict[str, str]) -> Result:
    key = config.get("BRAVE_API_KEY", "")
    if not key:
        return Result("Brave Search", None, "Not set up, so the free engines are used.")
    try:
        hits = brave("tide tables", key)
    except SourceError as exc:
        return Result("Brave Search", False, f"Brave Search failed ({exc.why}).")
    return Result("Brave Search", True, f"Answered with {len(hits)} results.")


def commands(config: dict[str, str]) -> Result:
    table = Answerer(config).commands
    names = dict.fromkeys(c.words[0] for c in table.values())
    return Result("Commands", True, f"{len(names)} on: {' '.join(names)}")


TEST_TEXT = "Remote search can text you. Text ? or help to see the commands."


def send_test_text(config: dict[str, str], via: str = "") -> str:
    """Text PHONE_TO (or the first allowed +phone), returning the number, or raise ValueError.

    It goes through ``via``, "Twilio" or "Android phone", or the phone when both are set up.
    """
    from .sms import make_texter, twilio_client

    raw_to = config.get("PHONE_TO", "").strip()
    to = phone_number(raw_to) or raw_to
    if not to:
        try:
            phones = sorted(s for s in sender_list(config) if s.startswith("+"))
        except SystemExit:
            phones = []
        to = phones[0] if phones else ""
    if not to:
        raise ValueError("PHONE_TO isn't set, so there's nowhere to send a test text.")
    has_phone = via in ("", "Android phone") and all(config.get(k) for k in ANDROID_KEYS)
    has_twilio = via in ("", "Twilio") and all(config.get(k) for k in TWILIO_KEYS)
    if has_phone:
        name = "The phone"
        phone = Phone(config["ANDROID_URL"], config["ANDROID_USER"], config["ANDROID_PASSWORD"])
        texter = make_phone_texter(phone)
    elif has_twilio:
        name = "Twilio"
        raw_from = config["TWILIO_PHONE_FROM"].strip()
        texter = make_texter(twilio_client(config), phone_number(raw_from) or raw_from)
    else:
        what = via or "Neither Twilio nor an Android phone"
        raise ValueError(f"{what} isn't set up, so there's nothing to send a test text with.")
    if not texter(to, TEST_TEXT):
        raise ValueError(f"{name} didn't send the test text to {to}. The log says why.")
    return to


# Named here as well as in each Result, so a check that stops on a bad setting keeps its name.
CHECKS: tuple[tuple[str, Callable[[dict[str, str]], Result]], ...] = (
    ("Allowed senders", senders),
    ("Twilio", twilio),
    ("Android phone", android),
    ("Telegram", telegram),
    ("Email", mail),
    ("AI answers", model),
    ("Brave Search", brave_search),
    ("Commands", commands),
)


def run_one(config: dict[str, str], name: str) -> Result | None:
    """Run a single named check, or return None if ``name`` isn't known."""
    for check_name, check in CHECKS:
        if check_name.lower() == name.lower():
            try:
                return check(config)
            except SystemExit as exc:
                return Result(check_name, False, str(exc))
    return None


def run_all(config: dict[str, str]) -> list[Result]:
    """Every check, with a mistake in the config turned into a failed result."""
    results = []
    for name, check in CHECKS:
        try:
            results.append(check(config))
        except SystemExit as exc:  # the config's own explanation of what to change
            results.append(Result(name, False, str(exc)))
    return results
