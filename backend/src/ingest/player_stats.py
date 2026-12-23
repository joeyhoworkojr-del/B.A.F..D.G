"""
Per-player season usage from ESPN's keyless game summary.

The summary endpoint already backs play-by-play, and it also carries a
`leaders` block: for each team, the season's leading passer, rusher and
receiver. That is enough to build a usage profile for the players who actually
matter to a prop line, in one request per game, with no credentials.

Those are **season totals**, not per-game averages. This module read them as
averages for a season, which is how a passing-yards projection for a single
game came to read 3,660: Josh Allen's season total, carried through untouched
because the games-played field it tried to divide by is not in this payload.
Nothing downstream could catch it, because a projection has no idea what scale
its input arrived on. So the division now happens here, against a games count
taken from the team's win-loss record, and a player whose games cannot be
established is dropped rather than published at season scale.

Parsing is deliberately forgiving. ESPN publishes several shapes for the same
field depending on sport and season state, and this module can never raise —
a missing or unfamiliar payload yields no players, which the caller reports as
"no projection available" rather than inventing one.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .espn import ESPN_BASE, LEAGUE_PATHS, espn_client

log = logging.getLogger(__name__)

# Season usage barely moves inside a day; the game model refreshes far faster.
STATS_TTL_SECONDS = 900.0
_cache: dict[str, tuple[float, "PlayerPool"]] = {}

# ESPN's leader categories, mapped to the role the projection model needs.
_ROLE_BY_CATEGORY = {
    "passingYards": "passer",
    "passingLeader": "passer",
    "rushingYards": "rusher",
    "rushingLeader": "rusher",
    "receivingYards": "receiver",
    "receivingLeader": "receiver",
}


@dataclass
class PlayerUsage:
    """One player's per-game season averages, as published by ESPN."""
    athlete_id: str
    name: str
    short_name: str
    position: str
    team_abbr: str
    role: str                       # passer | rusher | receiver
    # True when the numbers are this game's actual box score rather than a
    # season average. Live props must never be presented as a projection.
    actual: bool = False
    games_played: int = 0
    # Only the fields the role actually uses are populated; the rest stay None
    # so a projection can tell "zero" from "not published".
    pass_attempts_pg: Optional[float] = None
    pass_yards_pg: Optional[float] = None
    pass_tds_pg: Optional[float] = None
    carries_pg: Optional[float] = None
    rush_yards_pg: Optional[float] = None
    rush_tds_pg: Optional[float] = None
    targets_pg: Optional[float] = None
    receptions_pg: Optional[float] = None
    rec_yards_pg: Optional[float] = None
    rec_tds_pg: Optional[float] = None


@dataclass
class PlayerPool:
    league: str
    event_id: str
    home_abbr: str = ""
    away_abbr: str = ""
    players: list[PlayerUsage] = field(default_factory=list)
    ok: bool = True
    fetched_at: str = ""
    source: str = "ESPN"


def _num(value) -> Optional[float]:
    """Pull a number out of ESPN's mixed string/number stat fields."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    # Values arrive as "271.4", "24-38", "1,204" or "3.9 AVG" depending on field.
    match = re.search(r"-?\d[\d,]*\.?\d*", text)
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def _stat_map(entry: dict) -> dict[str, float]:
    """Flatten a leader entry's statistics into name → value."""
    out: dict[str, float] = {}
    for stat in entry.get("statistics", []) or []:
        name = (stat.get("name") or stat.get("abbreviation") or "").strip()
        val = _num(stat.get("value", stat.get("displayValue")))
        if name and val is not None:
            out[name] = out.setdefault(name, val)
    # Some payloads put the headline number on the entry itself.
    headline = _num(entry.get("value", entry.get("displayValue")))
    if headline is not None:
        out.setdefault("_headline", headline)
    return out


def _rate(total: Optional[float], games: int) -> Optional[float]:
    """A season total as a per-game rate.

    There is deliberately no fallback. Returning the undivided total when the
    games count is missing is what published a 3,660-yard passing projection
    for a single game, and no caller can tell a total from a rate once it has
    been handed one.
    """
    if total is None or games <= 0:
        return None
    return round(total / games, 2)


# ESPN writes a leader's secondary stats into one string per category:
#   passing   "267/416, 24 TD, 14 INT"      receiving  "60 REC, 4 TD"
#   rushing   "290 CAR, 13 TD"
# with the headline number alongside it in `mainStat` ({"value": "3,377",
# "label": "YDS"}). None of it appears in a `statistics` array pregame, so
# anything not read out of here — attempts, carries, receptions, touchdowns —
# is simply absent from the usage profile.
def _summary_stats(entry: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    main = entry.get("mainStat") or {}
    label = str(main.get("label") or "").strip().upper()
    headline = _num(main.get("value"))
    if label and headline is not None:
        out[label] = headline

    for token in str(entry.get("summary") or "").split(","):
        token = token.strip()
        if not token:
            continue
        head = token.split()[0]
        if "/" in head:                 # "267/416" — completions over attempts
            made, _, attempts = head.partition("/")
            for key, raw in (("CMP", made), ("ATT", attempts)):
                value = _num(raw)
                if value is not None:
                    out.setdefault(key, value)
            continue
        parts = token.split()
        if len(parts) >= 2:
            value = _num(parts[0])
            if value is not None:
                out.setdefault(parts[-1].upper(), value)
    return out


def _usage(entry: dict, category: str, team_abbr: str,
           team_games: int) -> Optional[PlayerUsage]:
    athlete = entry.get("athlete") or {}
    name = (athlete.get("displayName") or athlete.get("fullName") or "").strip()
    if not name:
        return None
    role = _ROLE_BY_CATEGORY.get(category)
    if role is None:
        return None

    named = _stat_map(entry)
    short = _summary_stats(entry)

    # A per-player games count is the right divisor when the payload carries
    # one. It does not pregame — that absence is the whole bug — so the team's
    # own games stand in, and a player with neither is dropped rather than
    # published with a season total where a per-game number belongs.
    own = int(named.get("gamesPlayed") or named.get("GP") or 0)
    games = own or team_games
    if games <= 0:
        return None

    def total(*keys) -> Optional[float]:
        """The season total for a stat, by whichever name this payload used."""
        for key in keys:
            value = named.get(key)
            if value is not None:
                return value
        for key in keys:
            value = short.get(key)
            if value is not None:
                return value
        return None

    usage = PlayerUsage(
        athlete_id=str(athlete.get("id") or name),
        name=name,
        short_name=(athlete.get("shortName") or name).strip(),
        position=((athlete.get("position") or {}).get("abbreviation") or "").strip(),
        team_abbr=team_abbr,
        role=role,
        games_played=games,
    )

    if role == "passer":
        usage.pass_attempts_pg = _rate(total("passingAttempts", "ATT"), games)
        usage.pass_yards_pg = _rate(
            total("passingYards", "YDS", "_headline"), games)
        usage.pass_tds_pg = _rate(total("passingTouchdowns", "TD"), games)
    elif role == "rusher":
        usage.carries_pg = _rate(total("rushingAttempts", "CAR"), games)
        usage.rush_yards_pg = _rate(
            total("rushingYards", "YDS", "_headline"), games)
        usage.rush_tds_pg = _rate(total("rushingTouchdowns", "TD"), games)
    else:
        usage.targets_pg = _rate(total("receivingTargets", "TGTS"), games)
        usage.receptions_pg = _rate(total("receptions", "REC"), games)
        usage.rec_yards_pg = _rate(
            total("receivingYards", "YDS", "_headline"), games)
        usage.rec_tds_pg = _rate(total("receivingTouchdowns", "TD"), games)

    return usage


# ESPN's boxscore stat groups, and the column order it publishes for each.
_BOX_GROUPS = {
    "passing": ("passer", ("C/ATT", "YDS", "AVG", "TD", "INT")),
    "rushing": ("rusher", ("CAR", "YDS", "AVG", "TD", "LONG")),
    "receiving": ("receiver", ("REC", "YDS", "AVG", "TD", "LONG")),
}


def _box_usage(entry: dict, group: str, team_abbr: str, keys: tuple[str, ...]) -> Optional[PlayerUsage]:
    """One player's actual line from the box score."""
    athlete = entry.get("athlete") or {}
    name = (athlete.get("displayName") or athlete.get("fullName") or "").strip()
    if not name:
        return None
    role = _BOX_GROUPS[group][0]
    values = entry.get("stats", []) or []
    stats = {k: _num(v) for k, v in zip(keys, values)}

    usage = PlayerUsage(
        athlete_id=str(athlete.get("id") or name),
        name=name,
        short_name=(athlete.get("shortName") or name).strip(),
        position=((athlete.get("position") or {}).get("abbreviation") or "").strip(),
        team_abbr=team_abbr,
        role=role,
        games_played=1,
        actual=True,
    )
    if role == "passer":
        # "C/ATT" arrives as "24/38"; _num takes the completions, so split it.
        raw = values[0] if values else ""
        if isinstance(raw, str) and "/" in raw:
            usage.pass_attempts_pg = _num(raw.split("/", 1)[1])
        usage.pass_yards_pg = stats.get("YDS")
        usage.pass_tds_pg = stats.get("TD")
    elif role == "rusher":
        usage.carries_pg = stats.get("CAR")
        usage.rush_yards_pg = stats.get("YDS")
        usage.rush_tds_pg = stats.get("TD")
    else:
        usage.receptions_pg = stats.get("REC")
        usage.rec_yards_pg = stats.get("YDS")
        usage.rec_tds_pg = stats.get("TD")
    return usage


def _parse_boxscore(data: dict, pool: "PlayerPool") -> list[PlayerUsage]:
    """
    Every player with a recorded stat in this game.

    Only populated once a game is under way. Pregame the box score is empty and
    the season `leaders` block is the only usable source, which is why both are
    parsed rather than one replacing the other.
    """
    out: list[PlayerUsage] = []
    for team_block in ((data.get("boxscore") or {}).get("players") or []):
        abbr = _team_abbr(team_block.get("team") or {})
        for group in team_block.get("statistics", []) or []:
            name = (group.get("name") or "").strip().lower()
            if name not in _BOX_GROUPS:
                continue
            keys = tuple(k.upper() for k in (group.get("keys") or group.get("labels") or ()))
            if not keys:
                keys = _BOX_GROUPS[name][1]
            for entry in group.get("athletes", []) or []:
                usage = _box_usage(entry, name, abbr, keys)
                if usage is not None:
                    out.append(usage)
    return out


def _team_abbr(team: dict) -> str:
    return str(team.get("abbreviation") or team.get("shortDisplayName") or "").strip()


def _games_from_record(competitor: dict) -> int:
    """How many games a team has played, from its win-loss record.

    ESPN's pregame payload carries no games-played figure for a player, but it
    does carry the team's record ("11-3", occasionally "11-3-1"), and a season
    total divided by the team's games is the per-game rate for anyone who
    played the whole season.

    It is an approximation in one direction: a player who missed games has his
    rate divided by more games than he played, so his projection comes out low
    rather than high. That is the safer error of the two, and it is reported as
    an approximation rather than presented as his own game count.
    """
    records = competitor.get("record")
    if isinstance(records, dict):
        records = [records]
    for entry in records or []:
        if not isinstance(entry, dict):
            continue
        if (entry.get("type") or "total") != "total":
            continue
        parts = str(entry.get("summary") or entry.get("displayValue") or "").split("-")
        played = 0
        for part in parts[:3]:
            value = _num(part)
            if value is None:
                return 0
            played += int(value)
        if played > 0:
            return played
    return 0


def parse_pool(league: str, event_id: str, data: dict) -> PlayerPool:
    """Turn a summary payload into a player pool. Never raises."""
    pool = PlayerPool(league=league, event_id=event_id)
    try:
        competitors = ((data.get("header") or {}).get("competitions") or [{}])[0].get("competitors", [])
        games_by_team: dict[str, int] = {}
        for c in competitors:
            abbr = _team_abbr(c.get("team") or {})
            if abbr:
                games_by_team[abbr] = _games_from_record(c)
            if (c.get("homeAway") or "") == "home":
                pool.home_abbr = abbr
            elif (c.get("homeAway") or "") == "away":
                pool.away_abbr = abbr

        seen: set[tuple[str, str]] = set()
        for team_block in data.get("leaders", []) or []:
            abbr = _team_abbr(team_block.get("team") or {})
            games = games_by_team.get(abbr, 0)
            for cat in team_block.get("leaders", []) or []:
                category = (cat.get("name") or "").strip()
                for entry in cat.get("leaders", []) or []:
                    usage = _usage(entry, category, abbr, games)
                    if usage is None:
                        continue
                    key = (usage.athlete_id, usage.role)
                    if key in seen:
                        continue
                    seen.add(key)
                    pool.players.append(usage)

        # Actual box-score lines supersede season averages for the same player
        # and role: once a game starts, what happened beats what was expected.
        actual = _parse_boxscore(data, pool)
        if actual:
            by_key = {(p.athlete_id, p.role): p for p in pool.players}
            for player in actual:
                by_key[(player.athlete_id, player.role)] = player
            pool.players = list(by_key.values())
    except Exception as exc:            # a shape we don't know must not 500
        log.warning("player pool parse failed for %s %s: %s", league, event_id, exc)
        return PlayerPool(league=league, event_id=event_id, ok=False)
    return pool


async def fetch_player_pool(league: str, event_id: str) -> PlayerPool:
    """Season usage for the players in one game. Never raises."""
    league = league.lower()
    path = LEAGUE_PATHS.get(league)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if path is None:
        return PlayerPool(league=league, event_id=event_id, ok=False, fetched_at=now_iso)

    key = f"{league}:{event_id}"
    cached = _cache.get(key)
    if cached and time.monotonic() - cached[0] < STATS_TTL_SECONDS:
        pool = cached[1]
        pool.fetched_at = now_iso
        return pool

    try:
        async with espn_client(timeout=8.0) as client:
            resp = await client.get(f"{ESPN_BASE}/{path}/summary", params={"event": event_id})
            resp.raise_for_status()
            pool = parse_pool(league, event_id, resp.json())
        pool.fetched_at = now_iso
        if pool.ok:
            _cache[key] = (time.monotonic(), pool)
        return pool
    except Exception as exc:
        log.error("player pool fetch failed for %s %s: %s", league, event_id, exc)
        return PlayerPool(league=league, event_id=event_id, ok=False, fetched_at=now_iso)


# ── nflverse enrichment (NFL only) ───────────────────────────────────────────

# nflverse position → the single role this app projects a player in. A QB does
# rush and a back does catch, but the prop set is chosen per role, and picking
# the player's primary one keeps a projection from claiming a market their
# usage does not support.
_ROLE_BY_POSITION = {
    "QB": "passer",
    "RB": "rusher", "FB": "rusher", "HB": "rusher",
    "WR": "receiver", "TE": "receiver",
}

# nflverse abbreviations match ESPN's except for Washington.
_NFLVERSE_TEAM_ALIASES = {"WAS": "WSH", "LAR": "LA", "OAK": "LV", "SD": "LAC", "STL": "LA"}
# The same map read backwards, to ask nflverse for a team by the code it uses.
_ESPN_TO_NFLVERSE = {"WSH": "WAS"}

# Recent form beats a season average diluted by a role a player no longer has.
FORM_GAMES = 6


def _usage_from_form(form) -> Optional[PlayerUsage]:
    role = _ROLE_BY_POSITION.get(form.position)
    if role is None:
        return None
    team = _NFLVERSE_TEAM_ALIASES.get(form.team, form.team)
    return PlayerUsage(
        athlete_id=f"nflverse:{form.player_id}",
        name=form.name,
        short_name=form.name,
        position=form.position,
        team_abbr=team,
        role=role,
        actual=False,
        games_played=form.games,
        pass_attempts_pg=form.pass_attempts_pg,
        pass_yards_pg=form.pass_yards_pg,
        pass_tds_pg=form.pass_tds_pg,
        carries_pg=form.carries_pg,
        rush_yards_pg=form.rush_yards_pg,
        rush_tds_pg=form.rush_tds_pg,
        targets_pg=form.targets_pg,
        receptions_pg=form.receptions_pg,
        rec_yards_pg=form.rec_yards_pg,
        rec_tds_pg=form.rec_tds_pg,
    )


# How many games of a player's log to carry. Enough to measure a spread and
# show a reader where the projection came from, without turning one game page
# into a season archive.
LOG_GAMES = 10


async def game_logs_for(pool: PlayerPool) -> dict:
    """
    Per-market game logs for every player in a pool that has one on file.

    Keyed by athlete id, then by market. This is what lets a projection carry
    the player's own spread rather than a league-wide one, and what lets the
    page show the games behind the number instead of asserting it.

    NFL only, because the weekly data is nflverse's and nflverse is the NFL.
    A failure returns nothing rather than raising: projections without logs are
    still projections, they simply fall back to the market-wide spread and say
    so.
    """
    if pool.league != "nfl":
        return {}
    try:
        from src.ingest import nflverse

        data = await nflverse.load_season()
        if not data.ok:
            return {}

        out: dict[str, dict] = {}
        for player in pool.players:
            # Only players matched to a weekly row have a log; the id carries
            # the provenance, so there is no guessing involved.
            if not player.athlete_id.startswith("nflverse:"):
                continue
            player_id = player.athlete_id.split(":", 1)[1]
            markets: dict[str, list] = {}
            for market in nflverse.MARKET_FIELDS:
                log = nflverse.player_log(
                    data, player_id, market, last_n=LOG_GAMES,
                )
                if log:
                    markets[market] = log
            if markets:
                out[player.athlete_id] = markets
        return out
    except Exception as exc:
        log.warning("game logs skipped: %s", exc)
        return {}


async def enrich_with_nflverse(pool: PlayerPool) -> PlayerPool:
    """
    Widen an NFL pool from ESPN's three leaders per team to everyone who has
    actually been playing.

    ESPN's summary carries the season's leading passer, rusher and receiver —
    six players for a game. nflverse carries every player's week. Both are kept:
    an ESPN row flagged `actual` is this game's real box score and always wins,
    and nflverse fills in the rest of the roster behind it.

    A failure here is not a failure of the pool. The ESPN players are returned
    untouched and the caller is none the wiser.
    """
    if pool.league != "nfl" or not (pool.home_abbr or pool.away_abbr):
        return pool

    try:
        from src.ingest import nflverse

        data = await nflverse.load_season()
        if not data.ok:
            return pool

        # The two feeds spell the same player differently — ESPN "James Cook
        # III", nflverse "James Cook" — so comparing names as written put both
        # on the board, two rush-yard props for one running back with different
        # numbers on them. The surname-and-initial key is the one thing the
        # feeds agree on.
        from .prop_lines import normalise_name

        wanted = {a for a in (pool.home_abbr, pool.away_abbr) if a}
        existing = {(normalise_name(p.name), p.role) for p in pool.players}
        added: list[PlayerUsage] = []
        for team in wanted:
            source_code = _ESPN_TO_NFLVERSE.get(team, team)
            for form in nflverse.player_form(data, team=source_code, last_n=FORM_GAMES):
                usage = _usage_from_form(form)
                if usage is None or usage.team_abbr not in wanted:
                    continue
                key = (normalise_name(usage.name), usage.role)
                if key in existing:
                    continue
                existing.add(key)
                added.append(usage)

        if not added:
            return pool
        pool.players = pool.players + added
        pool.source = f"{pool.source} + nflverse {data.season}"
        return pool
    except Exception as exc:
        log.warning("nflverse enrichment skipped: %s", exc)
        return pool
