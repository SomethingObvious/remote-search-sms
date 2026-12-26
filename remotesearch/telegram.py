"""A Telegram bot transport: messages in via getUpdates long-polling, replies out via sendMessage.

Polls api.telegram.org over HTTPS with no webhook, no public IP, and no SMS charges.
Works on airline free-messaging Wi-Fi, Starlink, and any minimal data connection.
"""

import logging
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

import requests

from .net import REQUEST_TIMEOUT
from .reply import Incoming
from .state import State, authorize_sender
from .text import clean_query

logger = logging.getLogger("remotesearch")

TELEGRAM_API = "https://api.telegram.org"


class TelegramError(Exception):
    """Telegram didn't answer, or turned the request down."""


class TelegramAuthError(TelegramError):
    """Telegram refused the bot token."""


class Bot:
    def __init__(self, token: str) -> None:
        self.token = token.strip()
        self.base = f"{TELEGRAM_API}/bot{self.token}"

    def call(self, method: str, **params: Any) -> Any:
        try:
            response = requests.post(
                f"{self.base}/{method}",
                json=params,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            # Never include self.base (which holds the bot token) in the message.
            raise TelegramError(
                f"Couldn't reach Telegram for {method} ({type(exc).__name__})"
            ) from None
        if response.status_code in (401, 404):
            raise TelegramAuthError("Telegram turned down the bot token")
        try:
            data = response.json()
        except ValueError:
            raise TelegramError(f"Telegram sent non-JSON ({response.status_code})") from None
        if not response.ok or not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description") if isinstance(data, dict) else response.text[:200]
            raise TelegramError(f"Telegram answered {response.status_code} to {method}: {desc}")
        return data.get("result")

    def me(self) -> dict[str, Any]:
        result = self.call("getMe")
        return result if isinstance(result, dict) else {}

    def updates(self, offset: int | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": 100, "timeout": 0, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        result = self.call("getUpdates", **params)
        if not isinstance(result, list):
            raise TelegramError("Telegram updates came back in an unexpected shape")
        return [u for u in result if isinstance(u, dict)]

    def send(self, chat_id: int | str, text: str) -> None:
        self.call("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True)


def make_telegram_sender(bot: Bot | None) -> Callable[[int | str, str], bool]:
    """Return ``send(chat_id, body) -> delivered``, logging only during a dry run."""

    def send(chat_id: int | str, body: str) -> bool:
        if bot is None:
            logger.info("Dry run, so not messaging Telegram %s: %s", chat_id, body)
            return True
        try:
            bot.send(chat_id, body)
        except TelegramError as exc:
            logger.error("Couldn't message Telegram %s: %s", chat_id, exc)
            return False
        return True

    return send


class TelegramInbox:
    """Messages sent to the Telegram bot that haven't been handled yet."""

    def __init__(
        self,
        bot: Bot,
        state: State,
        send: Callable[[int | str, str], bool],
        *,
        allowed: set[str],
        catch_up: bool = False,
        passcode: str = "",
        on_blocked: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.bot = bot
        self.state = state
        self.send = send
        self.allowed = allowed
        self.catch_up = catch_up
        self.passcode = passcode
        self.on_blocked = on_blocked

    def fetch(self) -> Iterator[Incoming]:
        box = self.state.data.get("telegram")
        first_run = not isinstance(box, dict)
        offset = int(box["offset"]) if isinstance(box, dict) and "offset" in box else None
        updates = self.bot.updates(offset=offset)
        if not updates:
            if first_run:
                self.state.data["telegram"] = {"offset": 0}
                self.state.save()
            return
        max_id = max(int(u.get("update_id", 0)) for u in updates)
        if first_run and not self.catch_up:
            self.state.data["telegram"] = {"offset": max_id + 1}
            self.state.save()
            logger.info("Skipping %d Telegram messages from before the first start", len(updates))
            return
        for update in sorted(updates, key=lambda u: int(u.get("update_id", 0))):
            uid = int(update.get("update_id", 0))
            self.state.data["telegram"] = {"offset": uid + 1}
            self.state.save()
            msg = update.get("message")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") or {}
            sender_info = msg.get("from") or {}
            chat_id = chat.get("id")
            user_id = sender_info.get("id") or chat_id
            if chat_id is None or user_id is None:
                continue
            raw_text = str(msg.get("text") or "")
            query = clean_query(raw_text)
            if not query:
                continue
            # Strip leading Telegram slash commands like /help, /start, or /weather@bot.
            if query.startswith("/"):
                head, sep, tail = query.lstrip("/").partition(" ")
                cmd = head.split("@", 1)[0]
                query = "help" if cmd.lower() == "start" else f"{cmd}{sep}{tail}".strip()
            sender = f"tg:{user_id}"
            ok, query = authorize_sender(
                sender,
                sender,
                query,
                via="Telegram",
                allowed=self.allowed,
                state=self.state,
                passcode=self.passcode,
                on_blocked=self.on_blocked,
            )
            if not ok:
                continue
            yield Incoming(sender, query, "telegram", partial(self.send, chat_id))
