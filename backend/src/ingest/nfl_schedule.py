"""
The NFL schedule and its market lines, from nflverse rather than ESPN.

Everything on the board has depended on one keyless feed that can withdraw at
any time, and twice now it has: a 400 on ranged queries in October, and in
December a flat 403 on every endpoint from the machine the API runs on while
the same URLs were served normally from elsewhere. Headers and query shapes are
guesses at why. A second source is not a guess.

nflverse publishes `games.csv` — every NFL game since 1999, with kickoff,
teams, final scores, and the closing spread, total and both moneylines. Two
things make it a drop-in rather than a parallel universe:

  * it carries ESPN's own event id in an `espn` column, so a game page, a chat
    room and a ledger row all keep working across the switch; and
  * it is served from raw.githubusercontent.com, which has nothing to do with
    ESPN's edge, so the two fail independently.

What it cannot do is live. There is no clock, no down and distance, no score
until the file is next published, so a board built from this must say so
rather than present itself as live. It is NFL only: nflverse is the NFL, and
college has no equivalent here.

Nor can it price a game that has not been played. The betting columns are a
record, not a quote: they are filled in once a game is done, so every upcoming
fixture arrives with spread_line, total_line and both moneylines blank. This
was measured on the live file, not assumed — all sixteen games of the week
beginning 2026-12-24 came back empty. The practical consequence is that this
source restores *which games exist*, and with them the projections, but not
the fair-line-against-the-market comparison the product is built on. That
needs a real odds feed: ODDS_API_KEY. `fetch_window` detects the empty case
and says so in its note so the board can explain itself instead of rendering a
column of blanks.
"""
from __future__ import annotations

import csv
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

# nfldata, not nflverse-data: the schedule lives in the plain-file repository
# rather than behind a release asset, and is updated through the season.
GAMES_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"

REQUEST_TIMEOUT = 20.0
MAX_BYTES = 12 * 1024 * 1024
# A schedule does not move minute to minute, and the lines in this file are
# refreshed when it is republished rather than continuously. An hour is far
# longer than the ESPN board's TTL and far shorter than the file's useful life.
CACHE_TTL_SECONDS = 3600.0

_ET = ZoneInfo("America/New_York")

_cache: tuple[float, list[dict]] | None = None
_last_note = ""


def _num(value) -> Optional[float]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _kickoff_iso(gameday: str, gametime: str) -> str:
    """nflverse writes the date and the kickoff clock in ET, separately."""
    day = (gameday or "").strip()
    if not day:
        return ""
    clock = (gametime or "").strip() or "13:00"
    try:
        naive = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M")
    except ValueError:
        try:
            naive = datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            return ""
    return naive.replace(tzinfo=_ET).astimezone(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


async def _load_games() -> tuple[list[dict], str]:
    """Every row of games.csv, cached. Returns (rows, note)."""
    global _cache, _last_note
    if _cache and time.monotonic() - _cache[0] < CACHE_TTL_SECONDS:
        return _cache[1], _last_note

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT,
                                     follow_redirects=True) as client:
            async with client.stream("GET", GAMES_URL) as resp:
                if resp.status_code >= 400:
                    _last_note = f"HTTP {resp.status_code}"
                    return [], _last_note
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        _last_note = "exceeded size cap"
                        return [], _last_note
        text = buf.decode("utf-8", errors="replace")
    except Exception as exc:
        _last_note = f"request failed: {type(exc).__name__}"
        log.warning("nflverse schedule download failed: %s", exc)
        return [], _last_note

    rows = list(csv.DictReader(text.splitlines()))
    _cache = (time.monotonic(), rows)
    _last_note = "ok"
    return rows, _last_note


def games_between(rows: list[dict], first: date, last: date) -> list[dict]:
    """The rows whose ET gameday falls inside the window, kickoff order."""
    out = []
    for row in rows:
        day = (row.get("gameday") or "").strip()
        if not day:
            continue
        try:
            on = date.fromisoformat(day)
        except ValueError:
            continue
        if first <= on <= last:
            out.append(row)
    out.sort(key=lambda r: ((r.get("gameday") or ""), (r.get("gametime") or "")))
    return out


def to_live_game(row: dict, league: str = "nfl"):
    """One schedule row as the board's own game record.

    The spread needs flipping. nflverse writes `spread_line` from the home
    team's point of view — a positive number means the home team was favoured
    by that many points — while a sportsbook quotes the line the home team is
    laying, so the same game is +3 in one convention and -3 in the other.
    Getting this backwards would invert every recommendation on the board,
    which is why it is checked against the moneylines in the tests.
    """
    from .espn import LiveGame

    home = (row.get("home_team") or "").strip()
    away = (row.get("away_team") or "").strip()
    if not home or not away:
        return None
    home_score = _num(row.get("home_score"))
    away_score = _num(row.get("away_score"))
    played = home_score is not None and away_score is not None
    kickoff = _kickoff_iso(row.get("gameday", ""), row.get("gametime", ""))

    spread_line = _num(row.get("spread_line"))
    event_id = (row.get("espn") or "").strip()
    if not event_id:
        # Without ESPN's id the rest of the product cannot find this game, so
        # a stable id is built from the season and the teams instead.
        event_id = f"nflverse:{row.get('season', '')}-{away}-{home}"

    return LiveGame(
        league=league,
        event_id=event_id,
        home=home,
        away=away,
        home_abbr=home,
        away_abbr=away,
        home_score=int(home_score) if played else None,
        away_score=int(away_score) if played else None,
        # Never "in": this file has no clock, and a finished game that has not
        # been republished yet simply reads as not started rather than live.
        state="post" if played else "pre",
        detail="Final" if played else _detail(kickoff),
        kickoff=kickoff,
        market_spread=(-spread_line) if spread_line is not None else None,
        market_over_under=_num(row.get("total_line")),
        market_home_ml=_num(row.get("home_moneyline")),
        market_away_ml=_num(row.get("away_moneyline")),
        market_details=_spread_text(home, away, spread_line),
        market_provider="nflverse",
    )


def _detail(kickoff: str) -> str:
    if not kickoff:
        return "Scheduled"
    try:
        when = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
    except ValueError:
        return "Scheduled"
    return when.astimezone(_ET).strftime("%a %-I:%M %p").replace(" 0", " ")


def _spread_text(home: str, away: str, spread_line: Optional[float]) -> str:
    if spread_line is None or spread_line == 0:
        return ""
    favourite = home if spread_line > 0 else away
    return f"{favourite} {-abs(spread_line):g}"


async def fetch_window(first: date, last: date) -> tuple[list, str]:
    """
    The NFL games scheduled between two ET dates, with their market lines.

    Returns (games, note). An empty list with a note that is not "ok" means
    this source could not answer either — which the caller must report as a
    feed problem rather than an empty schedule.
    """
    rows, note = await _load_games()
    if not rows:
        return [], note
    games = [g for g in (to_live_game(r) for r in games_between(rows, first, last)) if g]
    # nflverse fills the betting columns in after a game is played: for games
    # still to come they are present but empty. Measured on the live file —
    # all sixteen games of the 2026-12-24 week carry spread_line='' and
    # total_line=''. Say so in the note, because a board of games with no
    # spread, total or moneyline is not a working board, and the page must be
    # able to explain why rather than render sixteen blanks.
    if games and not any(
        g.market_spread is not None
        or g.market_over_under is not None
        or g.market_home_ml is not None
        for g in games
    ):
        note = f"{note}; no betting lines (nflverse adds those after kickoff)"
    return games, note


def status() -> dict:
    """Whether the standby schedule is loaded, for the data-sources page."""
    return {
        "provider": "nflverse schedule",
        "requires_key": False,
        "configured": True,
        "leagues": ["nfl"],
        "rows_cached": len(_cache[1]) if _cache else 0,
        "last_note": _last_note,
        "note": (
            "Standby source for the NFL board: the schedule, carrying ESPN's "
            "event ids. Used when ESPN's scoreboard cannot be read. Its spread, "
            "total and moneyline columns are filled in after a game is played, "
            "so upcoming games arrive with no lines and nothing to price an "
            "edge against. Has no live clock or in-game score either. A live "
            "price needs ODDS_API_KEY."
        ),
    }


def reset_cache() -> None:
    global _cache, _last_note
    _cache, _last_note = None, ""
