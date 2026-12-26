# Remote Search over SMS

Search the web from a phone that can text but has no data. A computer at home watches for questions, looks each one up in free web sources, and sends the answer back over SMS, Telegram, or email. I built it for trips with a bar of signal or a satellite link and no data, where `tide Tofino` or `w 49.15,-125.90` from a trailhead comes back as a normal text.

## Ways to Reach It

Texting your Twilio number is the simplest way over plain SMS. The computer polls Twilio's API for new texts, so there is no webhook or public address to set up, and listing your number in `ALLOWED_SENDERS` turns it on. That works from anything that sends ordinary SMS:

- An iPhone 14 or later on iOS 18, through Messages via satellite in Canada and the US, when your carrier supports SMS by satellite. You need to be outside with a clear view of the sky.
- Rogers Satellite in Canada or T-Mobile's T-Satellite in the US, which carry plain SMS to any number.
- A Garmin inReach. It has no fixed number of its own, and its texts go out from whichever Garmin gateway number is assigned. You can either click Allow on the Activity page after the first text arrives, or set an optional `PASSCODE` so texting `<passcode> <question>` from any rotating gateway number (or a friend's phone) trusts that number for 7 days. Add `:160` after an inReach number in `ALLOWED_SENDERS` (like `+15125551234:160,+16045551234`) to cap it at 160 characters while keeping 300 for your phone.

An old Android phone with a SIM can stand in for Twilio, which skips the per-text fees and the registration. It stays plugged in at home on the same network, running the free [SMS Gateway for Android](https://sms-gate.app) app (1.59 or newer) with its local server on. `ANDROID_URL`, `ANDROID_USER`, and `ANDROID_PASSWORD` come from that app's Local Server card. Turn off RCS chats in the phone's messages app, because texts from phones with RCS never reach the gateway, and turn off battery optimization for the app so Android does not put it to sleep. With both set up, it answers each text where it came in and uses the phone for texts to `PHONE_TO`.

A Telegram bot (`TELEGRAM_BOT_TOKEN` from `@BotFather`) works over HTTPS polling with no webhook and no SMS fees, which is handy on airline free-messaging Wi-Fi, Starlink, or travel SIMs. Add your numeric Telegram user ID as `tg:123456789` in `ALLOWED_SENDERS`, or message the bot once and click Allow on the Activity page.

It also reads an email inbox over IMAP, logging in with an app password. Gmail, iCloud, Fastmail, Yahoo, and AOL work with just the address and password, and any other provider needs `IMAP_HOST` and `SMTP_HOST`. Proton works through its Bridge app running on the same computer, with the password Bridge shows. Outlook and Hotmail mailboxes cannot be read, because Microsoft only lets them into IMAP with an OAuth sign-in. It only opens mail from the allowed senders and leaves everything else unread, though a separate address for this is still the simplest.

A text to that address through your carrier's SMS-to-email gateway (from something like `6045551234@txt.bell.ca`) gets its answer texted back through your Android phone or Twilio when either is set up (preferring the sender's own allowed number, then `PHONE_TO`), and emailed back to the gateway otherwise. Several carriers have closed their gateways (Rogers in 2023, AT&T in 2025), so that part depends on yours. From an inReach, text your Twilio or Android number rather than the email address, because Garmin's email reply only works through a web form.

## Commands

The first word picks the source and the rest is the question. Anything else is a web search (with offline shortcuts for plain arithmetic like `(3+4)*2` and unit conversions like `100 f to c`). Place commands accept town names, `lat,lon` or DMS coordinates, map links, and `here`.

| Text | Answer |
| --- | --- |
| `weather <place>` (`w`, `wx`), `forecast <place>` (`fc`) | Open-Meteo conditions (wind, gusts, alerts) or a 3-day forecast |
| `sun <place>`, `time <place>` (`tz`) | sunrise and sunset, or the local time |
| `tide <place>`, `marine <place>` (`swell`) | Canadian or NOAA tide stations (or Open-Meteo's tide model), wave and swell conditions |
| `avy <place>`, `aqi <place>` (`smoke`) | Avalanche Canada or avalanche.org ratings, Open-Meteo air quality and PM2.5 smoke |
| `road <town or highway>` (`hwy`, `511`) | closures and events from DriveBC, Québec 511, or the province's or state's 511 site |
| `drive <place> to <place>` | distance and time from OSRM, with no traffic |
| `calc`, `convert` (`conv`, `fx`), `translate` (`tr`) | arithmetic, units (including area and pressure) and ECB currency rates, MyMemory or AI translation |
| `news [topic]`, `score <team or league>` | Google News headlines, ESPN team or league (`score nhl`) scores |
| `hours <business> <town>` | opening hours, address, and phone from OpenStreetMap |
| `define` (`def`), `wiki`, `so` | Wiktionary, Wikipedia, Stack Overflow |
| `reddit`, `quora`, `youtube` (`yt`), `site <domain>` | a web search of that one site |
| `loc <place>`, `ping`, `ai <question>`, `web <query>` | save your `here` place, liveness check, direct model answer, or plain web without AI |
| `more` (`m`, `next`), `help` (`h`, `?`), `help <word>` | the next page of a long answer, the command list, or one command's details |

The news comes from the Google News edition in `NEWS_REGION`, which is a country code like `GB` for the English edition there, or `CA:fr` for the French one in Canada. It is `CA` unless you set it. Reddit's API is closed to personal apps and Quora has none, so those answers are the top search result's title and snippet. Replies are folded into GSM-7 and cut into 300-character pages, since one character outside GSM-7 bills a reply at more than twice as many segments.

It says so when it does not know. A result only counts when it overlaps what you asked, and the reply names its source, so a near miss is easy to spot.

With `AI_API_KEY` set, a model writes one short answer from the search results and says "I don't know" when they do not cover it. The key's prefix picks Anthropic, OpenAI, OpenRouter, Groq, Google or xAI, and `AI_BASE_URL` with `AI_MODEL` points it at any OpenAI-compatible server, like a local Ollama. The results are handed to it as untrusted text, and whatever it writes only goes back to whoever asked.

Web searches go through the ddgs package, which scrapes DuckDuckGo and moves on to the other engines it supports while DuckDuckGo is blocking. With `BRAVE_API_KEY` set, Brave's search API gets asked before any of them, and it is the dependable option because it is a real API.

## Setup

It needs Python 3.11 or newer.

```
python -m venv .venv
.venv/bin/pip install -e .             # .venv\Scripts\pip on Windows
.venv/bin/remote-search setup          # .venv\Scripts\remote-search on Windows
```

That opens a page on `127.0.0.1` that fills in `config.txt` for you, checks each account as you go, shows a question's answer the way your phone would get it, and starts it. You can also edit `config.txt` by hand from `config.example.txt`. Without `--config`, it checks `./config.txt`, `./.env`, and `~/.config/remote-search/config.txt` (or `%APPDATA%\remote-search\config.txt` on Windows). Environment variables with the same names win over the file.

```
remote-search ask "tide Tofino"        # one answer in the terminal, no accounts needed
remote-search ask                      # interactive SMS simulator with live 'more' and segment stats
remote-search check --text             # try every account and text PHONE_TO once (--via twilio|android)
remote-search run                      # answer texts, Telegram, and mail until Ctrl-C
remote-search run --once               # answer what's waiting and exit, for cron
remote-search run --dry-run            # log replies instead of sending them
remote-search run --log FILE           # log to a rotating FILE instead of the terminal
```

At startup it skips mail and texts that are already waiting on the first run, unless you pass `--catch-up` (which `--once` turns on automatically). Texts that arrive while it is stopped after that get answered once it is back, and the ones it has handled are kept in `STATE_FILE`. A dry run leaves all of that alone.

On an inReach, `MAX_SMS_CHARS=160` (or `+15125551234:160` in `ALLOWED_SENDERS`) keeps every reply to one message, which is about what Garmin passes through. A preset message like `weather here` works automatically when Garmin appends your GPS coordinates, or after you save a location with `loc <place>` or `DEFAULT_LOCATION`.

```
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest                       # offline tests
.venv/bin/python tests/live_smoke.py   # one real question to each keyless source
```

## Keep It Running

`remote-search run` stops when its terminal closes. To start it at every login on Windows, macOS, or Linux:

```
remote-search service install          # writes a Run entry, LaunchAgent, or systemd user unit
remote-search service status           # shows whether login start-up is installed
remote-search service uninstall        # removes it again
```

On Linux, run `loginctl enable-linger` if you want the systemd user unit to stay up while you are logged out. None of these restart it when it stops for a refused login or a mistake in the config, because retrying every few seconds could lock the mailbox. It cannot answer while the computer sleeps either, so set it to stay awake while plugged in.

## Your Own Commands

Every `.py` file in `plugins` is loaded at start, and `plugins/example.py` shows how to write one. A command is a function with the `@command("word")` decorator that gets the rest of the text and returns the answer, or `None` to send it on to a web search. Put words in `COMMANDS_OFF` (like `quora,youtube`) to turn built-in ones off, or use the Commands page of the setup.

## What It Won't Do

It will not start without `ALLOWED_SENDERS`, and it only ever answers the sender or `PHONE_TO`. The mail check trusts the From header, which can be forged, so the allowed senders are a filter and not a lock. Every reply is billed by Twilio or the phone's plan, so `MAX_REPLIES_PER_POLL` and `MAX_REPLIES_PER_HOUR` (30 by default, and kept across restarts) cap them, and questions past a cap wait for a later poll.

A US Twilio number needs A2P 10DLC registration before it can text US phones, and Canadian numbers bought since March 2025 need registering too. Twilio handles STOP and HELP itself on North American numbers, so a text of just STOP blocks every reply to that phone until it texts START.

The scraped engines all block automated searches after a burst now and then, and the reply says so once every one of them has. A Brave key is the fix if that keeps happening. The road answers outside BC and Quebec come from the 511 sites' own map pages, which are not a published API, so one can stop answering after a site update. A few provinces and most states are not covered at all.

## License

MIT, see [LICENSE](LICENSE).
