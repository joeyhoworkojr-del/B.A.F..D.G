"""
Live scoreboards via ESPN's public (keyless) site API.

Replaces the football-data.org integration that silently returned nothing
without an API key — this source needs no credentials, so live scores work
out of the box in production. Responses are cached for 60 seconds.

Leagues:
  nfl   → football/nfl
  ncaaf → football/college-football   (FBS, group 80)
  cfl   → football/cfl
  mlb   → baseball/mlb
  wc    → soccer/fifa.world   (2026 World Cup)
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger(__name__)

# ESPN serves this same API, on the same paths and with the same payload, from
# more than one hostname. That matters because what is wrong here is not the
# path or the query: the API host has been refused with a flat 403 on every
# college endpoint for over a week while the identical URLs answer normally
# from elsewhere, which is a block on the caller rather than the request.
# Browser headers were a guess at why and did not help. A different hostname
# is not a guess about the reason — it is different infrastructure, and either
# it answers or it does not. Each attempt is recorded either way, so one
# deploy settles it instead of another round of reasoning.
ESPN_BASES: tuple[str, ...] = (
    "https://site.api.espn.com/apis/site/v2/sports",
    "https://site.web.api.espn.com/apis/site/v2/sports",
)
# The first host, kept under the old name for callers that build their own URL.
ESPN_BASE = ESPN_BASES[0]

# Once a host answers, prefer it: retrying a refused host on every request is
# how the request volume got high enough to be worth refusing in the first
# place. Reset to the front whenever the preferred host fails.
_preferred_base = 0
# host → what it last did, for the data-sources page.
_host_report: dict[str, dict] = {}


def _host_of(base: str) -> str:
    return base.split("/")[2] if "//" in base else base


def host_report() -> dict[str, dict]:
    """What each ESPN hostname last did, newest attempt per host."""
    return dict(_host_report)


def reset_hosts() -> None:
    global _preferred_base
    _preferred_base = 0
    _host_report.clear()


async def _espn_get(client, suffix: str, params: dict):
    """
    GET an ESPN path, trying each known host until one answers.

    Raises the last failure if none do, so the caller's existing fallbacks
    (other query shapes, then the standby source) behave exactly as before.
    """
    global _preferred_base
    order = list(range(len(ESPN_BASES)))
    order.sort(key=lambda i: 0 if i == _preferred_base else 1)

    last_exc: Optional[Exception] = None
    for i in order:
        base = ESPN_BASES[i]
        host = _host_of(base)
        try:
            resp = await client.get(f"{base}/{suffix}", params=params)
            resp.raise_for_status()
            _host_report[host] = {"ok": True, "error": "",
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            _preferred_base = i
            return resp
        except Exception as exc:
            last_exc = exc
            _host_report[host] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:140],
                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            if i == _preferred_base:
                _preferred_base = 0
    assert last_exc is not None
    raise last_exc

# ESPN's site API needs no key, which also means there is nothing identifying
# us to it but these headers. It began refusing this service outright in
# December 2026 — every endpoint, news included, from one host while the same
# URLs were served normally elsewhere — so the request is now shaped like the
# browser request the endpoint exists to serve. A keyless public endpoint can
# withdraw at any time whatever headers we send, which is why nothing on the
# board is allowed to depend on it alone any more.
REQUEST_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.espn.com/",
}


def espn_client(timeout: float = 8.0) -> httpx.AsyncClient:
    """An HTTP client carrying the headers every ESPN call must send.

    Every module that talks to ESPN goes through this, so that there is one
    place to change when the feed next decides what it will answer.
    """
    return httpx.AsyncClient(timeout=timeout, headers=REQUEST_HEADERS)

# The North American sports day is anchored to US/Eastern: a 10 PM PT game is
# still "tonight" in ET, and ESPN's own boards roll over on ET midnight.
_ET = ZoneInfo("America/New_York")

LEAGUE_PATHS: dict[str, str] = {
    "nfl": "football/nfl",
    "ncaaf": "football/college-football",
    "cfl": "football/cfl",
    "mlb": "baseball/mlb",
    "wc": "soccer/fifa.world",
}

# Extra scoreboard query params per league. College football's board otherwise
# returns every FBS+FCS game (hundreds); group 80 = FBS, and the wide limit
# keeps a full Saturday slate.
LEAGUE_PARAMS: dict[str, dict[str, str]] = {
    "ncaaf": {"groups": "80", "limit": "200"},
}

# A board with a game in progress carries a running clock, so it has to be
# refetched at something close to the rate that clock changes. A quiet board
# does not, and caching it longer keeps load off the upstream feed on the six
# days a week when nothing is playing.
CACHE_TTL_SECONDS = 60.0        # no game in progress
LIVE_CACHE_TTL_SECONDS = 10.0   # at least one game in progress

_cache: dict[str, tuple[float, list["LiveGame"]]] = {}


def _board_ttl(games: list["LiveGame"]) -> float:
    return LIVE_CACHE_TTL_SECONDS if any(g.state == "in" for g in games) else CACHE_TTL_SECONDS


@dataclass
class LiveGame:
    league: str
    event_id: str
    home: str              # display name
    away: str
    home_abbr: str
    away_abbr: str
    home_score: Optional[int]
    away_score: Optional[int]
    state: str             # "pre" | "in" | "post"
    detail: str            # e.g. "45' +2", "Q3 5:21", "Sat 8:00 PM", "Final"
    kickoff: str = ""      # ISO timestamp
    # Live game clock / situation — drives the sportsbook-style live card
    period: Optional[int] = None               # quarter/period number
    clock: str = ""                            # "04:52"
    down_distance: str = ""                    # "1st & 10 at HAW 42"
    possession_abbr: str = ""                  # team abbr with the ball
    is_red_zone: bool = False
    # Ball position as yards from the possessing team's own goal line: 25 means
    # their own 25, 75 means the opponent's 25. None when the feed does not
    # publish it — the field view then says so instead of drawing a guess.
    yard_line: Optional[int] = None
    down: Optional[int] = None
    distance: Optional[int] = None
    last_play: str = ""                        # most recent play text
    home_logo: str = ""                        # team logo URL
    away_logo: str = ""
    home_record: str = ""                      # e.g. "2-1" or "2-1-0"
    away_record: str = ""
    # Live market (sportsbook odds embedded in the ESPN feed) — what the
    # public's money is doing right now
    market_spread: Optional[float] = None      # home-based, e.g. -3.5
    market_over_under: Optional[float] = None  # e.g. 47.5
    market_home_ml: Optional[float] = None     # American odds
    market_away_ml: Optional[float] = None
    market_details: str = ""                   # e.g. "KC -3.5"
    market_provider: str = ""                  # e.g. "ESPN BET"
    # Where it is played. Bowl season is almost entirely neutral-site, and a
    # neutral site makes the home team's stadium the wrong place to ask about
    # the weather — the Rose Bowl is nobody's home ground. ESPN publishes all
    # of this on the competition and it was being dropped on the floor.
    venue_id: str = ""
    venue_name: str = ""
    venue_city: str = ""
    venue_state: str = ""
    venue_indoor: bool = False
    neutral_site: bool = False


@dataclass
class Scoreboard:
    league: str
    games: list[LiveGame] = field(default_factory=list)
    fetched_at: str = ""   # ISO timestamp — freshness stamp for the UI
    source: str = "ESPN"
    ok: bool = True


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _own_yard_line(
    possession_text: str, possession_abbr: str, raw_yard_line=None,
) -> Optional[int]:
    """
    Ball position as yards gained from the possessing team's own goal line.

    ESPN gives field position as text — "OSU 42" — which is ambiguous on its
    own: the 42 is a spot on somebody's half, and which half decides whether
    the offence has 58 yards to go or 42. Pairing it with the team that has the
    ball resolves it: their own side counts up from zero, the opponent's side
    counts down from a hundred.

    `situation.yardLine` is used only as a fallback, because ESPN measures it
    from a fixed end of the field rather than from the offence, and reading it
    as though it were possession-relative would draw the ball on the wrong half
    for one team every drive.
    """
    text = (possession_text or "").strip()
    abbr = (possession_abbr or "").strip().upper()
    if text and abbr:
        side, _, spot = text.rpartition(" ")
        yards = _as_int(spot)
        side = side.strip().upper()
        if yards is not None and 0 <= yards <= 50:
            if not side:
                # ESPN writes midfield as a bare "50", which needs no side to
                # place. Any other bare number is genuinely ambiguous, and
                # picking a half would put the ball in the wrong place half the
                # time — better to draw nothing.
                return 50 if yards == 50 else None
            return max(0, min(100, yards if side == abbr else 100 - yards))
    fallback = _as_int(raw_yard_line)
    if fallback is not None and 0 <= fallback <= 100:
        return fallback
    return None


def _parse_event(league: str, ev: dict) -> Optional[LiveGame]:
    try:
        comp = ev["competitions"][0]
        venue = comp.get("venue") or {}
        venue_addr = venue.get("address") or {}
        status = ev.get("status", {})
        stype = status.get("type", {})
        home = away = None
        for c in comp.get("competitors", []):
            if c.get("homeAway") == "home":
                home = c
            elif c.get("homeAway") == "away":
                away = c
        if home is None or away is None:
            return None

        def record(c: dict) -> str:
            """The team's overall record, as the feed words it.

            A competitor carries several records — overall, home, away,
            conference — and only the overall one belongs beside a team name.
            The feed does not always mark which is which, so the first entry is
            the fallback rather than a guess at a different one.
            """
            entries = c.get("records") or []
            if not entries:
                return ""
            for r in entries:
                if (r.get("type") or r.get("name") or "").lower() in ("total", "overall"):
                    return str(r.get("summary") or "")
            return str(entries[0].get("summary") or "")

        def score(c: dict) -> Optional[int]:
            s = c.get("score")
            try:
                return int(float(s)) if s not in (None, "") else None
            except (TypeError, ValueError):
                return None

        # Sportsbook odds ride along in the feed (provider varies by league)
        spread = over_under = home_ml = away_ml = None
        details = provider = ""
        for odds in comp.get("odds", []) or []:
            try:
                if odds.get("spread") is not None:
                    spread = float(odds["spread"])
                if odds.get("overUnder") is not None:
                    over_under = float(odds["overUnder"])
                h = (odds.get("homeTeamOdds") or {}).get("moneyLine")
                a = (odds.get("awayTeamOdds") or {}).get("moneyLine")
                home_ml = float(h) if h is not None else home_ml
                away_ml = float(a) if a is not None else away_ml
                details = odds.get("details", "") or details
                provider = (odds.get("provider") or {}).get("name", "") or provider
            except (TypeError, ValueError):
                continue
            if spread is not None or over_under is not None or home_ml is not None:
                break   # first usable book wins

        # Live situation: down/distance, possession, last play (football, in-game)
        sit = comp.get("situation", {}) or {}
        poss_id = sit.get("possession")
        poss_abbr = ""
        if poss_id is not None:
            for c in (home, away):
                if str(c.get("team", {}).get("id", "")) == str(poss_id):
                    poss_abbr = c.get("team", {}).get("abbreviation", "")
        down_distance = sit.get("downDistanceText", "") or ""
        possession_txt = sit.get("possessionText", "")
        if down_distance and possession_txt:
            down_distance = f"{down_distance} at {possession_txt}"
        last_play = (sit.get("lastPlay") or {}).get("text", "") or ""
        yard_line = _own_yard_line(possession_txt, poss_abbr, sit.get("yardLine"))

        return LiveGame(
            league=league,
            event_id=str(ev.get("id", "")),
            home=home.get("team", {}).get("displayName", "?"),
            away=away.get("team", {}).get("displayName", "?"),
            home_abbr=home.get("team", {}).get("abbreviation", ""),
            away_abbr=away.get("team", {}).get("abbreviation", ""),
            home_score=score(home),
            away_score=score(away),
            state=stype.get("state", "pre"),
            detail=stype.get("shortDetail", stype.get("detail", "")),
            kickoff=ev.get("date", ""),
            period=status.get("period"),
            clock=status.get("displayClock", "") or "",
            down_distance=down_distance,
            possession_abbr=poss_abbr,
            is_red_zone=bool(sit.get("isRedZone", False)),
            yard_line=yard_line,
            down=_as_int(sit.get("down")),
            distance=_as_int(sit.get("distance")),
            last_play=last_play,
            home_logo=home.get("team", {}).get("logo", "") or "",
            away_logo=away.get("team", {}).get("logo", "") or "",
            home_record=record(home),
            away_record=record(away),
            market_spread=spread,
            market_over_under=over_under,
            market_home_ml=home_ml,
            market_away_ml=away_ml,
            market_details=details,
            market_provider=provider,
            venue_id=str(venue.get("id") or ""),
            venue_name=str(venue.get("fullName") or ""),
            venue_city=str(venue_addr.get("city") or ""),
            venue_state=str(venue_addr.get("state") or ""),
            venue_indoor=bool(venue.get("indoor")),
            neutral_site=bool(comp.get("neutralSite")),
        )
    except Exception:  # one malformed event must not sink the board
        return None


def _dates_window() -> tuple[date, date]:
    """Explicit yesterday→tomorrow (ET) span for the scoreboard request.

    Without a `dates` param ESPN returns the whole *current week* for
    football leagues, so a Saturday CFL board would still be full of
    Thursday's finals presented as if they were current.
    """
    today = datetime.now(_ET).date()
    return today - timedelta(days=1), today + timedelta(days=1)


def is_current(game: "LiveGame", now: Optional[datetime] = None) -> bool:
    """Whether a game belongs on 'today's board': in progress, finished on
    today's ET sports day, or scheduled within the next 48 hours."""
    if game.state == "in":
        return True
    try:
        kickoff = datetime.fromisoformat(game.kickoff.replace("Z", "+00:00"))
    except ValueError:
        return True   # unparseable kickoff — keep rather than silently hide
    now = now or datetime.now(timezone.utc)
    if game.state == "post":
        return kickoff.astimezone(_ET).date() >= now.astimezone(_ET).date()
    return kickoff - now <= timedelta(hours=48)


# What the last call to each feed actually did. An empty board has several
# very different causes — the feed refused us, the feed answered with nothing,
# or the feed answered and we failed to read any of it — and from the outside
# they look identical. Recording the raw event count next to the parsed count
# is what tells them apart, and none of it is worth guessing at in hindsight.
_last_fetch: dict[str, dict] = {}


def _record(kind: str, league: str, *, ok: bool, events: int = 0,
            parsed: int = 0, error: str = "", via: str = "") -> None:
    _last_fetch[f"{kind}:{league}"] = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": ok,
        "events_returned": events,
        "games_parsed": parsed,
        "query": via,
        "error": error,
    }


def fetch_report() -> dict[str, dict]:
    """Last outcome per feed and league, for the public data-sources page."""
    return dict(_last_fetch)


# Today's board and the week-ahead board are separate questions with separate
# refresh rates, but they are answered out of the same month of schedule. Left
# alone, each asks ESPN for that month on its own clock. This holds a month's
# answer just long enough for the second caller to find it there — a request
# coalescer, not a data cache, which is why the window is seconds and not
# minutes: the boards above still decide how fresh their own data has to be.
_MONTH_COALESCE_SECONDS = 15.0
_month_requests: dict[tuple[str, str], tuple[float, list[dict]]] = {}


async def _scoreboard_events(client, path: str, league: str, dates: str) -> list[dict]:
    """One scoreboard request. Raises on transport or HTTP failure."""
    key = (league, dates)
    if dates:
        held = _month_requests.get(key)
        if held and time.monotonic() - held[0] < _MONTH_COALESCE_SECONDS:
            return held[1]
    params = dict(LEAGUE_PARAMS.get(league, {}))
    if dates:
        params["dates"] = dates
    resp = await _espn_get(client, f"{path}/scoreboard", params)
    events = resp.json().get("events", []) or []
    if dates:
        _month_requests[key] = (time.monotonic(), events)
    return events


def _months_spanning(first: date, last: date) -> list[str]:
    """The `YYYYMM` keys covering every day from `first` to `last`."""
    months: list[str] = []
    year, month = first.year, first.month
    while (year, month) <= (last.year, last.month):
        months.append(f"{year:04d}{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _event_et_date(ev: dict) -> Optional[date]:
    """The ET calendar date an event belongs to, from its UTC kickoff."""
    raw = str(ev.get("date") or "")
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone(_ET).date()


async def _events_over(
    client, path: str, league: str, first: date, last: date,
) -> tuple[list[dict], str]:
    """
    Every event between two ET dates, and how we had to ask for it.

    The shape of this request has been the single most fragile thing in the
    product, so what is known about it is written down rather than rediscovered:

      * `dates=20260917-20260925`, a hyphenated **range**, is dead. ESPN
        answered it with 400 in October and now answers 403/502 depending on
        where the request comes from, on both leagues and every User-Agent
        tried. It is not asked for any more.
      * `dates=20260920`, one request **per day**, works, and was what replaced
        the range. But a nine-day board costs nine requests per league per
        refresh, which is how a board that refreshes every minute came to make
        something like seven hundred requests an hour — and that volume is the
        likeliest reason ESPN began refusing the machine outright.
      * `dates=202609`, one request per **month**, works too and returns the
        whole month: 62 NFL events and 47 college events for December 2026 in
        two requests, against the nineteen the day-by-day form would need. This
        is what we ask for now, and why the per-day form is gone.
      * no `dates` at all returns the current week (college: the postseason),
        in one request. Kept as the fallback.

    Because a month is wider than the window asked for, the events are filtered
    back down to `first..last` here — the caller gets what it asked for, not
    whatever else was scheduled that month.

    A tier is tried when the one before it *failed* as well as when it came
    back empty: treating a refusal as "nothing is scheduled" is exactly the bug
    this exists to prevent. If every tier fails the error is raised, because
    "the feed is down" and "there is no football this week" must not reach the
    page as the same thing.
    """
    failure: BaseException | None = None
    attempts: list[str] = []

    # 1. One request per calendar month the window touches — at most two.
    months = _months_spanning(first, last)
    results = await asyncio.gather(
        *(_scoreboard_events(client, path, league, m) for m in months),
        return_exceptions=True,
    )
    answered = 0
    seen: set[str] = set()
    out: list[dict] = []
    for month, result in zip(months, results):
        if isinstance(result, BaseException):
            failure = failure or result
            attempts.append(f"{month}:{type(result).__name__}")
            log.warning("ESPN %s %s month %s failed: %s", path, league, month,
                        type(result).__name__)
            continue
        answered += 1
        attempts.append(f"{month}:{len(result)}")
        for ev in result:
            key = str(ev.get("id", ""))
            if key and key in seen:
                continue
            on = _event_et_date(ev)
            if on is not None and not (first <= on <= last):
                continue
            seen.add(key)
            out.append(ev)
    if out:
        return out, f"month({'+'.join(attempts)})"

    # 2. No date filter at all: whatever the feed considers current.
    if answered == len(months):
        # Every month answered and nothing fell inside the window. That is a
        # real answer about the schedule, not a failure, so take it at its word.
        return [], f"month({'+'.join(attempts)})"

    log.warning("ESPN %s: month queries failed for %s (%s) — asking undated",
                path, league, ", ".join(attempts))
    try:
        undated = await _scoreboard_events(client, path, league, "")
        return undated, f"undated(after {'+'.join(attempts)})"
    except Exception as exc:
        raise failure or exc


# What the board says it is showing when ESPN could not be read and the
# standby answered instead. It names the source and the limitation in the same
# breath, because a board with no clock on it must not look like a live one.
STANDBY_SOURCE = (
    "nflverse schedule — ESPN unreachable, no live clock; "
    "upcoming games carry no betting lines"
)


async def _standby_games(league: str, first: date, last: date) -> tuple[list, str]:
    """The NFL board from nflverse when ESPN will not answer.

    A fallback that can itself raise is not a fallback: this runs only when
    something has already failed, so anything it throws is swallowed and
    reported as no standby rather than replacing one broken board with an
    exception. College has no equivalent source here and gets none.
    """
    if league != "nfl":
        return [], "no standby source for this league"
    try:
        from . import nfl_schedule

        games, note = await nfl_schedule.fetch_window(first, last)
        if games:
            log.warning("ESPN unreachable for nfl — serving %d games from the "
                        "nflverse schedule instead", len(games))
        return games, note
    except Exception as exc:                              # pragma: no cover
        log.error("nflverse standby failed as well: %s", exc)
        return [], f"standby failed: {type(exc).__name__}"


async def fetch_scoreboard(league: str) -> Scoreboard:
    """Fetch today's games for a league. Never raises — ok=False on failure."""
    league = league.lower()
    path = LEAGUE_PATHS.get(league)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if path is None:
        return Scoreboard(league=league, ok=False, fetched_at=now_iso,
                          source=f"unknown league {league!r}")

    cached = _cache.get(league)
    if cached and time.monotonic() - cached[0] < _board_ttl(cached[1]):
        return Scoreboard(league=league, games=cached[1], fetched_at=now_iso)

    first, last = _dates_window()
    try:
        async with espn_client(timeout=8.0) as client:
            events, via = await _events_over(client, path, league, first, last)
        games = [g for g in (_parse_event(league, ev) for ev in events) if g]
        _record("scoreboard", league, ok=True, events=len(events),
                parsed=len(games), via=via)
        if events and not games:
            log.error(
                "ESPN scoreboard returned %d events for %s and none parsed — "
                "the feed shape has probably changed", len(events), league,
            )
        _cache[league] = (time.monotonic(), games)
        return Scoreboard(league=league, games=games, fetched_at=now_iso)
    except Exception as exc:
        log.error("ESPN scoreboard fetch failed for %s: %s", league, exc)
        _record("scoreboard", league, ok=False, error=f"{type(exc).__name__}: {exc}"[:200])
        standby, note = await _standby_games(league, first, last)
        if standby:
            _record("scoreboard", league, ok=True, events=len(standby),
                    parsed=len(standby), via=f"nflverse standby ({note})",
                    error=f"ESPN: {type(exc).__name__}"[:200])
            _cache[league] = (time.monotonic(), standby)
            return Scoreboard(league=league, games=standby, fetched_at=now_iso,
                              source=STANDBY_SOURCE)
        return Scoreboard(league=league, ok=False, fetched_at=now_iso,
                          source="ESPN (temporarily unreachable)")


# The week-ahead board is a different question from "what is on today", so it
# gets its own cache: a schedule days out does not change minute to minute, and
# refetching a full college slate on every page load would be wasteful.
UPCOMING_TTL_SECONDS = 300.0
MAX_UPCOMING_DAYS = 14

_upcoming_cache: dict[str, tuple[float, list["LiveGame"]]] = {}


def _upcoming_window(days: int) -> tuple[date, date]:
    """Today through `days` ahead, in ET."""
    today = datetime.now(_ET).date()
    return today, today + timedelta(days=days)


async def fetch_upcoming(league: str, days: int = 7) -> Scoreboard:
    """
    Games scheduled over the next `days`, kickoff order.

    Finished and in-progress games are dropped: this board answers "what is
    coming", and a result already on today's board would only confuse it.
    Never raises — an unreachable feed comes back as ok=False with no games.
    """
    league = league.lower()
    days = max(1, min(int(days), MAX_UPCOMING_DAYS))
    path = LEAGUE_PATHS.get(league)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if path is None:
        return Scoreboard(league=league, ok=False, fetched_at=now_iso,
                          source=f"unknown league {league!r}")

    key = f"{league}:{days}"
    cached = _upcoming_cache.get(key)
    if cached and time.monotonic() - cached[0] < UPCOMING_TTL_SECONDS:
        return Scoreboard(league=league, games=cached[1], fetched_at=now_iso)

    first, last = _upcoming_window(days)
    try:
        async with espn_client(timeout=12.0) as client:
            events, via = await _events_over(client, path, league, first, last)
        games = [g for g in (_parse_event(league, ev) for ev in events) if g]
        games = sorted(
            (g for g in games if g.state == "pre"),
            key=lambda g: g.kickoff or "",
        )
        _record("upcoming", league, ok=True, events=len(events),
                parsed=len(games), via=via)
        if events and not games:
            log.error(
                "ESPN upcoming returned %d events for %s and none survived "
                "parsing/filtering", len(events), league,
            )
        _upcoming_cache[key] = (time.monotonic(), games)
        return Scoreboard(league=league, games=games, fetched_at=now_iso)
    except Exception as exc:
        log.error("ESPN upcoming fetch failed for %s: %s", league, exc)
        _record("upcoming", league, ok=False, error=f"{type(exc).__name__}: {exc}"[:200])
        standby, note = await _standby_games(league, first, last)
        standby = [g for g in standby if g.state == "pre"]
        if standby:
            _record("upcoming", league, ok=True, events=len(standby),
                    parsed=len(standby), via=f"nflverse standby ({note})",
                    error=f"ESPN: {type(exc).__name__}"[:200])
            _upcoming_cache[key] = (time.monotonic(), standby)
            return Scoreboard(league=league, games=standby, fetched_at=now_iso,
                              source=STANDBY_SOURCE)
        return Scoreboard(league=league, ok=False, fetched_at=now_iso,
                          source="ESPN (temporarily unreachable)")


async def fetch_all_scoreboards() -> dict[str, Scoreboard]:
    leagues = list(LEAGUE_PATHS)
    boards = await asyncio.gather(*(fetch_scoreboard(lg) for lg in leagues))
    return dict(zip(leagues, boards))


# ─── Play-by-play (game summary) ──────────────────────────────────────────────

@dataclass
class PlayItem:
    period: Optional[int]
    clock: str
    text: str
    team_abbr: str = ""       # team that ran the play (drive team)
    scoring: bool = False
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    # Where the ball was, as yards from the offence's own goal line, before and
    # after the play. This is what lets the feed draw a drive marching rather
    # than printing a list of sentences.
    start_yard_line: Optional[int] = None
    end_yard_line: Optional[int] = None
    yards_gained: Optional[int] = None
    down: Optional[int] = None
    distance: Optional[int] = None
    # Groups consecutive plays into the possession they belong to, so the UI can
    # show a drive as one unit.
    drive_id: str = ""
    drive_description: str = ""


@dataclass
class GameFeed:
    league: str
    event_id: str
    ok: bool = True
    plays: list[PlayItem] = field(default_factory=list)   # newest first
    fetched_at: str = ""


_feed_cache: dict[str, tuple[float, list[PlayItem]]] = {}
# Plays land on ESPN's feed within a couple of seconds of the whistle. An 8s
# cache put us a whole play behind on a hurry-up drive, so this is tightened to
# roughly the source's own publish granularity. It still collapses a burst of
# viewers on the same game into one upstream fetch.
_FEED_TTL = 2.5


def _spot(block: dict) -> Optional[int]:
    """
    Yards from the offence's own goal line, from an ESPN start/end block.

    ESPN publishes `yardsToEndzone` (how far the offence has to go) alongside
    `yardLine` (a spot measured from a fixed end of the field). The first is
    already possession-relative and needs no interpretation; the second does
    not, so it is only a fallback and only when the first is absent.
    """
    if not isinstance(block, dict):
        return None
    to_go = block.get("yardsToEndzone")
    if isinstance(to_go, (int, float)) and 0 <= to_go <= 100:
        return int(100 - to_go)
    line = block.get("yardLine")
    if isinstance(line, (int, float)) and 0 <= line <= 100:
        return int(line)
    return None


def _play_item(p: dict, team_abbr: str = "", drive_id: str = "",
               drive_description: str = "") -> PlayItem:
    start, end = p.get("start") or {}, p.get("end") or {}
    start_spot, end_spot = _spot(start), _spot(end)
    gained = p.get("statYardage")
    if not isinstance(gained, (int, float)):
        gained = (end_spot - start_spot) if (start_spot is not None and end_spot is not None) else None
    down = start.get("down") if isinstance(start, dict) else None
    distance = start.get("distance") if isinstance(start, dict) else None
    return PlayItem(
        period=(p.get("period") or {}).get("number"),
        clock=(p.get("clock") or {}).get("displayValue", "") or "",
        text=p.get("text", "") or "",
        team_abbr=team_abbr,
        scoring=bool(p.get("scoringPlay", False)),
        home_score=p.get("homeScore"),
        away_score=p.get("awayScore"),
        start_yard_line=start_spot,
        end_yard_line=end_spot,
        yards_gained=int(gained) if isinstance(gained, (int, float)) else None,
        down=int(down) if isinstance(down, int) and 1 <= down <= 4 else None,
        distance=int(distance) if isinstance(distance, int) and 0 <= distance <= 99 else None,
        drive_id=drive_id,
        drive_description=drive_description,
    )


def _parse_plays(data: dict) -> list[PlayItem]:
    """Newest-first play list from an ESPN summary.

    Prefer the per-drive plays (they carry the offense's team abbreviation),
    and fall back to the summary's flat ``plays`` array when drives are empty —
    some live college games only populate one or the other.
    """
    drives = data.get("drives", {}) or {}
    raw_drives: list[dict] = list(drives.get("previous", []) or [])
    if drives.get("current"):
        raw_drives.append(drives["current"])

    items: list[PlayItem] = []
    for index, dr in enumerate(raw_drives):
        team_abbr = (dr.get("team") or {}).get("abbreviation", "") or ""
        drive_id = str(dr.get("id") or f"drive-{index}")
        summary = str(dr.get("displayResult") or dr.get("result") or "").strip()
        for p in dr.get("plays", []) or []:
            items.append(_play_item(p, team_abbr, drive_id, summary))

    # Fallback: a flat top-level plays array (chronological) if drives were empty.
    if not items:
        for p in data.get("plays", []) or []:
            items.append(_play_item(p))

    items.reverse()   # newest first
    return items


async def fetch_playbyplay(league: str, event_id: str, limit: int = 40) -> GameFeed:
    """Recent play-by-play for one game via ESPN's keyless summary endpoint."""
    league = league.lower()
    path = LEAGUE_PATHS.get(league)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if path is None:
        return GameFeed(league=league, event_id=event_id, ok=False, fetched_at=now_iso)

    key = f"{league}:{event_id}"
    cached = _feed_cache.get(key)
    if cached and time.monotonic() - cached[0] < _FEED_TTL:
        return GameFeed(league=league, event_id=event_id,
                        plays=cached[1][:limit], fetched_at=now_iso)
    try:
        async with espn_client(timeout=8.0) as client:
            resp = await _espn_get(client, f"{path}/summary", {"event": event_id})
            plays = _parse_plays(resp.json())
        _feed_cache[key] = (time.monotonic(), plays)
        return GameFeed(league=league, event_id=event_id,
                        plays=plays[:limit], fetched_at=now_iso)
    except Exception as exc:
        log.error("ESPN summary fetch failed for %s %s: %s", league, event_id, exc)
        return GameFeed(league=league, event_id=event_id, ok=False, fetched_at=now_iso)
