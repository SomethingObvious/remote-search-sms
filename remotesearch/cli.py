"""The remote-search command: setup, ask, check, run and service."""

import argparse
import logging
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__
from .config import default_config_path, load_config, setting

logger = logging.getLogger("remotesearch")
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


def positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"has to be 1 or more, not {value}")
    return value


def valid_port(text: str) -> int:
    value = positive(text)
    if value > 65535:
        raise argparse.ArgumentTypeError(f"has to be between 1 and 65535, not {value}")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="remote-search",
        description="Answer questions texted from a phone that has signal but no data.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config", default=None, help="the config file (defaults to config.txt if present)"
    )
    parser.add_argument("--verbose", action="store_true", help="log debug detail")
    # The same two after the action. SUPPRESS keeps a subparser's defaults from
    # overwriting what was given before it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="the config file")
    common.add_argument(
        "--verbose", action="store_true", default=argparse.SUPPRESS, help="log debug detail"
    )
    sub = parser.add_subparsers(
        dest="action", metavar="{setup,ask,check,run,service}", required=True
    )

    setup = sub.add_parser("setup", parents=[common], help="open the setup page in a browser")
    setup.add_argument("--port", type=valid_port, default=8765, help="8765 unless it's taken")
    setup.add_argument("--no-browser", action="store_true", help="print the address instead")

    ask_p = sub.add_parser(
        "ask",
        parents=[common],
        help="answer a question here (or start an interactive SMS simulator with no question)",
    )
    ask_p.add_argument("question", nargs="*")
    ask_p.add_argument(
        "--chars", type=positive, help="characters per text, MAX_SMS_CHARS if not set"
    )
    ask_p.add_argument(
        "--stats", action="store_true", help="print character, segment and encoding stats to stderr"
    )

    check_p = sub.add_parser(
        "check", parents=[common], help="try every account and key in the config"
    )
    check_p.add_argument("--text", action="store_true", help="also send a test text to PHONE_TO")
    check_p.add_argument(
        "--via",
        choices=("twilio", "android"),
        default="",
        help="send the test text through Twilio or the Android phone",
    )

    run_p = sub.add_parser("run", parents=[common], help="answer texts and mail until Ctrl-C")
    run_p.add_argument(
        "--once", action="store_true", help="answer what's waiting and exit, for cron"
    )
    run_p.add_argument("--dry-run", action="store_true", help="log replies instead of sending them")
    run_p.add_argument(
        "--catch-up", action="store_true", help="also answer what was waiting at start"
    )
    run_p.add_argument("--log", metavar="FILE", help="add to this file instead of the terminal")

    svc = sub.add_parser(
        "service", parents=[common], help="install, check, or remove start-at-login"
    )
    svc.add_argument("command", choices=("install", "uninstall", "status"))
    svc.add_argument("--log", metavar="FILE", help="log file for the installed service")
    return parser.parse_args(argv)


def _page_stats(text: str, index: int = 0, total: int = 0) -> str:
    from .text import is_gsm7, sms_segments

    encoding = "GSM-7" if is_gsm7(text) else "UCS-2"
    segs = sms_segments(text)
    unit = "seg" if segs == 1 else "segs"
    prefix = f"{index}/{total} · " if total else ""
    return f"[{prefix}{len(text)} chars · {segs} {unit} · {encoding}]"


def ask(config: dict[str, str], question: str, chars: int | None, *, stats: bool = False) -> None:
    from .reply import DEFAULT_SMS_CHARS, Answerer

    limit = chars or setting(config, "MAX_SMS_CHARS", DEFAULT_SMS_CHARS)
    if not question:
        interactive_ask(config, limit)
        return
    pages = Answerer(config, limit).pages(question)
    print("\n\n".join(pages))
    if stats:
        for i, p in enumerate(pages, 1):
            print(_page_stats(p, i, len(pages)), file=sys.stderr)


def interactive_ask(config: dict[str, str], limit: int) -> None:
    """Interactive SMS simulator with live 'more' paging, '/chars N', and segment counts."""
    from .reply import Answerer, Responder
    from .state import State

    state = State(None, dry_run=True)
    responder = Responder(Answerer(config, limit), state)
    print(
        f"Remote Search SMS simulator ({limit} chars/text). "
        "Type a question, 'more', '/chars 160', or '/quit'."
    )
    while True:
        try:
            line = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        if line.lower() in ("/quit", "/exit", "quit", "exit"):
            return
        if line.lower().startswith("/chars"):
            arg = line[6:].strip()
            if arg.isdecimal() and 1 <= int(arg) <= 1600:
                limit = int(arg)
                responder.answerer.limit = limit
                print(f"Limit set to {limit} characters per text.")
            else:
                print("Use '/chars 160' or '/chars 300' (1 to 1600).")
            continue
        reply = responder.reply("cli", line, "sms", limit=limit)
        print(reply)
        print(_page_stats(reply), file=sys.stderr)


def check(config: dict[str, str], text: bool, via: str = "") -> int:
    from .checks import run_all, send_test_text

    results = run_all(config)
    failed = any(r.ok is False for r in results)
    for result in results:
        mark = {True: "ok  ", False: "FAIL", None: "--  "}[result.ok]
        print(f"{mark} {result.name}: {result.detail}")
    if text:
        via_label = {"twilio": "Twilio", "android": "Android phone"}.get(via, "")
        try:
            print(f"ok   Test text: sent to {send_test_text(config, via_label)}")
        except ValueError as exc:
            print(f"FAIL Test text: {exc}")
            failed = True
    return 1 if failed else 0


def run(config: dict[str, str], args: argparse.Namespace, config_path: Path) -> None:
    from .android import PhoneAuthError
    from .mail import LoginError, MailboxError
    from .poller import Poller
    from .telegram import TelegramAuthError

    poller: Poller | None = None
    stop = threading.Event()
    previous_sigterm = None
    if hasattr(signal, "SIGTERM"):
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, lambda *_args: stop.set())
    try:
        # A --once run from cron would otherwise set aside everything waiting, every time.
        catch_up = args.catch_up or args.once
        poller = Poller(config, source=config_path, dry_run=args.dry_run, catch_up=catch_up)
        if args.once:
            count = poller.poll()
            logger.info("Sent %d %s", count, "reply" if count == 1 else "replies")
        else:
            poller.run(stop)
    except LoginError as exc:
        raise SystemExit(f"{exc}. Check MAIL_PASSWORD, which has to be an app password.") from None
    except (MailboxError, PhoneAuthError, TelegramAuthError) as exc:
        raise SystemExit(f"{exc}.") from None
    except KeyboardInterrupt:
        pass  # Ctrl-C is how it's meant to be stopped
    finally:
        if previous_sigterm is not None and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, previous_sigterm)
        if poller:
            poller.close()


def _configure_logging(log: str | None, verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if log:
        handler: logging.Handler = RotatingFileHandler(
            log, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
        )
        handler.setFormatter(fmt)
        logging.basicConfig(handlers=[handler], force=True)
    else:
        logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    # Only this package logs at INFO. Twilio's client logs every request at INFO,
    # account SID included.
    log = getattr(args, "log", None)
    _configure_logging(log, args.verbose)
    config_path = Path(args.config) if args.config else default_config_path()
    config = load_config(config_path)

    if args.action == "ask":
        ask(config, " ".join(args.question), args.chars, stats=args.stats)
    elif args.action == "check":
        if not config_path.exists() and len(config) <= 1:
            print(
                f"No config file at {config_path.resolve()}. "
                "Run 'remote-search setup' to create one in your browser."
            )
            sys.exit(1)
        sys.exit(check(config, args.text, args.via))
    elif args.action == "run":
        try:
            if not config_path.exists() and len(config) <= 1:
                raise SystemExit(
                    f"No config file at {config_path.resolve()}. "
                    "Run 'remote-search setup' to create one in your browser."
                )
            run(config, args, config_path)
        # Started at login there's no terminal, so why it stopped has to be in the log.
        except SystemExit as exc:
            if log and exc.code not in (None, 0):
                logger.error("Stopped: %s", exc.code)
            raise
        except Exception:
            if log:
                logger.exception("Stopped")
            raise
    elif args.action == "setup":
        from .ui import serve

        serve(config_path, args.port, open_browser=not args.no_browser)
    elif args.action == "service":
        from . import service

        if args.command == "install":
            print(service.install(config_path, args.log))
        elif args.command == "uninstall":
            print(service.uninstall())
        else:
            print(service.status())
