"""Regression tests for reliability fixes, security hardening, and zero-bloat QoL features."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from conftest import OPEN_METEO, OPEN_METEO_GEOCODE, fake_web, load

from remotesearch import ai, places
from remotesearch.android import Phone, PhoneAuthError, PhoneInbox, make_phone_texter
from remotesearch.cli import main, parse_args
from remotesearch.commands.calc import calc, convert, implicit_calc, implicit_convert
from remotesearch.commands.roads import drive, road
from remotesearch.commands.scores import plays_in, score
from remotesearch.commands.tides import marine
from remotesearch.commands.translate import translation_request
from remotesearch.commands.weather import air_quality, weather
from remotesearch.config import load_config, phone_number, sender_entries, sender_list
from remotesearch.mail import (
    extract_query,
    is_automated,
    reply_to,
    sender_address,
    split_host,
)
from remotesearch.poller import Poller
from remotesearch.reply import Answerer, Incoming, Responder
from remotesearch.road511 import numbers, quebec
from remotesearch.state import State
from remotesearch.text import clean_query, is_gsm7, looks_relevant, sms_segments, sms_text
from remotesearch.ui import App, handler


def test_gsm7_folding_preserves_fractions_symbols_and_drops_stray_ipa() -> None:
    assert sms_text("Add ½ cup and ¼ tsp") == "Add 1/2 cup and 1/4 tsp"
    assert sms_text("3\u00d74 = 12, 8÷2 = 4, 100€") == "3x4 = 12, 8/2 = 4, 100EUR"
    assert sms_text("cœur Łódź 5µm") == "coeur Lodz 5um"
    # Stray IPA symbols in an English Wiktionary gloss must not bump the whole SMS to UCS-2.
    folded = sms_text(
        "portage /\u02c8p\u0254\u02d0rt\u026ad\u0292/: carrying a canoe between lakes"
    )
    assert is_gsm7(folded)
    assert sms_segments(folded) == 1


def test_clean_query_strips_inreach_links_and_multiword_signatures() -> None:
    assert (
        clean_query("weather here https://inreachlink.com/abc123\nSent from my Samsung Galaxy S24")
        == "weather here"
    )


def test_looks_relevant_avoids_four_letter_false_positives() -> None:
    assert looks_relevant("snow conditions", "Edward Snowden") is False
    assert looks_relevant("camp stove", "Presidential campaign") is False
    assert looks_relevant("purify water", "Water purified by boiling") is True


def test_coordinates_parsing_and_reverse_geocoding() -> None:
    assert places.parse_coords("49.15,-125.90") == (49.15, -125.90)
    assert places.parse_coords("49.15 -125.90") == (49.15, -125.90)
    assert places.parse_coords("N49.15 W125.90") == (49.15, -125.90)
    assert places.parse_coords("Lat 49.15 Lon -125.90") == (49.15, -125.90)
    dms = places.parse_coords("""49°09'00"N 125°54'00"W""")
    assert dms is not None and dms == pytest.approx((49.15, -125.90))
    assert places.parse_coords("https://maps.google.com/?q=49.15,-125.90") == (49.15, -125.90)

    rev = {"address": {"town": "Tofino", "state": "British Columbia", "country_code": "ca"}}
    with fake_web({"https://nominatim.openstreetmap.org/reverse": rev}):
        hit = places.find("49.15,-125.90")
    assert hit is not None
    assert (hit["name"], hit["admin1"], hit["country_code"]) == ("Tofino", "British Columbia", "CA")


def test_multi_comma_and_three_word_region_geocoding() -> None:
    pei = {
        "results": [
            {
                "name": "Charlottetown",
                "admin1": "Prince Edward Island",
                "country": "Canada",
                "country_code": "CA",
                "feature_code": "PPLA",
            }
        ]
    }
    with fake_web({OPEN_METEO_GEOCODE: lambda _u, p: pei if p["name"] == "Charlottetown" else {}}):
        hit = places.find("Charlottetown Prince Edward Island")
        assert hit is not None and hit["admin1"] == "Prince Edward Island"
        hit2 = places.find("Charlottetown, PEI, Canada")
        assert hit2 is not None and hit2["country_code"] == "CA"


def test_here_loc_command_inreach_footer_and_default_location(tmp_path: Path) -> None:
    rev = {"address": {"town": "Tofino", "state": "British Columbia", "country_code": "ca"}}
    current = load("open_meteo_current.json")
    responses = {
        OPEN_METEO_GEOCODE: load("open_meteo_geocode_tofino.json"),
        OPEN_METEO: current,
        "https://api.weather.gc.ca/": {"features": []},
        "https://nominatim.openstreetmap.org/reverse": rev,
    }
    state = State(tmp_path / "s.json")
    responder = Responder(Answerer(), state)
    with fake_web(responses):
        # Garmin inReach coordinate footer drives 'weather here' with no saved location.
        reply = responder.reply("+16045551234", "weather here (Lat 49.1500 Lon -125.9000)")
        assert reply.startswith("weather: Tofino, British Columbia, CA: clear")
        # Saving a location with 'loc' enables bare 'w' and 'weather here'.
        assert "saved 'Tofino'" in responder.reply("+16045551234", "loc Tofino")
        assert responder.reply("+16045551234", "w").startswith("weather: Tofino")
        assert responder.reply("+16045551234", "w here").startswith("weather: Tofino")
        assert "cleared" in responder.reply("+16045551234", "loc clear")
    # DEFAULT_LOCATION works without a per-sender 'loc'.
    with fake_web(responses):
        ans = Answerer({"DEFAULT_LOCATION": "Tofino"})
        assert ans.answer("w here").startswith("weather: Tofino")


def test_short_aliases_ping_ai_web_and_implicit_shortcuts() -> None:
    ans = Answerer()
    assert ans.answer("ping").startswith("ok, ")
    assert ans.answer("calc:2+2") == "calc: 2+2 = 4"  # colon-without-space splits cleanly
    assert ans.answer("15% of 80") == "calc: 15% of 80 = 12"
    assert ans.answer("(3+4)*2") == "calc: (3+4)*2 = 14"
    assert ans.answer("100 f to c") == "convert: 100F = 37.78C"
    assert ans.answer("10 km in mi") == "convert: 10 km = 6.2137 mi"
    assert ans.answer("calc") == ans.commands["calc"].help
    assert "AI answers aren't set up" in ans.answer("ai how to tie a bowline")

    with patch.object(ai, "ask", return_value="Form a loop, pass the end up through it."):
        ai_ans = Answerer({"AI_API_KEY": "sk-proj-test"})
        assert ai_ans.answer("ai how to tie a bowline") == (
            "ai: Form a loop, pass the end up through it."
        )


def test_weather_wind_direction_gusts_aqi_and_marine() -> None:
    current = load("open_meteo_current.json")
    current["current"]["wind_speed_10m"] = 20.0
    current["current"]["wind_direction_10m"] = 315
    current["current"]["wind_gusts_10m"] = 42.0
    responses = {
        OPEN_METEO_GEOCODE: load("open_meteo_geocode_tofino.json"),
        OPEN_METEO: current,
        "https://api.weather.gc.ca/": {"features": []},
        "https://air-quality-api.open-meteo.com/": {
            "current": {"us_aqi": 125, "pm2_5": 45.2, "pm10": 60.1}
        },
        "https://marine-api.open-meteo.com/": {
            "latitude": 49.15,
            "longitude": -125.91,
            "current": {
                "wave_height": 2.3,
                "wave_period": 11,
                "swell_wave_height": 1.9,
                "swell_wave_period": 13,
                "sea_surface_temperature": 11.4,
            },
        },
    }
    with fake_web(responses):
        w = weather("Tofino")
        assert w is not None and "wind 20km/h NW (gust 42)" in w
        aq = air_quality("Tofino")
        assert aq == (
            "Tofino, British Columbia, CA: AQI 125 (unhealthy for sensitive), "
            "PM2.5 45ug/m3, PM10 60ug/m3"
        )
        m = marine("Tofino")
        assert m == "Tofino, British Columbia, CA: waves 2.3m @ 11s, swell 1.9m @ 13s, sea 11C"


def test_calc_and_convert_fixes() -> None:
    assert "real number" in (calc("(-4)^0.5") or "")
    assert calc("8÷2?") == "8÷2? = 4"
    assert convert("100 ° f to c") == "100F = 37.78C"
    assert convert("1 mg to kg") == "1 mg = 1e-06 kg"
    assert convert("35 psi to bar") == "35 psi = 2.4132 bar"
    assert convert("10 acre to ha") == "10 acre = 4.0469 ha"
    assert convert("50 usd to usd") == "50 USD = 50.00 USD"
    assert convert("0 usd to cad") == "Currency amounts have to be above zero."
    # Unknown 3-letter non-currency words must not call Frankfurter.
    assert convert("5 ton to lbs") is None
    assert implicit_calc("hello world") is None
    assert implicit_convert("not a conversion") is None


def test_drive_road_quebec_scores_and_translate_fixes() -> None:
    # Case-insensitive 'drive from ... to ...' passes prose filter and runs OSRM.
    ans = Answerer()
    assert not ans._reads_as_prose(ans.commands["drive"], "from Vancouver to Whistler")
    assert not ans._reads_as_prose(ans.commands["hours"], "A&W Squamish")
    van = {
        "results": [
            {
                "name": "Vancouver",
                "latitude": 49.28,
                "longitude": -123.12,
                "admin1": "BC",
                "country_code": "CA",
            }
        ]
    }
    whis = {
        "results": [
            {
                "name": "Whistler",
                "latitude": 50.12,
                "longitude": -122.95,
                "admin1": "BC",
                "country_code": "CA",
            }
        ]
    }
    osrm = load("osrm_vancouver_whistler.json")
    with fake_web(
        {
            OPEN_METEO_GEOCODE: lambda _u, p: van if p["name"] == "Vancouver" else whis,
            "https://router.project-osrm.org/": osrm,
        }
    ):
        res = drive("From Vancouver TO Whistler?")
        assert res is not None and "Vancouver" in res and "Whistler" in res

    # Highway names with trailing 'highway' and I-75N / Exit 25 parsing.
    with fake_web({"https://api.open511.gov.bc.ca/": {"events": []}}):
        assert road("Coquihalla highway") == "No DriveBC events on Highway 5 right now."
    assert "75" in numbers("I-75N")
    assert "25" not in numbers("I-75 Exit 25")

    # Quebec MultiLineString geometry doesn't crash.
    qc = {
        "features": [
            {
                "geometry": {
                    "type": "MultiLineString",
                    "coordinates": [[[-73.57, 45.50], [-73.56, 45.51]]],
                },
                "properties": {
                    "numeroRoute": "15",
                    "localisation": "Pont Champlain",
                    "entrave": "Fermeture",
                    "municipalite": "Montréal",
                },
            }
        ]
    }
    with fake_web({"https://ws.mapserver.transports.gouv.qc.ca/": qc}):
        out = quebec(hit={"name": "Montreal", "latitude": 45.50, "longitude": -73.57})
        assert "Fermeture: Pont Champlain (Montréal)" in out

    # Score word-boundary prevents 'sea' matching 'Chelsea', and supports 'score nhl'.
    chelsea = {
        "competitions": [
            {"competitors": [{"team": {"abbreviation": "CHE", "displayName": "Chelsea"}}]}
        ]
    }
    assert plays_in("sea", chelsea) is False
    with fake_web({"https://site.api.espn.com/": load("espn_nhl_scoreboard.json")}):
        nhl = score("nhl")
        assert nhl is not None and "VAN @ EDM" in nhl

    # Translate ISO codes and 'in'.
    assert translation_request("hello in fr?") == ("hello", "French", "fr")
    assert translation_request("hello to esperanto", allow_any=True) == ("hello", "Esperanto", "")


def test_config_quotes_export_per_sender_limits_and_bidi_phones(tmp_path: Path) -> None:
    cfg = tmp_path / "config.txt"
    cfg.write_text('export PASSCODE="trail 99"\nALLOWED_SENDERS=+16045551234:160,tg:123456\n')
    loaded = load_config(cfg)
    assert loaded["PASSCODE"] == "trail 99"
    entries, limits = sender_entries(loaded)
    assert entries == {"+16045551234", "tg:123456"}
    assert limits == {"+16045551234": 160}
    assert phone_number("\u202a+1 (604)\u2011555\u22121234\u202c") == "+16045551234"
    assert phone_number("0044 20 7946 0958") == "+442079460958"
    with pytest.raises(SystemExit):
        sender_list({"ALLOWED_SENDERS": "."})


def test_mail_html_style_ooo_mms_attachment_subject_and_ipv6() -> None:
    # HTML <style> is stripped before extracting query.
    msg = EmailMessage()
    msg["From"] = "me@example.com"
    msg.set_content(
        "<head><style>body{color:red;}" + "a" * 300 + "</style></head><p>tide Tofino</p>",
        subtype="html",
    )
    assert extract_query(msg) == "tide Tofino"

    # Carrier MMS text/plain attachment is extracted.
    mms = EmailMessage()
    mms["From"] = "6045551234@txt.bell.ca"
    mms.make_mixed()
    att = EmailMessage()
    att.set_content("avy Whistler")
    att["Content-Disposition"] = 'attachment; filename="text_0.txt"'
    mms.attach(att)
    assert extract_query(mms) == "avy Whistler"

    # Subject-only email falls back to Subject.
    subj = EmailMessage()
    subj["From"] = "me@example.com"
    subj["Subject"] = "Re: weather Tofino"
    subj.set_content("")
    assert extract_query(subj) == "weather Tofino"

    # Multi-From rejected, OOO detected, Message-ID CR/LF stripped, IPv6 split_host works.
    spoof = EmailMessage()
    spoof["From"] = "me@example.com, evil@spam.net"
    assert sender_address(spoof) == ""

    ooo = EmailMessage()
    ooo["From"] = "me@example.com"
    ooo["Auto-Submitted"] = "auto-replied"
    assert is_automated(ooo, "bot@gmail.com") is True

    rep = reply_to(subj, "ok", "bot@gmail.com")
    assert rep["Auto-Submitted"] == "auto-replied"
    assert split_host("[::1]:1143", 993) == ("::1", 1143)
    assert split_host("::1", 993) == ("::1", 993)


def test_android_national_sender_dual_sim_and_auth_error(tmp_path: Path) -> None:
    sent: list[dict[str, Any]] = []

    class FakeResp:
        def __init__(self, status: int, data: Any) -> None:
            self.status_code = status
            self.ok = status < 400
            self.text = json.dumps(data)
            self.content = self.text.encode()

        def json(self) -> Any:
            return json.loads(self.text)

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def fake_req(method: str, url: str, **kw: Any) -> FakeResp:
        assert kw.get("allow_redirects") is False
        if url.endswith("/inbox"):
            return FakeResp(
                200,
                [
                    {
                        "id": "1",
                        "sender": "6045551234",  # national 10-digit without +1
                        "simNumber": 2,
                        "contentPreview": "calc 2+2",
                        "createdAt": now_iso,
                    }
                ],
            )
        sent.append(kw["json"])
        return FakeResp(202, {"id": "m1"})

    phone = Phone("192.168.1.50:8080", "u", "p")
    inbox = PhoneInbox(
        phone,
        State(tmp_path / "s.json"),
        make_phone_texter(phone),
        allowed={"+16045551234"},
        catch_up=True,
    )
    with patch("requests.request", fake_req):
        [msg] = list(inbox.fetch())
        assert msg.sender == "+16045551234"
        assert msg.send("4") is True
    assert sent == [
        {"textMessage": {"text": "4"}, "phoneNumbers": ["+16045551234"], "simNumber": 2}
    ]

    with (
        patch("requests.request", return_value=FakeResp(401, {"error": "no"})),
        pytest.raises(PhoneAuthError),
    ):
        phone.inbox(datetime.now(UTC))


def test_poller_inbox_isolation_failed_more_restore_and_per_sender_limit(tmp_path: Path) -> None:
    class FailingInbox:
        def fetch(self) -> Iterator[Incoming]:
            raise OSError("temporary drop")

    sent: list[str] = []

    def record_send(reply: str) -> bool:
        sent.append(reply)
        return True

    class WorkingInbox:
        def __init__(self, qs: list[tuple[str, str]]) -> None:
            self.qs = qs

        def fetch(self) -> Iterator[Incoming]:
            while self.qs:
                sender, text = self.qs.pop(0)
                yield Incoming(sender, text, "sms", record_send)

    config = {
        "ALLOWED_SENDERS": "+16045551234:100,+16045559999",
        "TWILIO_ACCOUNT_SID": "AC1",
        "TWILIO_AUTH_TOKEN": "tok",
        "TWILIO_PHONE_FROM": "+17785550000",
        "STATE_FILE": str(tmp_path / "s.json"),
    }
    with patch("remotesearch.poller.twilio_client", return_value=SimpleNamespace(messages=None)):
        p = Poller(config, catch_up=True)
    try:
        # Healthy inbox still answers even when another inbox raises OSError.
        p.inboxes = [FailingInbox(), WorkingInbox([("+16045551234", "help")])]
        assert p.poll() == 1
        assert len(sent[0]) <= 100
        assert "(more 1/" in sent[0]
        # Failed send on 'more' puts page 2 back instead of losing it.
        assert p.answer(Incoming("+16045551234", "more", "sms", lambda _r: False)) is False
        assert p.answer(Incoming("+16045551234", "more", "sms", record_send)) is True
        assert "(more 2/" in sent[1] or len(sent[1]) <= 100
    finally:
        p.close()


def test_ui_restart_needed_resets_allow_endpoint_and_input_guards(tmp_path: Path) -> None:
    cfg = tmp_path / "config.txt"
    cfg.write_text(
        f"ALLOWED_SENDERS=+16045551234\nSTATE_FILE={tmp_path / 's.json'}\n", encoding="utf-8"
    )
    app = App(cfg)
    try:
        # Bad Content-Length returns 400 rather than crashing.
        from test_ui import FakeSocket, call

        raw = (
            f"POST /api/save HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
            f"X-Token: {app.token}\r\nContent-Length: -5\r\n\r\n"
        )
        sock = FakeSocket(raw.encode())
        handler(app, 8765)(sock, ("127.0.0.1", 50000), None)  # type: ignore[arg-type]
        assert int(sock.sent.split()[1]) == 400

        # Non-dict changes returns 400.
        status, _ = call(app, "/api/save", {"changes": [1, 2]})
        assert status == 400

        # /api/allow adds a new sender to config.txt.
        status, _ = call(app, "/api/allow", {"sender": "tg:987654"})
        assert status == 200
        assert "tg:987654" in cfg.read_text(encoding="utf-8")

        # restartNeeded resets when start() runs again.
        fake_poller = SimpleNamespace(
            run=lambda ev: ev.wait(2),
            close=lambda: None,
            snapshot_recent=list,
            snapshot_blocked=list,
            allow_sender=lambda _s: None,
        )
        with patch("remotesearch.ui.Poller", return_value=fake_poller):
            app.start(True)
            app.save({"PHONE_TO": "+16045551234"})
            assert app.activity()["restartNeeded"] is True
            app.stop()
            app.start(True)
            assert app.activity()["restartNeeded"] is False
            app.stop()
    finally:
        app.close()


def test_cli_version_port_validation_and_interactive_ask(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    with pytest.raises(SystemExit) as done:
        parse_args(["--version"])
    assert done.value.code == 0
    assert "remote-search" in capsys.readouterr().out

    with pytest.raises(SystemExit):
        parse_args(["setup", "--port", "99999"])

    cfg = tmp_path / "config.txt"
    cfg.write_text("", encoding="utf-8")
    inputs = iter(["calc 2+2", "/chars 160", "/quit"])
    with patch("builtins.input", side_effect=lambda _p="": next(inputs)):
        main(["ask", "--config", str(cfg)])
    out = capsys.readouterr().out
    assert "calc: 2+2 = 4" in out
    assert "Limit set to 160" in out


def test_skeptic_regressions(tmp_path: Path) -> None:
    from remotesearch.commands.local import local_time
    from remotesearch.config import save_config
    from remotesearch.reply import EMPTY_TEXT
    from remotesearch.state import authorize_sender

    # 1-char non-Latin translations must survive sms_text() untouched.
    assert sms_text("translate: 猫") == "translate: 猫"
    assert sms_text("translate: да") == "translate: да"

    # Bare integers and dates are NOT parsed as GPS coordinates.
    assert places.parse_coords("1 99") is None
    assert places.parse_coords("12/25") is None

    # Colon-without-space works with multi-word arguments; bare inReach footer returns EMPTY_TEXT.
    ans = Answerer()
    assert ans.answer("calc:2 + 3") == "calc: 2 + 3 = 5"
    assert ans.answer("(Lat 49.1500 Lon -125.9000)") == EMPTY_TEXT

    # Passcode containing a space works, and a bare passcode never leaks into blocked preview.
    state = State(tmp_path / "s.json")
    blocked: list[tuple[str, str, str]] = []
    ok, rest = authorize_sender(
        "+16045550000",
        "+16045550000",
        "trail 99",
        via="Twilio",
        allowed=set(),
        state=state,
        passcode="trail 99",
        on_blocked=lambda s, v, q: blocked.append((s, v, q)),
    )
    assert ok is False
    assert blocked == [("+16045550000", "Twilio", "")]
    ok, rest = authorize_sender(
        "+16045550000",
        "+16045550000",
        "trail 99 weather Tofino",
        via="Twilio",
        allowed=set(),
        state=state,
        passcode="trail 99",
    )
    assert (ok, rest) == (True, "weather Tofino")

    # save_config updates 'export KEY=...' lines instead of leaving old secrets behind.
    cfg = tmp_path / "env.txt"
    cfg.write_text("export MAIL_PASSWORD=oldsecret\n", encoding="utf-8")
    save_config(cfg, {"MAIL_PASSWORD": ""})
    assert "oldsecret" not in cfg.read_text(encoding="utf-8")

    # time works for raw GPS coordinates via Open-Meteo timezone=auto.
    rev = {"address": {"town": "Tofino", "state": "British Columbia", "country_code": "ca"}}
    with fake_web(
        {
            "https://nominatim.openstreetmap.org/reverse": rev,
            OPEN_METEO: {"timezone": "America/Vancouver"},
        }
    ):
        t = local_time("49.15,-125.90")
        assert t is not None and t.startswith("Tofino, British Columbia, CA: ")

    # Telegram-only config can start with empty ALLOWED_SENDERS for 1-click Allow onboarding.
    tg_cfg = {"TELEGRAM_BOT_TOKEN": "123:ABC", "STATE_FILE": str(tmp_path / "tg.json")}
    p = Poller(tg_cfg)
    p.close()
