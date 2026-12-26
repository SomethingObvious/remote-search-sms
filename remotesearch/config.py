"""Settings from config.txt and the environment, the sender allowlist, and saving changes."""

import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Setting:
    key: str
    section: str
    label: str
    hint: str
    secret: bool = False


# Every setting there is, in the order the setup page and config.example.txt show them.
SETTINGS = (
    Setting(
        "ALLOWED_SENDERS",
        "Who Can Ask",
        "Allowed senders",
        "Phone numbers like +16045551234 (add :160 for an inReach), email addresses, "
        "carrier gateway domains like txt.bell.ca, or Telegram IDs like tg:123456789, "
        "separated by commas. Nobody else gets an answer.",
    ),
    Setting(
        "PHONE_TO",
        "Who Can Ask",
        "Your phone",
        "Your own number. Answers to gateway mail are texted here, along with test texts "
        "and the mail start-up text.",
    ),
    Setting(
        "PASSCODE",
        "Who Can Ask",
        "Passcode",
        "Optional. An unlisted number or Telegram chat can text '<passcode> <question>' "
        "to get an answer and be trusted for 7 days. Useful for rotating inReach numbers.",
        secret=True,
    ),
    Setting(
        "TWILIO_ACCOUNT_SID", "Twilio", "Account SID", "Starts with AC, on the Twilio console."
    ),
    Setting("TWILIO_AUTH_TOKEN", "Twilio", "Auth token", "Next to the SID.", secret=True),
    Setting("TWILIO_PHONE_FROM", "Twilio", "Twilio number", "The number people text, as +1..."),
    Setting(
        "ANDROID_URL",
        "Android Phone",
        "Phone address",
        "From the app's Local Server card, like http://192.168.1.50:8080.",
    ),
    Setting("ANDROID_USER", "Android Phone", "Username", "On the same card."),
    Setting("ANDROID_PASSWORD", "Android Phone", "Password", "On the same card.", secret=True),
    Setting(
        "TELEGRAM_BOT_TOKEN",
        "Telegram",
        "Bot token",
        "From @BotFather on Telegram. Polls with no webhook and costs nothing.",
        secret=True,
    ),
    Setting("MAIL_ADDRESS", "Email", "Address", "The mailbox it reads, like you@gmail.com."),
    Setting(
        "MAIL_PASSWORD",
        "Email",
        "App password",
        "An app password, not your normal one. Gmail and iCloud make them in account "
        "security, and Proton Bridge shows its own.",
        secret=True,
    ),
    Setting("MAIL_FOLDER", "Email", "Folder", "The folder or Gmail label to read. INBOX if empty."),
    Setting(
        "IMAP_HOST",
        "Email",
        "IMAP server",
        "Only needed outside Gmail, iCloud, Fastmail, Yahoo, AOL and Proton.",
    ),
    Setting("SMTP_HOST", "Email", "SMTP server", "As host:port, like smtp.example.com:587."),
    Setting(
        "REPLY_BY_SMS",
        "Email",
        "Answer by text",
        "Addresses or domains whose mail gets its answer as a text. Gateway numbers always do.",
    ),
    Setting("AI_API_KEY", "AI Answers", "API key", "Its prefix picks the provider.", secret=True),
    Setting(
        "AI_PROVIDER",
        "AI Answers",
        "Provider",
        "anthropic, openai, openrouter, groq, google or xai.",
    ),
    Setting("AI_MODEL", "AI Answers", "Model", "Leave empty for a small, cheap default."),
    Setting(
        "AI_BASE_URL",
        "AI Answers",
        "Base URL",
        "For a local server, like http://localhost:11434/v1.",
    ),
    Setting(
        "BRAVE_API_KEY",
        "Search",
        "Brave Search key",
        "Asked before the free engines, which block automated searches now and then.",
        secret=True,
    ),
    Setting(
        "NEWS_REGION", "Search", "News edition", "A country code like CA, or CA:fr for French."
    ),
    Setting(
        "DEFAULT_LOCATION",
        "Search",
        "Default place",
        "Used for 'weather here', 'tide here', or bare place commands. Name or lat,lon.",
    ),
    Setting(
        "COMMANDS_OFF",
        "Commands",
        "Turned off",
        "Command words to turn off, like avy or tide if you never need them.",
    ),
    Setting("PLUGINS_DIR", "Commands", "Plugin folder", "Every .py file here adds commands."),
    Setting(
        "MAX_SMS_CHARS", "Limits", "Characters per text", "300 by default. 160 for an inReach."
    ),
    Setting("MAX_REPLIES_PER_POLL", "Limits", "Replies per poll", "10 by default."),
    Setting(
        "MAX_REPLIES_PER_HOUR", "Limits", "Replies per hour", "30 by default, kept across restarts."
    ),
    Setting("POLL_INTERVAL", "Limits", "Seconds between checks", "5 by default."),
    Setting("STATE_FILE", "Limits", "State file", "remote-search-state.json by default."),
)
KEYS = tuple(s.key for s in SETTINGS)
TWILIO_KEYS = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_FROM")
MAIL_KEYS = ("MAIL_ADDRESS", "MAIL_PASSWORD")
ANDROID_KEYS = ("ANDROID_URL", "ANDROID_USER", "ANDROID_PASSWORD")
TELEGRAM_KEYS = ("TELEGRAM_BOT_TOKEN",)

# Where config.txt is, so relative paths in it don't depend on the folder it's run from.
CONFIG_DIR = "_CONFIG_DIR"

# E.164, which is how Twilio reports every number, as in +15551234567.
PHONE = re.compile(r"\+[1-9]\d{6,14}")
TELEGRAM_ID = re.compile(r"tg:\d{4,20}")
# Invisible directionality marks and Unicode dashes pasted from iOS/macOS Contacts.
PHONE_NOISE = re.compile(r"[\s().\-\u2010-\u2015\u2212\u200e\u200f\u202a-\u202e\u2066-\u2069]")
MAX_SENDER_CHARS = 1600


def default_config_path() -> Path:
    """Best default config file when --config wasn't given."""
    candidates = [Path("config.txt"), Path(".env")]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "remote-search" / "config.txt")
    candidates.append(Path.home() / ".config" / "remote-search" / "config.txt")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return Path("config.txt")


def _clean_value(raw: str) -> str:
    value = raw.strip().replace("\r", "").replace("\n", "")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return value


def load_config(path: str | Path) -> dict[str, str]:
    """Read ``KEY=value`` lines from ``path`` if it exists, with environment variables winning."""
    config: dict[str, str] = {}
    file = Path(path)
    if file.exists():
        for raw in file.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if line.startswith("export "):
                line = line[7:].strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                config[key.strip()] = _clean_value(value)
    for key in KEYS:
        env = os.environ.get(key)
        if env:
            cleaned = env.strip().replace("\r", "").replace("\n", "")
            if cleaned:
                config[key] = cleaned
    config[CONFIG_DIR] = str(file.resolve().parent)
    return config


def beside_config(config: dict[str, str], key: str, default: str) -> Path:
    """A path setting, read from the folder config.txt is in when it's relative."""
    path = Path(config.get(key) or default)
    return path if path.is_absolute() else Path(config.get(CONFIG_DIR, ".")) / path


def atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a unique 0600 temp file, cleaning up on any failure."""
    import sys
    import tempfile
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    # NamedTemporaryFile creates a unique 0600 file atomically on POSIX, avoiding races.
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temp = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(5):
            try:
                temp.replace(path)
                return
            except PermissionError:
                if sys.platform != "win32" or attempt == 4:
                    raise
                time.sleep(0.05)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def save_config(path: str | Path, changes: dict[str, str]) -> None:
    """Write ``changes`` into the file, keeping its comments and the order of its lines."""
    for key, value in changes.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"{key} has a line break in it, and each setting is one line.")
    file = Path(path)
    lines = file.read_text(encoding="utf-8-sig").splitlines() if file.exists() else []
    left = dict(changes)
    # The last copy of a key is the one load_config ends up with, so that's the one edited.
    for n, raw in reversed(list(enumerate(lines))):
        raw_key = raw.split("=", 1)[0].strip()
        key = raw_key[7:].strip() if raw_key.startswith("export ") else raw_key
        if "=" in raw and not raw.lstrip().startswith("#") and key in left:
            lines[n] = f"{key}={left.pop(key)}"
    lines += [f"{key}={value}" for key, value in left.items()]
    atomic_write(file, "\n".join(lines) + "\n")


def require(config: dict[str, str], keys: tuple[str, ...], path: str | Path) -> None:
    missing = [k for k in keys if not config.get(k)]
    if missing:
        raise SystemExit(
            f"Neither {path} nor the environment sets {', '.join(missing)}. "
            "config.example.txt shows what each one is."
        )


def setting(config: dict[str, str], key: str, default: int) -> int:
    """Read a config value that has to be a whole number of 1 or more."""
    raw = config.get(key) or str(default)
    if not raw.isdecimal() or int(raw) < 1:
        raise SystemExit(f"{key} has to be a whole number of 1 or more, not {raw!r}.")
    return int(raw)


def word_list(config: dict[str, str], key: str) -> frozenset[str]:
    """A comma-separated setting as lowercase words."""
    return frozenset(w.strip().lower() for w in config.get(key, "").split(",") if w.strip())


def phone_number(text: str) -> str | None:
    """Return ``text`` as a bare E.164 number, or None when it isn't one."""
    number = PHONE_NOISE.sub("", text)
    if number.startswith("00") and len(number) >= 9 and number.isdecimal():
        number = "+" + number[2:]
    return number if PHONE.fullmatch(number) else None


def _split_sender_limit(raw: str, key: str) -> tuple[str, int | None]:
    """Split an optional trailing ':160' character limit from a phone or Telegram sender entry."""
    entry = raw.strip().lower().lstrip("@")
    if not entry:
        return "", None
    limit: int | None = None
    if (entry.startswith("+") and ":" in entry) or (
        entry.startswith("tg:") and entry.count(":") == 2
    ):
        entry, _, suffix = entry.rpartition(":")
        limit = _parse_sender_limit(suffix, raw, key)
    return entry, limit


def _parse_sender_limit(suffix: str, raw: str, key: str) -> int:
    if not suffix.isdecimal() or not (1 <= int(suffix) <= MAX_SENDER_CHARS):
        raise SystemExit(
            f"{key} has {raw.strip()!r}, whose character limit has to be between 1 and "
            f"{MAX_SENDER_CHARS}."
        )
    return int(suffix)


def _valid_domain(domain: str) -> bool:
    labels = domain.split(".")
    return len(labels) >= 2 and all(labels)


def sender_entries(
    config: dict[str, str], key: str = "ALLOWED_SENDERS"
) -> tuple[set[str], dict[str, int]]:
    """Parse allowed senders and any per-sender ':N' character limits."""
    entries: set[str] = set()
    limits: dict[str, int] = {}
    for part in config.get(key, "").split(","):
        entry, limit = _split_sender_limit(part, key)
        if not entry:
            continue
        if entry.startswith("+"):
            number = phone_number(entry)
            if not number:
                raise SystemExit(
                    f"{key} has {part.strip()!r}, which isn't a phone number in the "
                    "+15551234567 form."
                )
            entry = number
        elif entry.startswith("tg:"):
            if not TELEGRAM_ID.fullmatch(entry):
                raise SystemExit(
                    f"{key} has {part.strip()!r}, which isn't a Telegram ID like tg:123456789."
                )
        else:
            local, sep, domain = entry.rpartition("@")
            if (sep and not local) or not _valid_domain(domain):
                raise SystemExit(
                    f"{key} has {part.strip()!r}, which isn't an email address, a domain, "
                    "a +15551234567 phone number or a tg:123456789 Telegram ID."
                )
        entries.add(entry)
        if limit is not None:
            limits[entry] = limit
    return entries, limits


def sender_list(config: dict[str, str], key: str = "ALLOWED_SENDERS") -> set[str]:
    """Parse a comma-separated list of addresses, bare domains, +phone numbers and tg: IDs."""
    return sender_entries(config, key)[0]


def sender_permitted(sender: str, allowed: set[str]) -> bool:
    """Match an email address by itself or its domain, a +number, or a tg: ID."""
    if sender.startswith(("+", "tg:")):
        return sender in allowed
    domain = sender.rpartition("@")[2]
    return sender in allowed or (bool(domain) and domain in allowed)
