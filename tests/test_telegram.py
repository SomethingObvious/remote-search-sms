import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import requests

from remotesearch.checks import telegram as check_telegram
from remotesearch.poller import Poller
from remotesearch.state import State
from remotesearch.telegram import (
    Bot,
    TelegramAuthError,
    TelegramError,
    TelegramInbox,
    make_telegram_sender,
)


class FakeResp:
    def __init__(self, status: int, data: Any) -> None:
        self.status_code = status
        self.ok = status < 400
        self.text = json.dumps(data)

    def json(self) -> Any:
        return json.loads(self.text)


class FakeTelegram:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.status = 200
        self.offsets: list[int | None] = []

    def __call__(self, url: str, *, json: dict[str, Any], **kw: Any) -> FakeResp:
        assert kw.get("allow_redirects") is False
        method = url.rsplit("/", 1)[-1]
        if self.status != 200:
            return FakeResp(self.status, {"ok": False, "description": "bad"})
        if method == "getMe":
            return FakeResp(200, {"ok": True, "result": {"id": 999, "username": "remote_bot"}})
        if method == "getUpdates":
            self.offsets.append(json.get("offset"))
            off = json.get("offset") or 0
            pending = [u for u in self.updates if u["update_id"] >= off]
            return FakeResp(200, {"ok": True, "result": pending})
        if method == "sendMessage":
            self.sent.append(json)
            return FakeResp(200, {"ok": True, "result": {"message_id": len(self.sent)}})
        return FakeResp(404, {"ok": False, "description": "not found"})


def update(uid: int, text: str, user_id: int = 123456) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "chat": {"id": user_id},
            "from": {"id": user_id},
            "text": text,
        },
    }


def test_telegram_skips_backlog_on_first_start_and_answers_new(tmp_path: Path) -> None:
    fake = FakeTelegram()
    fake.updates = [update(10, "old question")]
    bot = Bot("123:ABC")
    state = State(tmp_path / "s.json")
    inbox = TelegramInbox(bot, state, make_telegram_sender(bot), allowed={"tg:123456"})
    with patch("requests.post", fake):
        assert list(inbox.fetch()) == []
        fake.updates.append(update(11, "/start"))
        fake.updates.append(update(12, "calc 2+2"))
        got = list(inbox.fetch())
        assert [(m.sender, m.text, m.channel) for m in got] == [
            ("tg:123456", "help", "telegram"),
            ("tg:123456", "calc 2+2", "telegram"),
        ]
        assert got[1].send("calc: 2+2 = 4") is True
    assert fake.sent == [
        {"chat_id": 123456, "text": "calc: 2+2 = 4", "disable_web_page_preview": True}
    ]
    assert json.loads((tmp_path / "s.json").read_text())["telegram"]["offset"] == 13


def test_telegram_blocks_strangers_and_supports_passcode(tmp_path: Path) -> None:
    fake = FakeTelegram()
    fake.updates = [
        update(1, "help", user_id=777777),
        update(2, "trail99 calc 3+4", user_id=888888),
        update(3, "calc 5+5", user_id=888888),
    ]
    blocked: list[tuple[str, str, str]] = []
    bot = Bot("123:ABC")
    state = State(tmp_path / "s.json")
    inbox = TelegramInbox(
        bot,
        state,
        make_telegram_sender(bot),
        allowed={"tg:123456"},
        catch_up=True,
        passcode="trail99",
        on_blocked=lambda s, v, q: blocked.append((s, v, q)),
    )
    with patch("requests.post", fake):
        got = list(inbox.fetch())
    assert blocked == [("tg:777777", "Telegram", "help")]
    assert [(m.sender, m.text) for m in got] == [
        ("tg:888888", "calc 3+4"),
        ("tg:888888", "calc 5+5"),
    ]


def test_telegram_errors_never_leak_bot_token() -> None:
    secret = "999999:SUPER_SECRET_TOKEN"
    bot = Bot(secret)
    with (
        patch("requests.post", side_effect=requests.ConnectionError(f"failed {secret}")),
        pytest.raises(TelegramError) as caught,
    ):
        bot.me()
    assert secret not in str(caught.value)
    fake = FakeTelegram()
    fake.status = 401
    with patch("requests.post", fake), pytest.raises(TelegramAuthError):
        bot.me()


def test_telegram_check_and_poller_integration(tmp_path: Path) -> None:
    fake = FakeTelegram()
    fake.updates = [update(1, "calc 6*7")]
    config = {
        "ALLOWED_SENDERS": "tg:123456",
        "TELEGRAM_BOT_TOKEN": "123:ABC",
        "STATE_FILE": str(tmp_path / "s.json"),
    }
    with patch("requests.post", fake):
        res = check_telegram(config)
        assert res.ok is True
        assert "@remote_bot" in res.detail
        poller = Poller(config, catch_up=True)
        try:
            assert poller.poll() == 1
        finally:
            poller.close()
    assert fake.sent[0]["text"] == "calc: 6*7 = 42"
