"""Live, final and upcoming games from ESPN's public scoreboards."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .. import net
from ..net import SourceError
from . import command

# ESPN's own names, looked through in this order when a text names only a team.
LEAGUES = (
    ("hockey", "nhl"),
    ("basketball", "nba"),
    ("football", "nfl"),
    ("baseball", "mlb"),
    ("soccer", "usa.1"),
    ("basketball", "wnba"),
    ("soccer", "eng.1"),
)
LEAGUE_ALIASES = {
    "nhl": ("hockey", "nhl"),
    "nba": ("basketball", "nba"),
    "nfl": ("football", "nfl"),
    "mlb": ("baseball", "mlb"),
    "mls": ("soccer", "usa.1"),
    "wnba": ("basketball", "wnba"),
    "epl": ("soccer", "eng.1"),
    "premier league": ("soccer", "eng.1"),
}
TEAM_FIELDS = ("displayName", "shortDisplayName", "location", "name")


def scoreboard(sport: str, league: str, day: str = "") -> list[dict[str, Any]]:
    data = net.cached_json(
        f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard",
        "ESPN",
        ttl=120,
        params={"dates": day} if day else None,
    )
    return [e for e in (data or {}).get("events") or [] if isinstance(e, dict)]


def plays_in(team: str, event: dict[str, Any]) -> bool:
    pattern = re.compile(rf"\b{re.escape(team)}\b")
    for side in (event.get("competitions") or [{}])[0].get("competitors") or []:
        info = side.get("team") or {}
        if team == str(info.get("abbreviation", "")).lower():
            return True
        if len(team) >= 3 and any(
            pattern.search(str(info.get(f, "")).lower()) for f in TEAM_FIELDS
        ):
            return True
    return False


def game_line(event: dict[str, Any]) -> str:
    """One game as "NYM 7 @ WSH 1, Final" or "VAN @ EDM, 9/29 - 10:00 PM EDT"."""
    status = (event.get("status") or {}).get("type") or {}
    sides = (event.get("competitions") or [{}])[0].get("competitors") or []
    away: dict[str, Any] = next((s for s in sides if s.get("homeAway") == "away"), {})
    home: dict[str, Any] = next((s for s in sides if s.get("homeAway") == "home"), {})

    def name(side: dict[str, Any]) -> str:
        abbr = (side.get("team") or {}).get("abbreviation", "?")
        return abbr if status.get("state") == "pre" else f"{abbr} {side.get('score', '?')}"

    return f"{name(away)} @ {name(home)}, {status.get('shortDetail', '')}".rstrip(", ")


@command(
    "score",
    "scores",
    help="score <team or league>: live, final or upcoming NHL, NBA, NFL, MLB, MLS, WNBA or "
    "EPL games from ESPN, like 'score canucks' or 'score nhl'.",
    loose=True,
)
def score(team: str) -> str | None:
    team = team.lower().strip(" ?!.")
    # ESPN's scoreboard dates run on US Eastern time.
    today = net.now().astimezone(ZoneInfo("America/New_York"))
    yesterday = (today - timedelta(days=1)).strftime("%Y%m%d")
    if team in LEAGUE_ALIASES:
        sport, league = LEAGUE_ALIASES[team]
        events = scoreboard(sport, league) or scoreboard(sport, league, yesterday)
        found = events
    else:
        boards = [(s, lg, d) for s, lg in LEAGUES for d in ("", yesterday)]
        failures: list[SourceError] = []

        def fetch(board: tuple[str, str, str]) -> list[dict[str, Any]]:
            try:
                return scoreboard(*board)
            except SourceError as exc:
                failures.append(exc)
                return []

        with ThreadPoolExecutor(max_workers=7) as pool:
            found = [e for events in pool.map(fetch, boards) for e in events if plays_in(team, e)]
        if not found and failures:
            raise failures[0]
    games: dict[str, dict[str, Any]] = {}
    for event in found:
        games.setdefault(str(event.get("id")), event)

    def state(event: dict[str, Any]) -> str:
        return str(((event.get("status") or {}).get("type") or {}).get("state", ""))

    def when(event: dict[str, Any]) -> str:
        return str(event.get("date", ""))

    # A game on now comes first, then finals newest first, then what's coming up.
    live = [e for e in games.values() if state(e) == "in"]
    finals = sorted((e for e in games.values() if state(e) == "post"), key=when, reverse=True)
    later = sorted((e for e in games.values() if state(e) not in ("in", "post")), key=when)
    limit = 6 if team in LEAGUE_ALIASES else 3
    return " / ".join(game_line(e) for e in (live + finals + later)[:limit]) or None
