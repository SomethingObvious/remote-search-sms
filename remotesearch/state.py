"""A small JSON file that survives restarts: texts already handled and unsent pages."""

import json
import logging
import os
import secrets
import sys
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from .config import atomic_write, sender_permitted

logger = logging.getLogger("remotesearch")
T = TypeVar("T")

DEFAULT_STATE_FILE = "remote-search-state.json"
# Only flush an idle 'checked' timestamp every 15 minutes to spare SD cards on 24/7 Pis.
CHECKED_SAVE_GAP = timedelta(minutes=15)
TRUST_TTL = timedelta(days=7)


def hold(path: Path) -> int:
    """Lock a file beside the state file, returning the descriptor that holds it.

    Each poller keeps the file in memory and writes all of it, so two at once answer
    every text twice and lose each other's hourly counts.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit(
            f"Another remote-search is already answering with {path}. Stop that one "
            "first, as two at once would answer every text twice."
        ) from None
    return fd


class State:
    def __init__(self, path: Path | None, *, dry_run: bool = False) -> None:
        self.path = path
        # A dry run reads the file so it knows what's been answered, but what it
        # handles itself is only kept in memory, and the file is left as it was.
        self.dry_run = dry_run
        self.data: dict[str, Any] = {}
        if path and path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise SystemExit(
                    f"Couldn't read {path} ({exc}). Delete it to start fresh, though texts "
                    "from the last day or so may then get answered a second time."
                ) from None
            if not isinstance(loaded, dict):
                raise SystemExit(
                    f"{path} didn't hold a JSON object. Delete it to start fresh, though texts "
                    "from the last day or so may then get answered a second time."
                )
            self.data = loaded

    def save(self) -> None:
        if self.dry_run or self.path is None:
            return
        atomic_write(self.path, json.dumps(self.data, indent=1))

    def set_pages(self, sender: str, pages: list[str]) -> None:
        stored = self.data.setdefault("pages", {})
        if pages:
            stored[sender] = pages
        elif stored.pop(sender, None) is None:
            return  # this sender had no pages, so the file stays as it is
        self.save()

    def peek_page(self, sender: str) -> str | None:
        pages = self.data.get("pages", {}).get(sender) or []
        return str(pages[0]) if pages else None

    def next_page(self, sender: str) -> str | None:
        pages = self.data.get("pages", {}).get(sender) or []
        if not pages:
            return None
        self.set_pages(sender, pages[1:])
        return str(pages[0])

    def location(self, sender: str) -> str:
        return str(self.data.get("locations", {}).get(sender) or "")

    def set_location(self, sender: str, place: str) -> None:
        stored = self.data.setdefault("locations", {})
        if place:
            stored[sender] = place
        elif stored.pop(sender, None) is None:
            return
        self.save()

    def trust_sender(self, sender: str) -> None:
        """Remember a sender authenticated with PASSCODE for TRUST_TTL."""
        trusted = self.data.setdefault("trusted", {})
        trusted[sender] = (datetime.now(UTC) + TRUST_TTL).isoformat()
        self.save()

    def is_trusted(self, sender: str) -> bool:
        trusted = self.data.get("trusted")
        if not isinstance(trusted, dict) or sender not in trusted:
            return False
        try:
            expires = datetime.fromisoformat(str(trusted[sender]))
        except ValueError:
            trusted.pop(sender, None)
            return False
        if expires > datetime.now(UTC):
            return True
        trusted.pop(sender, None)
        self.save()
        return False


def authorize_sender(
    sender: str,
    raw_sender: str,
    query: str,
    *,
    via: str,
    allowed: set[str],
    state: State,
    passcode: str = "",
    on_blocked: Callable[[str, str, str], None] | None = None,
) -> tuple[bool, str]:
    """Check allowlist, temporary trust, or PASSCODE prefix; report blocked senders safely."""
    if sender and (sender_permitted(sender, allowed) or state.is_trusted(sender)):
        return True, query
    if sender and passcode:
        prefix = len(passcode)
        if (
            len(query) > prefix
            and query[prefix] == " "
            and secrets.compare_digest(query[:prefix], passcode)
        ):
            rest = query[prefix + 1 :].strip()
            if rest:
                state.trust_sender(sender)
                logger.info("Trusted %s via PASSCODE for 7 days", sender)
                return True, rest
    logger.warning("Ignoring a %s message from %r as it isn't in ALLOWED_SENDERS", via, raw_sender)
    if on_blocked and raw_sender:
        # Never expose a bare passcode attempt in the Activity UI.
        preview = "" if (passcode and secrets.compare_digest(query, passcode)) else query
        on_blocked(sender or raw_sender, via, preview)
    return False, query


class Seen:
    """The texts one inbox has handled, by key, kept under ``name`` in the state file.

    Neither Twilio nor the phone can list only what's new, so each poll lists a window
    reaching ``lookback`` behind the last one, and the keys here keep the overlap from
    being answered twice.
    """

    def __init__(self, state: State, name: str, lookback: timedelta) -> None:
        self.state = state
        self.name = name
        self.lookback = lookback
        self.now = datetime.now(UTC)
        # Only stored once a listing works, so a failed first poll is still a first poll.
        self.first_run = name not in state.data
        self.box = state.data.get(name) or {"seen": {}, "checked": self.now.isoformat()}
        self._last_checked = datetime.fromisoformat(self.box["checked"])
        self.since = self._last_checked - lookback
        self._had_new = False

    def fresh(
        self,
        listed: Iterable[T],
        key: Callable[[T], str],
        when: Callable[[T], datetime],
        *,
        catch_up: bool,
    ) -> list[T]:
        """What in ``listed`` isn't handled yet, oldest first.

        On the first start that's all set aside as handled, unless ``catch_up``.
        ``checked`` only advances once ``finish()`` runs (or when nothing is left), so a
        reply cap that stops mid-poll never drops deferred messages on the next window.
        """
        new = sorted((m for m in listed if key(m) not in self.box["seen"]), key=when)
        # Keys older than the window can't come back, so they're dropped to keep the file small.
        oldest = self.since - self.lookback
        pruned = {
            k: at for k, at in self.box["seen"].items() if datetime.fromisoformat(at) >= oldest
        }
        changed = len(pruned) != len(self.box["seen"]) or self.first_run
        self.box["seen"] = pruned
        self.state.data[self.name] = self.box
        if self.first_run and not catch_up:
            for message in new:
                self.box["seen"][key(message)] = when(message).isoformat()
            if new:
                logger.info("Skipping %d texts from before the first start", len(new))
            new = []
            changed = True
        self._had_new = bool(new)
        if not new:
            self._advance(force=changed)
        elif changed:
            self.state.save()
        return new

    def finish(self) -> None:
        """Advance ``checked`` after every fresh message from this poll has been consumed."""
        self._advance(force=self._had_new)

    def _advance(self, *, force: bool) -> None:
        # Only bump 'checked' when we actually flush to disk, so the 15-minute gap isn't
        # defeated by updating it in memory every 5 seconds.
        if force or (self.now - self._last_checked) >= CHECKED_SAVE_GAP:
            self.box["checked"] = self.now.isoformat()
            self.state.save()

    def handled(self, key: str, when: datetime) -> None:
        # Saved before the reply goes out, so a crash or a failed send can't turn into
        # the same answer on every poll.
        self.box["seen"][key] = when.isoformat()
        self.state.save()
