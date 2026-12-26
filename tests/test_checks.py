from remotesearch.checks import (
    brave_search,
    mail,
    model,
    run_all,
    run_one,
    send_test_text,
    senders,
    twilio,
)
from remotesearch.net import SourceError
from remotesearch.search import Hit


def test_a_check_that_stops_early_is_still_shown_under_its_section() -> None:
    config = {
        "ALLOWED_SENDERS": "me@example.com",
        "MAIL_ADDRESS": "search@example.com",
        "MAIL_PASSWORD": "secret",
    }
    results = {r.name: r for r in run_all(config)}
    assert list(results) == [
        "Allowed senders",
        "Twilio",
        "Android phone",
        "Telegram",
        "Email",
        "AI answers",
        "Brave Search",
        "Commands",
    ]
    assert results["Email"].ok is False
    assert "IMAP_HOST" in results["Email"].detail
    assert results["Twilio"].ok is None
    assert results["Android phone"].ok is None
    assert results["Telegram"].ok is None


def test_a_half_filled_twilio_section_says_what_is_missing() -> None:
    result = twilio({"TWILIO_PHONE_FROM": "+15551234567"})
    assert result.ok is False
    assert result.detail == "TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN still need filling in."


def test_mail_reports_missing_password_before_connecting() -> None:
    res = mail({"MAIL_ADDRESS": "search@gmail.com"})
    assert res.ok is False
    assert res.detail == "MAIL_PASSWORD still needs filling in."


def test_senders_empty_and_run_one() -> None:
    assert senders({}).ok is False
    one = run_one({"ALLOWED_SENDERS": "+16045551234"}, "Allowed senders")
    assert one is not None and one.ok is True
    assert run_one({}, "unknown") is None


def test_model_and_brave_checks(monkeypatch) -> None:
    assert model({}).ok is None
    assert brave_search({}).ok is None
    monkeypatch.setattr("remotesearch.checks.ai.ask", lambda *_a: "ready")
    assert model({"AI_API_KEY": "sk-proj-test"}).ok is True
    monkeypatch.setattr("remotesearch.checks.ai.ask", lambda *_a: None)
    assert model({"AI_API_KEY": "sk-proj-test"}).ok is False
    monkeypatch.setattr("remotesearch.checks.brave", lambda *_a: [Hit("t", "s", "https://x.ca")])
    assert brave_search({"BRAVE_API_KEY": "k"}).ok is True
    monkeypatch.setattr(
        "remotesearch.checks.brave", lambda *_a: (_ for _ in ()).throw(SourceError("Brave", "401"))
    )
    assert brave_search({"BRAVE_API_KEY": "k"}).ok is False


def test_send_test_text_falls_back_to_first_allowed_phone(monkeypatch) -> None:
    sent: list[tuple[str, str]] = []

    def record(to: str, body: str) -> bool:
        sent.append((to, body))
        return True

    monkeypatch.setattr("remotesearch.checks.make_phone_texter", lambda _p: record)
    config = {
        "ALLOWED_SENDERS": "+16045551234,me@example.com",
        "ANDROID_URL": "http://192.168.1.50:8080",
        "ANDROID_USER": "u",
        "ANDROID_PASSWORD": "p",
    }
    assert send_test_text(config) == "+16045551234"
    assert sent[0][0] == "+16045551234"
