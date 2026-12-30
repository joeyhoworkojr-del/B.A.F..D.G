"""Soccer and NFL prediction endpoints with live conditions and value math."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException

from src.api.schemas import (
    LiveGameOut,
    AdjustmentOut,
    BestBetOut,
    BestBetsResponse,
    BestParlayResponse,
    EdgeOut,
    ParlayLeg,
    ParlayTicket,
    NFLPredictRequest,
    NFLPredictResponse,
    PlayerPropOut,
    RankedTeam,
    RankingsResponse,
    SimOut,
    SoccerPredictRequest,
    SoccerPredictResponse,
    TeamInfo,
    TotalsOut,
    WDLProbs,
    WeatherInfoOut,
    WhyFactorOut,
)
from src.data.cfl import all_cfl_teams_sorted, get_cfl_team
from src.data.mlb import all_mlb_teams_sorted, get_mlb_team
from src.data.ncaaf import all_ncaaf_teams_sorted, get_ncaaf_team
from src.data.nfl import all_nfl_teams_sorted, get_nfl_team
from src.data.world_cup import (
    R16_FIXTURES,
    TEAMS,
    all_teams_sorted,
    get_scorers_for_team,
    get_team,
)
from src.ingest.espn import (
    _ET, LiveGame, fetch_scoreboard, fetch_upcoming, is_current,
)
from src.ingest.polymarket import fetch_league_markets, match_game
from src.ingest.weather import (
    WeatherReport,
    fetch_gridiron_weather,
    fetch_weather,
    forecast_for_venue,
)
from src.predict.adjustments import (
    Adjustment,
    mlb_lineup_adjustments,
    mlb_weather_adjustments,
    nfl_lineup_adjustments,
    nfl_weather_adjustments,
    soccer_altitude_adjustments,
    soccer_lineup_adjustments,
    soccer_weather_adjustments,
)
from src.predict.baseball import predict_mlb_game
from src.predict.gridiron import LEAGUE_PARAMS as GRIDIRON_PARAMS
from src.predict.gridiron import live_projection, predict_nfl_game, win_probability
from src.predict.soccer import predict_match
from src.predict import priors
from src.predict import quarterback as qb_model
from src.api import cache as response_cache
from src.chat import events as chat_events
from src.track import ledger, ratings, win_history
from src.value.edge import american_to_decimal
from src.simulate.monte_carlo import simulate_soccer
from src.value.edge import BetEdge, edge_rating, evaluate_market
from src.model_version import MODEL_VERSION
from src.ingest import prop_lines
from src.ingest.player_stats import enrich_with_nflverse, fetch_player_pool, game_logs_for
from src.predict import distributions
from src.predict import player_props
from src.predict.player_props import project_game

log = logging.getLogger(__name__)

router = APIRouter()


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _weather_out(w: Optional[WeatherReport]) -> Optional[WeatherInfoOut]:
    if w is None:
        return None
    return WeatherInfoOut(
        venue=w.venue,
        temperature_c=w.temperature_c,
        wind_speed_kmh=w.wind_speed_kmh,
        precipitation_prob=w.precipitation_prob,
        condition=w.condition,
        is_indoor=w.is_indoor,
    )


def _adjustments_out(conditions: list) -> list[AdjustmentOut]:
    return [
        AdjustmentOut(
            label=a.label, detail=a.detail, source=a.source,
            home_xg_mult=a.home_xg_mult, away_xg_mult=a.away_xg_mult,
            home_pts_delta=a.home_pts_delta, away_pts_delta=a.away_pts_delta,
        )
        for a in conditions
    ]


def _edges_out(edges: list[BetEdge]) -> list[EdgeOut]:
    return [
        EdgeOut(
            market=e.market, selection=e.selection,
            model_prob=e.model_prob, implied_prob=e.implied_prob,
            market_prob=e.market_prob, decimal_odds=e.decimal_odds,
            fair_odds=e.fair_odds, edge_pp=e.edge_pp,
            ev_per_unit=e.ev_per_unit, kelly_stake=e.kelly_stake,
            rating=e.rating,
        )
        for e in edges
    ]


def _wdl(probs) -> WDLProbs:
    return WDLProbs(
        home_win=probs.home_win, draw=probs.draw, away_win=probs.away_win,
        home_xg=probs.home_xg, away_xg=probs.away_xg,
    )


# ─── Soccer ───────────────────────────────────────────────────────────────────

@router.get("/teams/soccer", response_model=list[TeamInfo], tags=["Teams"])
def list_soccer_teams() -> list[TeamInfo]:
    return [
        TeamInfo(
            code=t.code, name=t.name, flag=t.flag, elo=t.elo,
            group=t.group, is_host=t.is_host,
        )
        for t in all_teams_sorted()
    ]


@router.post("/predict/soccer", response_model=SoccerPredictResponse, tags=["Predictions"])
async def predict_soccer(req: SoccerPredictRequest) -> SoccerPredictResponse:
    home_code = req.home.upper()
    away_code = req.away.upper()

    try:
        home_t = get_team(home_code)
        away_t = get_team(away_code)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Find SR reference probs and venue if a live fixture matches
    sr_hw = sr_dr = sr_aw = None
    fixture_venue: Optional[str] = None
    for fix in R16_FIXTURES:
        if fix.home == home_code and fix.away == away_code:
            sr_hw, sr_dr, sr_aw = fix.sr_home_win, fix.sr_draw, fix.sr_away_win
            fixture_venue = fix.venue or None
            break

    # ── Live conditions ──
    adjustments = []
    weather: Optional[WeatherReport] = None
    if req.apply_weather:
        venue = req.venue or fixture_venue
        if venue:
            weather = await fetch_weather(venue)
            adjustments.extend(soccer_weather_adjustments(weather))
            # Altitude is a property of the venue, not the weather — it applies
            # even indoors and regardless of the host designation.
            adjustments.extend(soccer_altitude_adjustments(
                venue, home_code, away_code, home_t.name, away_t.name,
            ))
    if req.apply_lineups:
        adjustments.extend(soccer_lineup_adjustments(
            home_code, away_code, req.missing_home, req.missing_away,
        ))

    scorers = get_scorers_for_team(home_code) + get_scorers_for_team(away_code)

    result = predict_match(
        home_code, away_code,
        ratings.adjust("wc", home_code, home_t.elo),
        ratings.adjust("wc", away_code, away_t.elo),
        home_is_host=home_t.is_host,
        neutral=req.neutral,
        defensive_dampener=req.defensive_dampener,
        sr_home_win=sr_hw,
        sr_draw=sr_dr,
        sr_away_win=sr_aw,
        scorers=scorers,
        adjustments=adjustments,
    )

    sim = simulate_soccer(
        result.model_probs.home_xg,
        result.model_probs.away_xg,
        knockout=req.knockout,
    )

    # ── Market edges ──
    edges: list[BetEdge] = []
    if req.odds:
        fmt = req.odds.format
        edges += evaluate_market(
            "1X2",
            [
                (f"{home_t.name} win", result.blended_probs.home_win, req.odds.home),
                ("Draw", result.blended_probs.draw, req.odds.draw),
                (f"{away_t.name} win", result.blended_probs.away_win, req.odds.away),
            ],
            odds_format=fmt,
        )
        edges += evaluate_market(
            "Total 2.5",
            [
                ("Over 2.5", result.totals.over_2_5, req.odds.over_2_5),
                ("Under 2.5", result.totals.under_2_5, req.odds.under_2_5),
            ],
            odds_format=fmt,
        )
        edges.sort(key=lambda e: -e.edge_pp)

    return SoccerPredictResponse(
        home_team=TeamInfo(
            code=home_t.code, name=home_t.name, flag=home_t.flag,
            elo=home_t.elo, group=home_t.group, is_host=home_t.is_host,
        ),
        away_team=TeamInfo(
            code=away_t.code, name=away_t.name, flag=away_t.flag,
            elo=away_t.elo, group=away_t.group, is_host=away_t.is_host,
        ),
        model_probs=_wdl(result.model_probs),
        blended_probs=_wdl(result.blended_probs),
        totals=TotalsOut(
            over_1_5=result.totals.over_1_5,
            under_1_5=result.totals.under_1_5,
            over_2_5=result.totals.over_2_5,
            under_2_5=result.totals.under_2_5,
            over_3_5=result.totals.over_3_5,
            under_3_5=result.totals.under_3_5,
            over_4_5=result.totals.over_4_5,
            under_4_5=result.totals.under_4_5,
            btts=result.totals.btts,
            btts_no=result.totals.btts_no,
            home_over_0_5=result.totals.home_over_0_5,
            home_over_1_5=result.totals.home_over_1_5,
            home_over_2_5=result.totals.home_over_2_5,
            away_over_0_5=result.totals.away_over_0_5,
            away_over_1_5=result.totals.away_over_1_5,
            away_over_2_5=result.totals.away_over_2_5,
            most_likely_total=result.totals.most_likely_total,
            expected_scoreline=list(result.totals.expected_scoreline),
            over_by_line=result.totals.over_by_line,
        ),
        player_props=[
            PlayerPropOut(
                name=p.name, team=p.team,
                anytime_scorer=p.anytime_scorer,
                two_plus_goals=p.two_plus_goals,
                xg=p.xg,
            )
            for p in result.player_props
        ],
        scoreline_grid=result.scoreline_grid,
        why_factors=[
            WhyFactorOut(label=f.label, value=f.value)
            for f in result.why_factors
        ],
        simulation=SimOut(
            home_wins=sim.home_wins,
            draws=sim.draws,
            away_wins=sim.away_wins,
            home_advance=sim.home_advance,
            away_advance=sim.away_advance,
            home_score_dist={str(k): v for k, v in sim.home_score_dist.items()},
            away_score_dist={str(k): v for k, v in sim.away_score_dist.items()},
            total_score_dist={str(k): v for k, v in sim.total_score_dist.items()},
            std_error=sim.std_error,
        ),
        sim_error_bound=result.sim_error_bound,
        has_sr_data=result.has_sr_data,
        base_probs=_wdl(result.base_probs) if result.base_probs else None,
        conditions=_adjustments_out(result.conditions),
        weather=_weather_out(weather),
        fair_odds=result.fair_odds,
        edges=_edges_out(edges),
    )


# ─── NFL ──────────────────────────────────────────────────────────────────────

@router.get("/teams/nfl", response_model=list[TeamInfo], tags=["Teams"])
def list_nfl_teams() -> list[TeamInfo]:
    return [
        TeamInfo(
            code=t.code, name=f"{t.city} {t.name}", flag=t.flag,
            elo=t.elo, conference=t.conference, division=t.division,
        )
        for t in all_nfl_teams_sorted()
    ]


_TEAM_GETTERS = {
    "nfl": get_nfl_team, "ncaaf": get_ncaaf_team,
    "cfl": get_cfl_team, "mlb": get_mlb_team,
}


def _effective_elo(league: str, code: str) -> float:
    """Static prior → feed-derived prior → self-correcting delta."""
    static = _TEAM_GETTERS[league](code).elo
    shifted, _ = priors.prior_elo(league, code, static)
    return ratings.adjust(league, code, shifted)


async def _predict_gridiron(req: NFLPredictRequest, league: str) -> NFLPredictResponse:
    home_code = req.home.upper()
    away_code = req.away.upper()
    get_team_fn = _TEAM_GETTERS[league]

    try:
        home_t = get_team_fn(home_code)
        away_t = get_team_fn(away_code)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Two layers on top of the static rating: the feed-derived prior (nflverse
    # EPA / CFBD SP+), then whatever recent graded results have taught us. Each
    # falls back cleanly to the layer beneath when its data is unavailable.
    home_prior, _ = priors.prior_elo(league, home_code, home_t.elo)
    away_prior, _ = priors.prior_elo(league, away_code, away_t.elo)
    home_elo = ratings.adjust(league, home_code, home_prior)
    away_elo = ratings.adjust(league, away_code, away_prior)

    # ── Live conditions ──
    # College football has no per-team stadium/roster data here, so it runs
    # purely off ratings + the market line (its most accurate signal anyway).
    has_live_conditions = league in ("nfl", "cfl", "mlb")
    adjustments = []
    weather: Optional[WeatherReport] = None
    if req.apply_weather:
        # The venue first, because it is the only thing that answers for a
        # neutral site or for college. Keying off the home team's stadium
        # returns the weather over an empty ground a continent from the game,
        # which is why bowls were excluded from weather altogether rather
        # than answered wrongly. With a venue there is no need to exclude
        # them: the Rose Bowl has a forecast like anywhere else.
        if req.venue_id and req.kickoff:
            weather = await forecast_for_venue(
                req.venue_id, req.kickoff,
                venue_name=req.venue_name, is_indoor=req.venue_indoor,
            )
        # Home stadium as the fallback, on the same terms as before: only
        # where the home ground is actually the game's ground.
        if weather is None and not req.neutral_site and has_live_conditions:
            weather = await fetch_gridiron_weather(league, home_code)
        adjustments.extend(
            mlb_weather_adjustments(weather) if league == "mlb"
            else nfl_weather_adjustments(weather)
        )
    if req.apply_lineups and has_live_conditions:
        if league == "mlb":
            adjustments.extend(mlb_lineup_adjustments(
                home_code, away_code, req.missing_home, req.missing_away,
            ))
        else:
            adjustments.extend(nfl_lineup_adjustments(
                home_code, away_code, req.missing_home, req.missing_away,
                sport=league,
            ))

    # ── Quarterback change ──
    # The largest single roster factor in football, and one a ratings model
    # misses entirely: a team's rating reflects whoever has been playing, so a
    # change of starter is invisible to it until weeks of results catch up.
    # Silent when the usual starter is playing, which is most games — this
    # adjusts the exceptions rather than nudging every projection.
    if league == "nfl" and req.apply_lineups:
        home_qb, away_qb = await qb_model.changes_for(home_code, away_code)
        for change, is_home in ((home_qb, True), (away_qb, False)):
            if change is None:
                continue
            adjustments.append(Adjustment(
                label=f"{change.team} QB change",
                detail=change.detail,
                source="lineup",
                home_pts_delta=change.points if is_home else 0.0,
                away_pts_delta=0.0 if is_home else change.points,
            ))

    if league == "mlb":
        result = predict_mlb_game(
            home_code, away_code,
            home_elo, away_elo,
            neutral_site=req.neutral_site,
            spread_line=req.spread_line,
            total_line=req.total_line,
            adjustments=adjustments,
        )
    else:
        result = predict_nfl_game(
            home_code, away_code,
            home_elo, away_elo,
            neutral_site=req.neutral_site,
            spread_line=req.spread_line,
            total_line=req.total_line,
            adjustments=adjustments,
            league=league,
        )

    # ── Market edges ──
    edges: list[BetEdge] = []
    if req.odds:
        fmt = req.odds.format
        edges += evaluate_market(
            "Moneyline",
            [
                (f"{home_t.name} ML", result.home_win_prob, req.odds.moneyline_home),
                (f"{away_t.name} ML", result.away_win_prob, req.odds.moneyline_away),
            ],
            odds_format=fmt,
        )
        spread_txt = f"{result.predicted_spread:+.1f}" if req.spread_line is None else f"{req.spread_line:+.1f}"
        edges += evaluate_market(
            f"Spread {spread_txt}",
            [
                (f"{home_t.name} cover", result.home_cover_prob, req.odds.spread_home_price),
                (f"{away_t.name} cover", result.away_cover_prob, req.odds.spread_away_price),
            ],
            odds_format=fmt,
        )
        edges += evaluate_market(
            f"Total {result.total_line}",
            [
                (f"Over {result.total_line}", result.over_prob, req.odds.over_price),
                (f"Under {result.total_line}", result.under_prob, req.odds.under_price),
            ],
            odds_format=fmt,
        )
        edges.sort(key=lambda e: -e.edge_pp)

    def _full_name(t) -> str:
        city = getattr(t, "city", "")
        return f"{city} {t.name}".strip() if city else t.name

    return NFLPredictResponse(
        home_team=TeamInfo(
            code=home_t.code, name=_full_name(home_t),
            flag=home_t.flag, elo=home_t.elo,
            conference=getattr(home_t, "conference", None),
            division=getattr(home_t, "division", None),
        ),
        away_team=TeamInfo(
            code=away_t.code, name=_full_name(away_t),
            flag=away_t.flag, elo=away_t.elo,
            conference=getattr(away_t, "conference", None),
            division=getattr(away_t, "division", None),
        ),
        home_win_prob=result.home_win_prob,
        away_win_prob=result.away_win_prob,
        predicted_spread=result.predicted_spread,
        home_cover_prob=result.home_cover_prob,
        away_cover_prob=result.away_cover_prob,
        total_points_estimate=result.total_points_estimate,
        why_factors=[WhyFactorOut(**f) for f in result.why_factors],
        home_expected_pts=result.home_expected_pts,
        away_expected_pts=result.away_expected_pts,
        total_line=result.total_line,
        over_prob=result.over_prob,
        under_prob=result.under_prob,
        over_by_line=result.over_by_line,
        home_team_total_over=result.home_team_total_over,
        away_team_total_over=result.away_team_total_over,
        base_home_win_prob=result.base_home_win_prob,
        base_total_estimate=result.base_total_estimate,
        conditions=_adjustments_out(result.conditions),
        weather=_weather_out(weather),
        fair_odds=result.fair_odds,
        edges=_edges_out(edges),
    )


@router.post("/predict/nfl", response_model=NFLPredictResponse, tags=["Predictions"])
async def predict_nfl(req: NFLPredictRequest) -> NFLPredictResponse:
    return await _predict_gridiron(req, "nfl")


@router.post("/predict/ncaaf", response_model=NFLPredictResponse, tags=["Predictions"])
async def predict_ncaaf(req: NFLPredictRequest) -> NFLPredictResponse:
    """NCAA FBS football — same engine, college scoring environment. Unknown
    teams fall back to a neutral baseline and lean on the market line."""
    return await _predict_gridiron(req, "ncaaf")


@router.get("/teams/ncaaf", response_model=list[TeamInfo], tags=["Teams"])
def list_ncaaf_teams() -> list[TeamInfo]:
    # De-dupe alt abbreviations that share a name (e.g. UGA/GA, BSU/BOIS).
    seen: set[str] = set()
    out: list[TeamInfo] = []
    for t in all_ncaaf_teams_sorted():
        if t.name in seen:
            continue
        seen.add(t.name)
        out.append(TeamInfo(
            code=t.code, name=t.name, flag=t.flag,
            elo=t.elo, conference=t.conference,
        ))
    return out


@router.get("/rankings/ncaaf", response_model=RankingsResponse, tags=["Rankings"])
def ncaaf_rankings() -> RankingsResponse:
    seen: set[str] = set()
    teams: list[RankedTeam] = []
    for t in all_ncaaf_teams_sorted():
        if t.name in seen:
            continue
        seen.add(t.name)
        teams.append(RankedTeam(
            rank=len(teams) + 1, code=t.code, name=t.name,
            flag=t.flag, elo=t.elo, conference=t.conference,
        ))
    return RankingsResponse(sport="ncaaf", teams=teams)


@router.post("/predict/cfl", response_model=NFLPredictResponse, tags=["Predictions"])
async def predict_cfl(req: NFLPredictRequest) -> NFLPredictResponse:
    """CFL prediction — same engine, 3-down scoring environment."""
    return await _predict_gridiron(req, "cfl")


@router.get("/teams/cfl", response_model=list[TeamInfo], tags=["Teams"])
def list_cfl_teams() -> list[TeamInfo]:
    return [
        TeamInfo(
            code=t.code, name=f"{t.city} {t.name}", flag=t.flag,
            elo=t.elo, division=t.division,
        )
        for t in all_cfl_teams_sorted()
    ]


@router.get("/rankings/cfl", response_model=RankingsResponse, tags=["Rankings"])
def cfl_rankings() -> RankingsResponse:
    teams = [
        RankedTeam(
            rank=i + 1, code=t.code, name=f"{t.city} {t.name}",
            flag=t.flag, elo=t.elo,
        )
        for i, t in enumerate(all_cfl_teams_sorted())
    ]
    return RankingsResponse(sport="cfl", teams=teams)


@router.post("/predict/mlb", response_model=NFLPredictResponse, tags=["Predictions"])
async def predict_mlb(req: NFLPredictRequest) -> NFLPredictResponse:
    """MLB prediction — Poisson run-scoring grid with park factors."""
    return await _predict_gridiron(req, "mlb")


@router.get("/teams/mlb", response_model=list[TeamInfo], tags=["Teams"])
def list_mlb_teams() -> list[TeamInfo]:
    return [
        TeamInfo(
            code=t.code, name=f"{t.city} {t.name}", flag=t.flag,
            elo=t.elo, conference=t.league, division=t.division,
        )
        for t in all_mlb_teams_sorted()
    ]


@router.get("/rankings/mlb", response_model=RankingsResponse, tags=["Rankings"])
def mlb_rankings() -> RankingsResponse:
    teams = [
        RankedTeam(
            rank=i + 1, code=t.code, name=f"{t.city} {t.name}",
            flag=t.flag, elo=t.elo, conference=t.league,
        )
        for i, t in enumerate(all_mlb_teams_sorted())
    ]
    return RankingsResponse(sport="mlb", teams=teams)


# ─── Today: auto-predict every game + live market comparison ─────────────────

# ESPN abbreviation → our team code, where they differ. ESPN is inconsistent
# about CFL abbreviations across endpoints, so we cover every form seen.
_ESPN_ALIASES: dict[str, dict[str, str]] = {
    "nfl": {"LAR": "LA", "WAS": "WSH"},
    "cfl": {
        "SAS": "SSK", "SASK": "SSK",             # Saskatchewan
        "WNP": "WPG", "WIN": "WPG", "WPG": "WPG",  # Winnipeg
        "BCL": "BC", "BClions": "BC",             # BC Lions
        "CAL": "CGY",                             # Calgary
        "EDM": "EDM", "ESK": "EDM",               # Edmonton (ex-Eskimos)
        "MTL": "MTL", "MON": "MTL",               # Montreal
        "HAM": "HAM", "TOR": "TOR", "OTT": "OTT",
    },
    "mlb": {"OAK": "ATH", "CWS": "CHW", "AZ": "ARI"},
}


def _map_code(league: str, abbr: str) -> Optional[str]:
    code = _ESPN_ALIASES.get(league, {}).get(abbr.upper(), abbr.upper())
    try:
        _TEAM_GETTERS[league](code)
        return code
    except KeyError:
        return None


# How many games are modelled at once. Each one can touch the weather feed, so
# doing them in a row made a board wait on a chain of round trips; doing them
# all at once would open sixty sockets from a shared-cpu machine. Eight keeps
# the wall time down without becoming the thing that is slow.
SLATE_CONCURRENCY = 8


async def _slate_entries(league: str, games: list, poly, *, snapshot: bool = False) -> list[dict]:
    """
    Model a slate concurrently, preserving the order it was given in.

    A game that fails is dropped, not raised. `asyncio.gather` propagates the
    first exception by default, which meant one bad game anywhere in sixty
    emptied the whole board — and because the background warm loop swallows
    what it catches, the cache then never filled and every reader got nothing
    at all. A board missing one game is worth far more than no board.
    """
    if not games:
        return []
    limit = asyncio.Semaphore(SLATE_CONCURRENCY)
    # One read for the whole slate rather than one per game: the opening lines
    # live in the ledger, which is Redis in production.
    openings = ledger.openings_for([f"{league}:{g.event_id}" for g in games])

    async def one(game):
        async with limit:
            return await _slate_entry(
                league, game, poly, snapshot=snapshot,
                opening=openings.get(f"{league}:{game.event_id}") or {},
            )

    results = await asyncio.gather(
        *(one(g) for g in games), return_exceptions=True,
    )
    out: list[dict] = []
    for game, result in zip(games, results):
        if isinstance(result, BaseException):
            log.warning(
                "slate entry failed for %s:%s — %s",
                league, game.event_id, type(result).__name__,
            )
            continue
        out.append(result)
    return out


# ─── Live picks ───────────────────────────────────────────────────────────────
# A game in progress where the live model reads the result differently from the
# posted price.
#
# The trap this is built around: a sportsbook feed does not necessarily reprice
# in play. If the posted moneyline is still the pre-game one while a team is
# three scores down, comparing a live model against it manufactures an enormous
# edge out of nothing but a stale number. So an edge is only ever claimed when
# the book has demonstrably moved since kickoff — measured against the frozen
# pre-game snapshot, which is the one record of what the price was before the
# game started.
#
# Where it has not moved, the model's live read is still shown. It is simply
# not dressed up as a disagreement with a market that is not participating.
LIVE_MIN_EDGE_PP = 6.0

# Whether the book is pricing the game being played is decided by comparing how
# far it has moved since kickoff against how far the *model* has moved. A book
# that is genuinely in-play tracks the game; one republishing its pre-game line
# barely moves at all while the model swings fifty points.
#
# A fixed "has it moved by N points" test is not enough — the vig and the
# rounding between a stored pre-game probability and a freshly derived one can
# clear a couple of points on their own, which is enough to call a completely
# stale line live and invent a fifty-point edge out of it.
LIVE_MARKET_FOLLOW_RATIO = 0.35

# Below this the model itself has barely moved, so there is nothing for the
# book to have followed and nothing worth claiming either way.
LIVE_MIN_MODEL_MOVE_PP = 5.0

# Live probabilities are recalculated from the score and clock. They are never
# snapshotted and never graded, so this carries no track record — unlike the
# pre-game record, which does. The UI has to say so.
LIVE_PICKS_GRADED = False


# ─── Who wins outright ───────────────────────────────────────────────────────

# Straight-up win probability bands, for wording only. A projection of 51% and
# one of 84% are both "the home team", and a reader should not have to work out
# from the number alone which of those is worth anything. The bands sit on the
# probability the model actually produced; they do not change it.
WINNER_BANDS = (
    (0.55, "toss-up"),
    (0.62, "lean"),
    (0.72, "clear"),
    (1.01, "strong"),
)


def _winner_band(prob: float) -> str:
    for ceiling, label in WINNER_BANDS:
        if prob < ceiling:
            return label
    return "strong"


def _winner_read(
    game,
    home_prob: float,
    *,
    model_home_prob: Optional[float] = None,
    live: bool = False,
) -> Optional[dict]:
    """
    Which team the model expects to win the game, regardless of the spread.

    This is deliberately a different question from the spread pick, and the two
    disagree all the time: a 9-point favourite the model makes 7 is still the
    team that wins outright, while the spread pick is the underdog. Naming only
    the cover leaves the plainest question on the board unanswered.

    Nothing here is a bet. It reports a probability, the price beside it where
    the book published one, and whether the market names the same side.

    Returns None for a game with no usable probability — a finished game is not
    given a "projected" winner, because the winner is a fact by then and
    dressing a result up as a forecast would be inventing a track record.
    """
    if home_prob is None:
        return None
    if getattr(game, "state", "") == "post":
        return None

    home = home_prob >= 0.5
    prob = home_prob if home else 1.0 - home_prob

    market_home = _no_vig_home_prob(game)
    implied_only = False
    if market_home is None and game.market_spread is not None:
        # No published moneyline, but a spread implies a winner well enough to
        # say whether the market agrees. Flagged, because it is our conversion
        # of their line and not a price they quoted.
        market_home = _spread_to_home_prob(game.market_spread, game.league)
        implied_only = True

    market_prob = None
    agrees = None
    if market_home is not None:
        market_prob = market_home if home else 1.0 - market_home
        agrees = (market_home >= 0.5) == home

    price = game.market_home_ml if home else game.market_away_ml
    raw = None
    if model_home_prob is not None:
        raw = model_home_prob if home else 1.0 - model_home_prob

    return {
        "side": "home" if home else "away",
        "team": game.home if home else game.away,
        "abbr": (game.home_abbr if home else game.away_abbr) or "",
        "opponent": game.away if home else game.home,
        "win_prob": round(prob, 4),
        # The raw model, before the market anchor. Present pre-game so the two
        # can be compared; a live read has no anchor to strip out.
        "model_prob": round(raw, 4) if raw is not None else None,
        "market_prob": round(market_prob, 4) if market_prob is not None else None,
        "market_prob_is_implied": implied_only,
        "price_american": int(price) if price is not None else None,
        "market_agrees": agrees,
        "band": _winner_band(prob),
        # A live number is recalculated from the score and clock. It is never
        # snapshotted and never graded, so it carries no track record and the
        # page has to be able to say which kind it is showing.
        "live": bool(live),
        "graded": not live,
    }


def _live_read(game, live_home_win: float, snapshot: Optional[dict]) -> Optional[dict]:
    """
    The model's live read on a game in progress, and whether the book is
    actually pricing against it.
    """
    market_home = _no_vig_home_prob(game)
    if market_home is None and game.market_spread is not None:
        market_home = _spread_to_home_prob(game.market_spread, game.league)
    if market_home is None:
        return None

    pregame_book = (snapshot or {}).get("book_home_prob")
    pregame_model = (snapshot or {}).get("model_home_prob")
    if pregame_book is None or pregame_model is None:
        # No frozen pre-game price to compare against, so whether the book has
        # repriced cannot be established. Unknown is not "yes".
        repriced = False
        model_move = market_move = None
    else:
        model_move = abs(live_home_win - float(pregame_model)) * 100.0
        market_move = abs(market_home - float(pregame_book)) * 100.0
        repriced = (
            model_move >= LIVE_MIN_MODEL_MOVE_PP
            and market_move >= LIVE_MARKET_FOLLOW_RATIO * model_move
        )

    model_side_home = live_home_win >= 0.5
    model_prob = live_home_win if model_side_home else 1.0 - live_home_win
    market_prob = market_home if model_side_home else 1.0 - market_home
    edge_pp = (model_prob - market_prob) * 100.0

    return {
        "team": game.home_abbr if model_side_home else game.away_abbr,
        "side": "home" if model_side_home else "away",
        "model_prob": round(model_prob, 4),
        "market_prob": round(market_prob, 4),
        "edge_pp": round(edge_pp, 1),
        # The two facts that decide whether this is a pick or just a reading.
        "market_repriced": repriced,
        "actionable": bool(repriced and edge_pp >= LIVE_MIN_EDGE_PP),
        # Shown so the claim can be checked rather than taken on trust.
        "model_move_pp": None if model_move is None else round(model_move, 1),
        "market_move_pp": None if market_move is None else round(market_move, 1),
        "note": (
            ""
            if repriced
            else "The posted price has barely moved since kickoff while the game "
                 "has, so this is the model's read rather than an edge against a "
                 "live market."
        ),
        # Said here so the UI cannot quietly imply otherwise: in-game readings
        # are not snapshotted and not graded, and are no part of the record.
        "graded": LIVE_PICKS_GRADED,
    }


# ─── Upset detection ──────────────────────────────────────────────────────────
# A game where the model's own read disagrees with the market about who wins.
#
# Detection deliberately uses the RAW model probability, not the
# market-anchored one: anchoring exists to stop the headline number being
# overconfident, and a number already pulled halfway to the market cannot be
# used to measure disagreement with it.
#
# The threshold is fitted, not chosen. Over 799 completed games (2023-25),
# market underdogs won 31.8% of the time. Flagging every disagreement means
# calling an upset in 22% of games; requiring the model to give the underdog
# at least this much cuts that to about one game in ten, and those underdogs
# won 47%:
#
#     min prob   flagged   share of games   underdog won
#       0.50       173          21.7%           43.9%
#       0.55       103          12.9%           45.6%
#       0.58        83          10.4%           47.0%   <- adopted
#       0.60        60           7.5%           50.0%
#
# Lower and the board cries upset constantly, which is worth nothing to a
# reader. 47% against a 31.8% base rate is a real signal; it is a base rate
# across many games and must never be shown as the chance for one of them.
UPSET_MIN_DOG_PROB = 0.58

# Measured hit rate of flagged upsets, for labelling only. It is the record of
# the rule, not a projection for any single game, and the UI must say which.
UPSET_HISTORICAL_HIT_RATE = 0.47
UPSET_BASE_RATE = 0.318


def _upset_read(game, home_win_raw: float) -> Optional[dict]:
    """
    Whether the model disagrees with the market about the winner, and by enough
    to be worth saying. None when the market posts no line, when the two agree,
    or when the disagreement is a coin flip.
    """
    market_home_prob = _no_vig_home_prob(game)
    if market_home_prob is None and game.market_spread is not None:
        market_home_prob = _spread_to_home_prob(game.market_spread, game.league)
    if market_home_prob is None:
        return None
    # A pick'em has no underdog to be wrong about.
    if abs(market_home_prob - 0.5) < 0.02:
        return None

    market_likes_home = market_home_prob > 0.5
    model_likes_home = home_win_raw > 0.5
    if market_likes_home == model_likes_home:
        return None

    dog_prob = (1.0 - home_win_raw) if market_likes_home else home_win_raw
    if dog_prob < UPSET_MIN_DOG_PROB:
        return None

    return {
        "side": "away" if market_likes_home else "home",
        "team": game.away_abbr if market_likes_home else game.home_abbr,
        # The model's own read on this game, before market anchoring.
        "model_prob": round(dog_prob, 4),
        "market_prob": round(
            (1.0 - market_home_prob) if market_likes_home else market_home_prob, 4),
        # Labelled separately on purpose: a record across many games is not a
        # probability for this one.
        "rule_hit_rate": UPSET_HISTORICAL_HIT_RATE,
        "rule_base_rate": UPSET_BASE_RATE,
    }


# How far to shrink the model's headline win probability toward the no-vig
# market. Raw rating models are systematically over-confident; the closing line
# is the sharpest public estimator, so a modest anchor de-biases the number the
# user actually reads. The RAW model is still used for edge detection and the
# track record, so this never manufactures or erases an edge.
MARKET_ANCHOR_WEIGHT = 0.50

# College football has ~135 teams and weak per-team priors, so the market line
# is a far sharper estimate than our ratings — anchor harder to it. NFL priors
# are strong, so we trust the model more there.
_MARKET_ANCHOR_BY_LEAGUE = {"ncaaf": 0.72}

# How far the projected *score* is pulled toward the market-implied score
# (derived from the spread + total). The market total is the sharpest public
# estimate of the scoring environment, so we lean on it — most for college.
_SCORE_ANCHOR_BY_LEAGUE = {"ncaaf": 0.65, "nfl": 0.45, "cfl": 0.45, "mlb": 0.40}


def _spread_to_home_prob(spread: float, league: str) -> float:
    """Home win probability implied by a market spread (home-based, e.g. -6.5).

    Expected home margin is −spread; run it through the league's margin
    distribution. Lets us anchor to the line even when no moneyline is quoted.
    """
    sigma = GRIDIRON_PARAMS.get(league, GRIDIRON_PARAMS["nfl"])["margin_sigma"]
    return win_probability(-spread, sigma)


def _clock_seconds(clock: str) -> float:
    """Seconds left in the current period from a 'MM:SS' game clock."""
    try:
        mm, ss = clock.split(":")
        return int(mm) * 60 + int(ss)
    except (ValueError, AttributeError):
        return 0.0


def _market_implied_score(g: LiveGame) -> Optional[tuple[float, float]]:
    """(home_pts, away_pts) implied by the market spread + total, or None."""
    if g.market_spread is None or g.market_over_under is None:
        return None
    margin = -g.market_spread            # home favored by −spread
    total = g.market_over_under
    return (total + margin) / 2.0, (total - margin) / 2.0

# Raw rating models are systematically over-confident, so hunting for edges
# straight off the raw probability makes the model disagree with the market on
# *every* game — it "always fades the crowd." Before comparing to a market
# price we shrink the raw prob toward a 50/50 coin flip: marginal leans collapse
# into agreement with the book/crowd, and only a genuinely strong disagreement
# still clears the A/B edge bar and gets flagged. This is the share of the raw
# deviation from 50% we keep when detecting edges (headline prob + the Brier
# ledger keep the un-shrunk model).
EDGE_CONFIDENCE_SHRINK = 0.72


def _debias(p: float) -> float:
    """Shrink an over-confident model prob toward 50% for edge detection."""
    return 0.5 + EDGE_CONFIDENCE_SHRINK * (p - 0.5)


def _no_vig_home_prob(g: LiveGame) -> Optional[float]:
    """No-vig implied home win probability from the live moneylines, or None."""
    if not (g.market_home_ml and g.market_away_ml):
        return None
    try:
        ih = 1.0 / american_to_decimal(g.market_home_ml)
        ia = 1.0 / american_to_decimal(g.market_away_ml)
    except ValueError:
        return None
    return ih / (ih + ia)


# ─── Structured market comparison (Game Center data contract) ────────────────

# Edge grades, surfaced with the scale so the UI can explain them rather than
# showing an unexplained letter.
GRADE_SCALE = [
    {"grade": "A", "min_edge_pp": 6.0, "label": "Strong"},
    {"grade": "B", "min_edge_pp": 3.5, "label": "Solid"},
    {"grade": "C", "min_edge_pp": 1.5, "label": "Slight"},
    {"grade": "-", "min_edge_pp": 0.0, "label": "No edge"},
]

# ESPN publishes a spread/total line but no price for it, so we price those at
# the standard -110 and say so; the moneyline carries real quoted prices.
ASSUMED_PRICE = -110


def _american_from_prob(p: float) -> Optional[int]:
    """Fair American price for a probability (the model's break-even number)."""
    if p is None or p <= 0.0 or p >= 1.0:
        return None
    dec = 1.0 / p
    return _american_from_decimal(dec)


def _selection(
    *, label: str, side: str, model_prob: float, model_prob_raw: float,
    book_prob: Optional[float], price_american: Optional[float],
    crowd_prob: Optional[float] = None,
) -> dict:
    """One side of a market: model vs no-vig book vs crowd, priced."""
    price = price_american if price_american is not None else ASSUMED_PRICE
    try:
        dec = american_to_decimal(price)
    except ValueError:
        dec = None
    ev = (model_prob * (dec - 1.0) - (1.0 - model_prob)) if dec else None
    edge_pp = (model_prob - book_prob) * 100.0 if book_prob is not None else None
    # The win rate this price needs just to break even. Stated separately from
    # the model's probability on purpose: "56.8% to win, 52.4% to break even"
    # is a claim a reader can check, where one blended confidence number is
    # not. It is a property of the price alone, and includes the vig.
    break_even = (1.0 / dec) if dec else None
    return {
        "label": label,
        "side": side,
        "model_prob": round(model_prob, 4),
        "model_prob_raw": round(model_prob_raw, 4),
        "break_even_prob": round(break_even, 4) if break_even is not None else None,
        "book_prob": round(book_prob, 4) if book_prob is not None else None,
        "crowd_prob": round(crowd_prob, 4) if crowd_prob is not None else None,
        "price_american": int(price),
        "price_decimal": round(dec, 3) if dec else None,
        "fair_price_american": _american_from_prob(model_prob),
        "edge_pp": round(edge_pp, 1) if edge_pp is not None else None,
        "ev_per_unit": round(ev, 4) if ev is not None else None,
        "grade": edge_rating(edge_pp) if edge_pp is not None else "-",
    }


# ─── Fair line vs the market ─────────────────────────────────────────────────

def _fmt_line(abbr: str, line: float) -> str:
    """A spread as a bettor reads it: "BUF -4.8", never "margin +4.8"."""
    return f"{abbr} {line:+.1f}"


# ─── How much of the model's own line to publish ─────────────────────────────
#
# Measured, not chosen. A walk-forward backtest over 750 completed NFL games
# (2022-2026, priors built only from weeks already played, no market line fed
# in) put the raw model against the closing line:
#
#     spread RMSE     model 12.69   market 12.08
#     total  RMSE     model 13.48   market 13.03
#     Brier           model 0.2176  market 0.2062
#
# The model is worse on all three. Sweeping the blend w*model + (1-w)*market
# for the spread, the best weight on the model is 0.1, and it beats the market
# alone by 0.003 RMSE — which on 750 games is nothing. And where the raw model
# disagreed with the line by a point or more, its side covered 49.6-51.8%
# depending on the threshold, never reaching the 52.4% a -110 price needs.
#
# So the honest reading is that StatEdge has no demonstrated edge on NFL game
# lines, and a fair line published from the raw model was publishing the worst
# of the three estimators as though it were the best. The blend below is what
# the measurement supports. It collapses most "edges" to under a point, which
# is the correct outcome rather than a disappointing one: an empty Best Edges
# page is right when there is nothing there.
#
# Reproduce with `python -m tools.backtest spread`.
MODEL_WEIGHT_BY_LEAGUE = {
    "nfl": 0.10,
    # College football is not measured here at all — nflverse is NFL-only and
    # CFBD_API_KEY is unset, so there is no history to backtest against. The
    # previous weight stands rather than importing a number measured on a
    # different, far more efficient market. It is reported as unvalidated so
    # nothing downstream can present it as though it had been checked.
    "ncaaf": 0.50,
}
MODEL_WEIGHT_DEFAULT = 0.25

VALIDATED_LEAGUES = frozenset({"nfl"})


def _model_weight(league: str) -> float:
    return MODEL_WEIGHT_BY_LEAGUE.get(league, MODEL_WEIGHT_DEFAULT)


def _league_record(league: str) -> dict:
    """This league's graded record, phrased for the page.

    Deliberately spells out the spread and total records separately and quotes
    closing line value beside them. A combined "win rate" over moneyline picks
    reads far better than the betting markets do — favourites win most college
    games — and an average is not a claim that the next pick is a good one.
    """
    try:
        perf = ledger.performance().get("by_league", {}).get(league) or {}
    except Exception:
        perf = {}
    graded = int(perf.get("graded") or 0)
    if not graded:
        return {"graded": 0, "summary": ""}

    parts: list[str] = []
    ats = perf.get("ats") or {}
    if ats.get("graded"):
        rate = ats.get("win_rate")
        parts.append(
            f"against the spread {ats.get('wins', 0)}–{ats.get('losses', 0)}"
            + (f" ({rate * 100:.1f}%)" if rate is not None else "")
        )
    totals = perf.get("totals") or {}
    if totals.get("graded"):
        rate = totals.get("win_rate")
        parts.append(
            f"on totals {totals.get('wins', 0)}–{totals.get('losses', 0)}"
            + (f" ({rate * 100:.1f}%)" if rate is not None else "")
        )
    tracked = int(perf.get("clv_tracked") or 0)
    if tracked:
        beat = int(perf.get("clv_beat_close") or 0)
        avg = perf.get("avg_clv_points")
        parts.append(
            f"and better than the closing line on {beat} of {tracked} picks"
            + (f", {avg:+.2f} points on average" if avg is not None else "")
        )
    return {"graded": graded, "summary": ", ".join(parts)}


def _validation_note(league: str) -> dict:
    """What is actually known about this league's accuracy, for the page.

    This used to be two fixed paragraphs: a backtest figure for the NFL, and
    "not backtested … unknown rather than good or bad" for everything else.
    The second has stopped being true — a full college season has now been
    graded in the ledger — and a page that keeps saying a league is unmeasured
    while holding hundreds of its graded results is making a false claim about
    its own evidence. So the graded record is read and reported, and the fixed
    text only covers what the ledger cannot answer.
    """
    measured = _league_record(league)
    graded = measured.get("graded", 0)

    if league == "nfl":
        note = (
            "Backtested over 750 NFL games: the model alone is less accurate "
            "than the closing line (spread RMSE 12.69 against 12.08), so the "
            "line below is mostly the market's, and an edge is only claimed "
            "where the two disagree enough to clear the noise."
        )
        if graded:
            note += (
                f" This season adds {graded} graded NFL games, and they agree: "
                f"{measured['summary']}."
            )
        return {
            "measured": True,
            "games": 750 + graded,
            "beats_market": False,
            "note": note,
        }

    if not graded:
        return {
            "measured": False,
            "games": 0,
            "beats_market": None,
            "note": (
                "Not backtested. There is no historical college line and "
                "result set available here, so this league's accuracy against "
                "the market is unknown rather than good or bad."
            ),
        }

    return {
        "measured": True,
        "games": graded,
        # Accuracy against the market is a different question from accuracy,
        # and the ledger answers only the second: the market's own win
        # probability was never recorded for these games, so there is nothing
        # to score it against. Left as None rather than inferred from a record
        # that would not support it either way.
        "beats_market": None,
        "note": (
            f"Graded on {graded} college games this season: "
            f"{measured['summary']}. There is no stored college closing "
            "price to score the market against, so whether this beats the "
            "market is still unmeasured — the figures above are accuracy, "
            "not an edge over a book."
        ),
    }


def _spread_read(g: LiveGame, pred, home: str, away: str, league: str = "nfl") -> Optional[dict]:
    """
    StatEdge's fair spread beside the market's, and the gap between them.

    Conventions matter here and they differ by one sign. The model produces a
    margin — positive means the home team is expected to win by that much. A
    sportsbook quotes a line — negative means the home team is laying points.
    So the fair line is the negated margin, and mixing the two up would invert
    every recommendation on the board.

    `edge_points` is signed on the home side: positive means the market is
    offering more points on the home team than the model thinks it should, so
    the value is on the home team. Negative puts it on the away team.
    """
    model_line = -pred.predicted_spread          # the model, in book convention
    market = g.market_spread
    weight = _model_weight(league)
    # Where there is a line to blend with, the published fair line is the
    # measured-best combination. With none, the model's own number is all
    # there is and stands alone.
    fair = round(
        weight * model_line + (1.0 - weight) * market if market is not None
        else model_line,
        1,
    )
    home_abbr = g.home_abbr or home
    away_abbr = g.away_abbr or away

    out = {
        "fair": fair,
        "fair_label": _fmt_line(home_abbr if fair < 0 else away_abbr, -abs(fair)),
        "market": market,
        "market_label": (
            _fmt_line(home_abbr if market < 0 else away_abbr, -abs(market))
            if market is not None else ""
        ),
        "edge_points": None,
        "side": None,
        "side_abbr": "",
        "points": None,
        # The raw model, kept beside the published line so the blend is
        # visible rather than hidden inside one number.
        "model_line": round(model_line, 1),
        "model_weight": weight,
    }
    if market is None:
        return out

    edge = round(market - fair, 1)
    out["edge_points"] = edge
    # A gap of nothing is not an edge on either side, and forcing one would be
    # inventing a lean the model does not have.
    if edge:
        out["side"] = "home" if edge > 0 else "away"
        out["side_abbr"] = home_abbr if edge > 0 else away_abbr
        out["points"] = abs(edge)
    return out


def _total_read(g: LiveGame, pred, league: str = "nfl") -> Optional[dict]:
    """
    The same comparison for the total, where the sign is the plain one: a fair
    total above the market's means the over, below means the under.

    Blended on the same measured basis as the spread — the backtest put the
    model's total at RMSE 13.48 against the market's 13.03, so publishing the
    model's number raw would again be publishing the worse estimator.
    """
    market = g.market_over_under
    weight = _model_weight(league)
    fair = round(
        weight * pred.total_points_estimate + (1.0 - weight) * market
        if market is not None else pred.total_points_estimate,
        1,
    )
    out = {
        "fair": fair, "market": market,
        "edge_points": None, "side": None, "points": None,
        "model_total": round(pred.total_points_estimate, 1),
        "model_weight": weight,
    }
    if market is None:
        return out
    edge = round(fair - market, 1)
    out["edge_points"] = edge
    if edge:
        out["side"] = "over" if edge > 0 else "under"
        out["points"] = abs(edge)
    return out


# ─── Model confidence, which is not a probability ────────────────────────────

# Which inputs the model had for this game. This is deliberately NOT derived
# from the probability: "high confidence" must never be read as "high chance of
# winning", which is the single most misleading thing a page like this can do.
# It answers a different question — how much of what the model wants to look at
# was actually available for this fixture.
CONFIDENCE_LEVELS = ((0.8, "high"), (0.5, "medium"), (0.0, "low"))


def _confidence_level(share: float) -> str:
    for floor, label in CONFIDENCE_LEVELS:
        if share >= floor:
            return label
    return "low"


def _data_confidence(league: str, g: LiveGame, pred, home: str, away: str) -> dict:
    """
    How well covered this game's inputs are, input by input, named.

    A reader can audit this: every line says what was wanted, whether it was
    there, and where it came from. A missing college prior is reported as
    missing rather than quietly treated as neutral.
    """
    home_prior = priors.prior_elo(league, home, _TEAM_GETTERS[league](home).elo)[1]
    away_prior = priors.prior_elo(league, away, _TEAM_GETTERS[league](away).elo)[1]
    quoted = g.market_home_ml is not None and g.market_away_ml is not None
    anchored = quoted or g.market_spread is not None
    conditions = [c for c in (pred.conditions or [])]

    inputs = [
        {
            "name": "Team ratings from play-by-play",
            "present": home_prior != "static" and away_prior != "static",
            "note": (
                f"{home_prior} / {away_prior}"
                if home_prior != "static" or away_prior != "static"
                else "static ratings only — no feed data for either team"
            ),
        },
        {
            "name": "Quoted moneyline prices",
            "present": quoted,
            "note": (g.market_provider or "book") if quoted
                    else "no published moneyline; spread priced at the standard -110",
        },
        {
            "name": "Market line to anchor to",
            "present": anchored,
            "note": "spread and/or moneyline" if anchored else "no line published yet",
        },
        {
            "name": "Conditions and availability",
            "present": bool(conditions),
            "note": (
                ", ".join(c.label for c in conditions[:3]) if conditions
                else "nothing applied"
                if league == "nfl"
                else "not modelled for college football"
            ),
        },
    ]
    present = sum(1 for i in inputs if i["present"])
    share = present / len(inputs)
    return {
        "level": _confidence_level(share),
        "inputs_present": present,
        "inputs_total": len(inputs),
        "inputs": inputs,
        # Said in the payload so no surface has to remember to add the caveat.
        "means": (
            "How much of the model's input was available for this game. "
            "Not the chance a bet wins."
        ),
    }


# ─── Why StatEdge likes it ───────────────────────────────────────────────────

# Below this, a spread disagreement is noise rather than an edge. Half a point
# on a football spread is inside the rounding the books themselves work in.
EDGE_MIN_POINTS = 1.0


def _line_state(opening: Optional[float], current: Optional[dict]) -> dict:
    """
    What the market has done since we first priced the game, and whether the
    edge survived it.

    This is the question a bettor actually has by Sunday morning: the model
    said one thing on Thursday, the line has moved since, and is there still
    anything in it. "Still value" and "edge gone" are both useful answers; an
    unlabelled pair of numbers is not.
    """
    now = (current or {}).get("market")
    edge = (current or {}).get("edge_points")
    out = {
        "opening": opening,
        "current": now,
        "moved_points": (
            round(now - opening, 1)
            if opening is not None and now is not None else None
        ),
        "state": "unknown",
        "note": "",
    }
    if edge is None:
        out["note"] = "No line published, so there is nothing to compare."
        return out
    if abs(edge) >= EDGE_MIN_POINTS:
        out["state"] = "value"
        out["note"] = (
            f"StatEdge still has {abs(edge):.1f} "
            f"{'point' if abs(edge) == 1 else 'points'} on "
            f"{(current or {}).get('side_abbr') or 'this side'}."
        )
    else:
        out["state"] = "gone"
        out["note"] = (
            "The market has caught up — the gap is inside the half-point of "
            "noise a spread is quoted in, so no edge is claimed."
        )
    return out


def _why_read(
    league: str, g: LiveGame, pred, home: str, away: str,
    value: dict, snapshot: Optional[dict],
) -> dict:
    """
    The reasons behind the number, drawn only from inputs the model used.

    Every entry here is something the model actually read. Nothing is written
    because it sounds like analysis: where an input is missing — college teams
    with no play-by-play feed, a game with no published line — that is said as
    an absence, because an invented reason is worse than a short list. The
    point of the section is to stop the model being a black box, and a
    plausible-sounding fabrication would defeat it entirely.
    """
    reasons: list[dict] = []

    # ── Ratings, with the league rank the feed implies ──
    home_rank = priors.team_rank(league, home)
    away_rank = priors.team_rank(league, away)
    if home_rank or away_rank:
        for code, abbr, rank in (
            (home, g.home_abbr or home, home_rank),
            (away, g.away_abbr or away, away_rank),
        ):
            if not rank:
                continue
            reasons.append({
                "label": f"{abbr} rated {_ordinal(rank['rank'])} of {rank['of']}",
                "detail": (
                    f"{rank['points']:+.1f} points per game against an average "
                    f"team over {rank['games']} games ({rank['source']})"
                ),
                "impact_points": None,
                "source": "ratings",
            })
    else:
        reasons.append({
            "label": "No play-by-play ratings for either team",
            "detail": (
                "Running on base ratings alone. College priors need "
                "CFBD_API_KEY, which is not set."
                if league == "ncaaf"
                else "The ratings feed has not loaded for this matchup."
            ),
            "impact_points": None,
            "source": "missing",
        })

    # ── Conditions, each with the points it actually moved ──
    for c in pred.conditions or []:
        delta = round(c.home_pts_delta - c.away_pts_delta, 1)
        reasons.append({
            "label": c.label,
            "detail": c.detail,
            # Signed on the home team, so a reader can see which way it pushed
            # and by how much, rather than being told an injury "matters".
            "impact_points": delta or None,
            "source": c.source,
        })

    # ── What the market did, and whether the edge survived it ──
    spread = value.get("spread") or {}
    line = _line_state((snapshot or {}).get("opening_spread"), spread)
    if line["moved_points"]:
        reasons.append({
            "label": (
                f"Market moved {line['opening']:+.1f} → {line['current']:+.1f}"
            ),
            "detail": line["note"],
            "impact_points": None,
            "source": "line",
        })

    # ── The anchor, said out loud: the headline number is not the raw model ──
    if spread.get("market") is not None:
        weight = _MARKET_ANCHOR_BY_LEAGUE.get(league, MARKET_ANCHOR_WEIGHT)
        reasons.append({
            "label": f"Shrunk {weight:.0%} toward the market price",
            "detail": (
                "The published line is the sharpest single estimate available, "
                "so the headline probability is pulled toward it rather than "
                "being the raw model's own."
            ),
            "impact_points": None,
            "source": "anchor",
        })

    return {
        "fair_label": spread.get("fair_label") or "",
        "side": spread.get("side"),
        "side_abbr": spread.get("side_abbr") or "",
        "points": spread.get("points"),
        "line": line,
        "reasons": reasons,
        # Said in the payload so no surface has to remember the caveat: this is
        # a list of inputs, not a causal story about the game.
        "basis": (
            "Every line here is an input the model read. Where an input was "
            "missing it is listed as missing rather than left out."
        ),
    }


_ORDINAL_SUFFIX = {1: "st", 2: "nd", 3: "rd"}


def _ordinal(n: int) -> str:
    """3 → "3rd". The teens are the exception that catches everyone."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{_ORDINAL_SUFFIX.get(n % 10, 'th')}"


def _build_markets(league: str, g: LiveGame, pred, home: str, away: str, pm: Optional[dict]) -> list[dict]:
    """Moneyline / Spread / Total, each comparing model, book and crowd.

    Probabilities are the de-biased model numbers the edges are actually taken
    on; the raw model number rides along for transparency.
    """
    markets: list[dict] = []
    source = g.market_provider or "ESPN"

    # ── Moneyline: real quoted prices, vig removed across the two sides ──
    if g.market_home_ml is not None and g.market_away_ml is not None:
        bh = _no_vig_home_prob(g)
        markets.append({
            "key": "moneyline",
            "label": "Moneyline",
            "question": "Who wins the game outright?",
            "probability_kind": "win",
            "line": None,
            "source": source,
            "assumed_price": False,
            "selections": [
                _selection(label=f"{g.away_abbr or away} ML", side="away",
                           model_prob=_debias(pred.away_win_prob), model_prob_raw=pred.away_win_prob,
                           book_prob=(1 - bh) if bh is not None else None,
                           price_american=g.market_away_ml,
                           crowd_prob=pm["away_prob"] if pm else None),
                _selection(label=f"{g.home_abbr or home} ML", side="home",
                           model_prob=_debias(pred.home_win_prob), model_prob_raw=pred.home_win_prob,
                           book_prob=bh, price_american=g.market_home_ml,
                           crowd_prob=pm["home_prob"] if pm else None),
            ],
        })

    # ── Spread: line published, price assumed at -110 (no-vig = 50/50) ──
    if g.market_spread is not None:
        sp = g.market_spread
        markets.append({
            "key": "spread",
            "label": "Spread",
            "question": "Who covers the point spread?",
            "probability_kind": "cover",
            "line": sp,
            "source": source,
            "assumed_price": True,
            "selections": [
                _selection(label=f"{g.away_abbr or away} {-sp:+.1f}", side="away",
                           model_prob=_debias(pred.away_cover_prob), model_prob_raw=pred.away_cover_prob,
                           book_prob=0.5, price_american=ASSUMED_PRICE),
                _selection(label=f"{g.home_abbr or home} {sp:+.1f}", side="home",
                           model_prob=_debias(pred.home_cover_prob), model_prob_raw=pred.home_cover_prob,
                           book_prob=0.5, price_american=ASSUMED_PRICE),
            ],
        })

    # ── Total: same, over/under the published number ──
    if g.market_over_under is not None:
        ou = g.market_over_under
        markets.append({
            "key": "total",
            "label": "Total",
            "question": f"Do both teams combine for more or fewer than {ou} points?",
            "probability_kind": "total",
            "line": ou,
            "source": source,
            "assumed_price": True,
            "selections": [
                _selection(label=f"Over {ou}", side="over",
                           model_prob=_debias(pred.over_prob), model_prob_raw=pred.over_prob,
                           book_prob=0.5, price_american=ASSUMED_PRICE),
                _selection(label=f"Under {ou}", side="under",
                           model_prob=_debias(pred.under_prob), model_prob_raw=pred.under_prob,
                           book_prob=0.5, price_american=ASSUMED_PRICE),
            ],
        })
    return markets


def _best_selection(markets: list[dict]) -> Optional[dict]:
    """The single strongest positive edge across every market, or None."""
    best = None
    for m in markets:
        for sel in m["selections"]:
            if sel["edge_pp"] is None or sel["edge_pp"] <= 0:
                continue
            if best is None or sel["edge_pp"] > best["edge_pp"]:
                best = {**sel, "market_key": m["key"], "market_label": m["label"],
                        "line": m["line"], "source": m["source"],
                        "assumed_price": m["assumed_price"],
                        "probability_kind": m["probability_kind"]}
    return best


async def _slate_entry(
    league: str, g: LiveGame, poly_markets, *,
    snapshot: bool = False, opening: Optional[dict] = None,
) -> dict:
    """Model + live-market comparison for one scoreboard game.

    Pure by default: reading a page never writes a prediction. The scheduled
    server-side job passes ``snapshot=True`` to freeze pre-game picks into the
    ledger, so the track record does not depend on someone loading a page.
    """
    entry: dict = {
        "game": g.__dict__,
        "mapped": False,
        "model": None,
        "edges": [],
        "markets": [],
        "best_edge": None,
        "polymarket": match_game(poly_markets, g.home, g.away),
    }
    home = _map_code(league, g.home_abbr)
    away = _map_code(league, g.away_abbr)
    if not (home and away and home != away):
        return entry
    try:
        req = NFLPredictRequest(
            home=home, away=away,
            spread_line=g.market_spread,
            total_line=g.market_over_under,
            neutral_site=bool(getattr(g, "neutral_site", False)),
            venue_id=getattr(g, "venue_id", "") or "",
            venue_name=getattr(g, "venue_name", "") or "",
            venue_indoor=bool(getattr(g, "venue_indoor", False)),
            kickoff=g.kickoff or "",
        )
        pred = await _predict_gridiron(req, league)
        entry["mapped"] = True

        # Market-anchored calibration: shrink the headline win prob toward the
        # sharpest public estimate. Prefer the no-vig moneyline; fall back to the
        # win prob implied by the spread; fall back to the raw model.
        book_home = _no_vig_home_prob(g)
        anchor_home = book_home
        if anchor_home is None and g.market_spread is not None:
            anchor_home = _spread_to_home_prob(g.market_spread, league)
        if anchor_home is not None:
            w = _MARKET_ANCHOR_BY_LEAGUE.get(league, MARKET_ANCHOR_WEIGHT)
            cal_home = w * anchor_home + (1 - w) * pred.home_win_prob
        else:
            cal_home = pred.home_win_prob

        # Projected score: blend the model's expected points toward the score
        # implied by the market spread + total (the sharpest scoring estimate).
        implied = _market_implied_score(g)
        if implied is not None:
            sw = _SCORE_ANCHOR_BY_LEAGUE.get(league, 0.5)
            proj_home = sw * implied[0] + (1 - sw) * pred.home_expected_pts
            proj_away = sw * implied[1] + (1 - sw) * pred.away_expected_pts
        else:
            proj_home, proj_away = pred.home_expected_pts, pred.away_expected_pts

        entry["model"] = {
            "home_win_prob": pred.home_win_prob,
            "away_win_prob": pred.away_win_prob,
            "calibrated_home_win": cal_home,
            "calibrated_away_win": 1.0 - cal_home,
            "market_anchored": anchor_home is not None,
            "home_expected": pred.home_expected_pts,
            "away_expected": pred.away_expected_pts,
            "proj_home_score": round(proj_home, 1),
            "proj_away_score": round(proj_away, 1),
            "total_estimate": pred.total_points_estimate,
            "over_prob": pred.over_prob,
            "under_prob": pred.under_prob,
            "home_cover_prob": pred.home_cover_prob,
            "total_line": pred.total_line,
            "conditions": [c.model_dump() for c in pred.conditions],
            # The forecast itself, not only the adjustments it produced. These
            # are different things and the board was carrying the second
            # without the first: calm, mild weather makes no adjustment, so a
            # game that had been checked and a game that had never been looked
            # at both arrived as an empty list. A reader asking "what is it
            # doing at kickoff" could not be answered, and neither could the
            # question of whether the feed was working at all.
            "weather": (pred.weather.model_dump() if pred.weather else None),
            "live": False,
            # Present only when the model actually disagrees with the market
            # about the winner, by more than a coin flip.
            "upset": _upset_read(g, pred.home_win_prob),
            # The plainest question on the board, and a different one from the
            # spread: who wins the game. Anchored to the market like the rest
            # of the headline numbers, with the raw model kept beside it.
            "winner": _winner_read(g, cal_home, model_home_prob=pred.home_win_prob),
        }

        # ── Live in-game update: revise win prob + projected score from the
        #    current score, clock, and possession as events unfold ──
        if g.state == "in" and g.home_score is not None and g.away_score is not None:
            tot = pred.home_expected_pts + pred.away_expected_pts
            share = pred.home_expected_pts / tot if tot > 0 else 0.5
            has_ball = bool(g.possession_abbr)
            live = live_projection(
                league=league,
                home_score=g.home_score, away_score=g.away_score,
                period=g.period, clock_seconds=_clock_seconds(g.clock),
                pregame_margin=pred.predicted_spread,
                total_estimate=pred.total_points_estimate,
                home_share=share,
                # None, not False, when nobody has the ball. False means "the
                # away team has it", and between plays or at a break the feed
                # publishes no possession — crediting the drive to the away
                # side there would move the projection the wrong way.
                possession_home=(
                    (g.possession_abbr == g.home_abbr) if has_ball else None
                ),
                # Field position makes the projection predictive rather than
                # reactive. Absent from the feed, live_projection falls back to
                # the scoreboard-only model on its own.
                yard_line=g.yard_line,
                down=g.down,
                distance=g.distance,
            )
            entry["model"].update({
                "live": True,
                "live_home_win": live["home_win"],
                "live_away_win": live["away_win"],
                # Who wins from here, given the score and the clock. This
                # replaces the pre-game call rather than sitting beside it:
                # once a game is under way the kickoff projection is not the
                # answer to "who wins" any more.
                "winner": _winner_read(g, live["home_win"], live=True),
                "live_proj_home": live["proj_home"],
                "live_proj_away": live["proj_away"],
                "time_remaining_pct": live["time_remaining_pct"],
                "drive_value": live["drive_value"],
                "drive_note": live["drive_note"],
                "state_aware": live["state_aware"],
                "red_zone": live["red_zone"],
                "goal_to_go": live["goal_to_go"],
                # Only meaningful for a game in progress, and only an edge when
                # the book has actually repriced since kickoff.
                "live_read": _live_read(
                    g, live["home_win"],
                    ledger.get_snapshot(f"{league}:{g.event_id}"),
                ),
            })
            # A Stat Edge line in the game's chat, but only when the move
            # earns one — chat_events decides, and mostly decides not to.
            chat_events.consider(
                league=league, event_id=str(g.event_id),
                home_abbr=g.home_abbr, away_abbr=g.away_abbr,
                home_win=live["home_win"],
                home_score=g.home_score, away_score=g.away_score,
                drive_note=live["drive_note"],
            )
            # Recording every reading is what makes a probability timeline
            # possible later, and it happens server-side so the history is not
            # lost when someone reloads the page.
            win_history.record(
                league=league, event_id=str(g.event_id),
                home_win=live["home_win"],
                home_score=g.home_score, away_score=g.away_score,
                period=g.period, clock=g.clock or "",
                possession=g.possession_abbr or "",
                note=live["drive_note"],
            )

        # ── Model vs the live market ──
        edges: list[BetEdge] = []
        if g.market_home_ml and g.market_away_ml:
            edges += evaluate_market(
                "Moneyline (live)",
                [
                    (f"{home} ML", _debias(pred.home_win_prob), g.market_home_ml),
                    (f"{away} ML", _debias(pred.away_win_prob), g.market_away_ml),
                ],
                odds_format="american",
            )
        if g.market_over_under is not None:
            # Standard -110 pricing assumed when the feed has no prices
            edges += evaluate_market(
                f"Total {g.market_over_under} (−110 assumed)",
                [
                    (f"Over {g.market_over_under}", _debias(pred.over_prob), -110),
                    (f"Under {g.market_over_under}", _debias(pred.under_prob), -110),
                ],
                odds_format="american",
            )
        if g.market_spread is not None:
            edges += evaluate_market(
                f"Spread {g.market_spread:+.1f} (−110 assumed)",
                [
                    (f"{home} {g.market_spread:+.1f}", _debias(pred.home_cover_prob), -110),
                    (f"{away} {-g.market_spread:+.1f}", _debias(pred.away_cover_prob), -110),
                ],
                odds_format="american",
            )
        pm = entry["polymarket"]
        if pm:
            # Crowd prices are probabilities; 1/p = crowd decimal odds
            edges += evaluate_market(
                "Polymarket crowd",
                [
                    (f"{home} vs crowd", _debias(pred.home_win_prob),
                     max(1.01, 1.0 / max(pm["home_prob"], 1e-6))),
                    (f"{away} vs crowd", _debias(pred.away_win_prob),
                     max(1.01, 1.0 / max(pm["away_prob"], 1e-6))),
                ],
                odds_format="decimal",
            )
        edges.sort(key=lambda e: -e.edge_pp)
        entry["edges"] = [_edges_out([e])[0].model_dump() for e in edges]

        # Structured per-market comparison (model vs no-vig book vs crowd),
        # which is what the Game Center renders.
        entry["markets"] = _build_markets(league, g, pred, home, away, pm)
        entry["best_edge"] = _best_selection(entry["markets"])

        # The headline comparison: what StatEdge thinks the line should be,
        # what the market is offering, and the gap. This is the thing a reader
        # opens the page for, and it was only ever available by inference from
        # a probability before.
        spread_read = _spread_read(g, pred, home, away, league)
        entry["value"] = {
            "spread": spread_read,
            "total": _total_read(g, pred, league),
            "confidence": _data_confidence(league, g, pred, home, away),
            # What is actually known about this league's accuracy against the
            # market, so no surface has to assume it is good.
            "validation": _validation_note(league),
        }
        # The reasons behind that number. One bulk read of the frozen opening
        # lines covers the whole board, rather than a round trip per game.
        # `opening` is supplied by the batch path, which reads every game on
        # the board in one go. A lone caller — one game page — looks up its
        # own, which is a single read either way.
        entry["why"] = _why_read(
            league, g, pred, home, away, entry["value"],
            opening if opening is not None
            else ledger.openings_for([f"{league}:{g.event_id}"]).get(
                f"{league}:{g.event_id}"
            ),
        )

        # ── Track record: snapshot pre-game; grading happens on every board fetch ──
        # The ledger stores the RAW model prob (book_home is logged separately),
        # so the head-to-head Brier stays an honest model-vs-book comparison.
        if snapshot and g.state == "pre":
            ledger.record_pregame(
                event_id=f"{league}:{g.event_id}",
                league=league,
                kickoff=g.kickoff,
                home=g.home,
                away=g.away,
                model_home_prob=pred.home_win_prob,
                model_total=pred.total_points_estimate,
                book_home_prob=book_home,
                crowd_home_prob=pm["home_prob"] if pm else None,
                market_spread=g.market_spread,
                market_total=g.market_over_under,
                home_code=home,
                away_code=away,
                home_elo=_effective_elo(league, home),
                away_elo=_effective_elo(league, away),
                consensus_home_prob=cal_home,
                model_version=MODEL_VERSION,
                book_source=g.market_provider or None,
                # Which side the fair line pointed at, frozen with the line it
                # pointed at. Together they are what the spread and total
                # records are graded against, and what closing line value is
                # measured from.
                pick_spread_side=entry["value"]["spread"]["side"],
                pick_total_side=entry["value"]["total"]["side"],
            )
    except HTTPException:
        pass
    return entry


# How far ahead a single game can be looked up. The board lists a week, so a
# game opened from it has to be findable for at least that long.
LOOKUP_DAYS = 14


async def _find_game(league: str, event_id: str):
    """
    One game by id, wherever on the calendar it is.

    Today's scoreboard first: it is the cheap call and it carries the score,
    clock and possession that a schedule entry does not. But the board lists a
    week ahead now, and a game opened from it used to 404 the moment it was not
    today's — "no game on the current board" for a game plainly on the board
    the reader was just looking at.

    Returns (game, board) — the board is the today feed either way, so callers
    keep the freshness and source they report.
    """
    board = await fetch_scoreboard(league)
    # Settling finished games is the today feed's job and belongs here, before
    # any early return.
    ledger.grade_board(league, board.games)

    wanted = str(event_id)
    game = next((g for g in board.games if str(g.event_id) == wanted), None)
    if game is not None:
        return game, board

    ahead = await fetch_upcoming(league, LOOKUP_DAYS)
    game = next((g for g in ahead.games if str(g.event_id) == wanted), None)
    return game, board


@router.get("/game/{league}/{event_id}", tags=["Predictions"])
async def game_detail(league: str, event_id: str) -> dict:
    """
    One game, fully modelled — the Game Center contract.

    Deliberately scoped to a single event: the slate endpoint runs the model for
    every game on the board, which is far too much work to render one matchup.
    Returns the live state, the model, a structured market comparison
    (model vs no-vig book vs crowd), the strongest edge, and the frozen ledger
    snapshot once one exists.
    """
    league = league.lower()
    if league not in FOCUS_LEAGUES:
        raise HTTPException(
            status_code=404,
            detail=f"league must be one of: {', '.join(FOCUS_LEAGUES)}",
        )

    (game, board), poly = await asyncio.gather(
        _find_game(league, event_id),
        fetch_league_markets(league),
    )
    if game is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No {league.upper()} game {event_id!r} is scheduled in the "
                f"next {LOOKUP_DAYS} days"
                if board.ok else "Live feed is temporarily unreachable"
            ),
        )

    entry = await _slate_entry(league, game, poly)
    snapshot = ledger.get_snapshot(f"{league}:{game.event_id}")

    return {
        "league": league,
        "event_id": str(game.event_id),
        "status": game.state,
        "fetched_at": board.fetched_at,
        "source_ok": board.ok,
        "source": game.market_provider or board.source,
        "model_version": MODEL_VERSION,
        "grade_scale": GRADE_SCALE,
        **entry,
        "snapshot": snapshot,
    }


def _priced_prop(projection, line) -> dict:
    """
    A projection against a posted line, priced.

    This is the whole point of having a line: a projection of 284 yards is
    interesting, "284 against a posted 267.5, at -115, best price at FanDuel"
    is a bet. Every number is kept apart — the model's probability, what the
    price alone needs, and the expected value — for the same reason it is on
    the game lines: one blended score invites being read as a chance of
    winning.

    The probability comes from the calibrated per-market distribution, which
    matters more here than anywhere. Measured against four seasons it was 8.1
    points out and is now 2.2; an edge computed from the old number would have
    been systematically biased toward the over on every market.
    """
    binary = getattr(line, "is_binary", False)

    if binary:
        # A yes-or-no market has no line, so there is no projection-versus-line
        # gap to report. The model's number is the chance of the thing
        # happening at all, which came from a Poisson on the player's own
        # scoring rate rather than from a shape around a mean.
        if projection.yes_prob is None:
            return {}
        posted = None
        over_p = projection.yes_prob
    else:
        posted = line.consensus_line
        if posted is None:
            return {}
        over_p = player_props.over_probability(
            projection.projection, posted, projection.market,
            sigma=projection.sigma,
        )
    if over_p is None:
        return {}
    under_p = round(1.0 - over_p, 4)

    best_over, best_under = line.best_over(), line.best_under()
    labels = ("yes", "no") if binary else ("over", "under")
    sides = []
    for side, prob, best in ((labels[0], over_p, best_over),
                             (labels[1], under_p, best_under)):
        slot = "over_price" if side in ("over", "yes") else "under_price"
        price = getattr(best, slot, None) if best else None
        if price is None:
            continue
        try:
            dec = american_to_decimal(price)
        except ValueError:
            continue
        sides.append({
            "side": side,
            "model_prob": round(prob, 4),
            "break_even_prob": round(1.0 / dec, 4),
            "ev_per_unit": round(prob * dec - 1.0, 4),
            "price_american": int(price),
            "book": best.book,
            "line": best.line,
            # Every book's price on this side, so "best" is checkable rather
            # than asserted.
            "all_prices": sorted(
                [
                    {"book": p.book, "line": p.line, "price": getattr(p, slot)}
                    for p in line.prices if getattr(p, slot) is not None
                ],
                key=lambda row: -row["price"],
            ),
        })

    sides.sort(key=lambda row: -row["ev_per_unit"])
    return {
        "is_binary": binary,
        "posted_line": posted,
        # Nothing to compare for a yes-or-no market, and reporting a zero gap
        # would read as agreement rather than as not applicable.
        "difference": None if posted is None else round(projection.projection - posted, 1),
        "books": len({p.book for p in line.prices}),
        "sides": sides,
        "best": sides[0] if sides else None,
    }


@router.get("/props/{league}/{event_id}", tags=["Props"])
async def game_player_props(league: str, event_id: str) -> dict:
    """
    Player prop projections for one game.

    Projections are real: each player's published season usage, rescaled by the
    score this game's model actually expects for that player's team. Once a
    game is under way the box score supersedes the forecast and the numbers are
    flagged as actuals rather than projections.

    Market prop LINES are a separate matter. They need an odds source, and
    `lines_available` says plainly whether one is configured — a projection is
    never dressed up as an edge against a line that does not exist.
    """
    league = league.lower()
    if league not in FOCUS_LEAGUES:
        raise HTTPException(
            status_code=404,
            detail=f"league must be one of: {', '.join(FOCUS_LEAGUES)}",
        )

    (game, board), poly, pool = await asyncio.gather(
        _find_game(league, event_id),
        fetch_league_markets(league),
        fetch_player_pool(league, event_id),
    )
    # ESPN publishes three leaders per team; nflverse has every player's week.
    # A no-op for NCAAF and whenever the feed is unavailable.
    pool = await enrich_with_nflverse(pool)
    if game is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No {league.upper()} game {event_id!r} is scheduled in the "
                f"next {LOOKUP_DAYS} days"
                if board.ok else "Live feed is temporarily unreachable"
            ),
        )

    entry = await _slate_entry(league, game, poly)
    model = entry.get("model") or {}
    home_pts = model.get("proj_home_score") or model.get("home_expected")
    away_pts = model.get("proj_away_score") or model.get("away_expected")

    home_abbr = pool.home_abbr or game.home_abbr
    away_abbr = pool.away_abbr or game.away_abbr

    # Per-market game logs, where the weekly data has them. These carry three
    # things a season average cannot: recent form, the player's own spread for
    # the over/under probability, and the evidence behind the number.
    logs = await game_logs_for(pool)

    projections = project_game(
        pool.players, league, home_abbr, away_abbr, home_pts, away_pts, logs,
    )

    # The posted lines, for the players actually projected. Without a provider
    # key this comes back not-ok with a note naming the variable to set, and
    # the projections are published without prices rather than with invented
    # ones.
    lines = await prop_lines.fetch_prop_lines(
        league, str(game.event_id), game.home, game.away,
        players=[p.player for p in projections],
    )

    return {
        "league": league,
        "event_id": str(game.event_id),
        "status": game.state,
        "home": game.home, "away": game.away,
        "home_abbr": home_abbr, "away_abbr": away_abbr,
        "fetched_at": pool.fetched_at or board.fetched_at,
        "source": pool.source,
        "source_ok": pool.ok and board.ok,
        "model_version": MODEL_VERSION,
        "projected_home_points": home_pts,
        "projected_away_points": away_pts,
        # True only when lines actually arrived, not when a key merely exists.
        "lines_available": bool(lines.lines),
        "lines_source": lines.source if lines.lines else "",
        "lines_books": lines.books,
        "lines_note": lines.note or (
            f"Lines from {len(lines.books)} book"
            f"{'' if len(lines.books) == 1 else 's'}, best price shown per side."
            if lines.lines else
            "Projections only — no posted line to compare against, so no prop "
            "edge is claimed."
        ),
        # Posted lines the provider had for players this page is not
        # projecting. Reported rather than dropped: a quiet mismatch between
        # the two feeds would look like a thin market.
        "lines_unmatched": lines.unmatched,
        "projections": [
            {
                "athlete_id": p.athlete_id, "player": p.player,
                "team_abbr": p.team_abbr, "position": p.position,
                "market": p.market, "label": p.label,
                "projection": p.projection, "season_avg": p.season_avg,
                "games_played": p.games_played, "actual": p.actual,
                # ── How the number was arrived at ──
                "recent_avg": p.recent_avg,
                "form_weight": p.form_weight,
                "environment_mult": p.environment_mult,
                "opponent_abbr": p.opponent_abbr,
                "opponent_mult": p.opponent_mult,
                "opponent_note": p.opponent_note,
                # The spread the over/under probability comes out of, and
                # whether it is this player's own or the league-wide prior.
                "sigma": p.sigma,
                "sigma_source": p.sigma_source,
                "sigma_games": p.sigma_games,
                "game_log": p.game_log,
                "distribution": distributions.family_for(p.market),
                # The posted line and what it is worth, where there is one.
                # An actual is never priced: the game has already happened.
                # Named `posted` and not `market`, which is already this
                # projection's market key — in a dict literal the later key
                # wins, so reusing the name silently replaced "pass_yards"
                # with the price block and broke grouping by position.
                "posted": (
                    _priced_prop(p, lines.for_player(p.player, p.market))
                    if not p.actual and lines.for_player(p.player, p.market)
                    else {}
                ),
            }
            for p in projections
        ],
        "note": (
            "Each number starts from that player's published per-game usage, "
            "pulled toward his recent form, then rescaled by the score the "
            "model projects for his team and by the defence he is facing. "
            "Players without enough published usage are omitted rather than "
            "estimated."
        ),
        "spread_note": (
            "Where a player's own game log is long enough, the over/under "
            "spread is his own game-to-game variation rather than a "
            "league-wide average for the market — two players with the same "
            "average are not the same bet. Each projection says which it used."
        ),
    }


async def snapshot_pregame(league: str) -> int:
    """Freeze every pre-game pick for a league into the ledger.

    Runs on the server's own schedule (see the app lifespan), never on a page
    view, so the track record reflects what the model said at a fixed cadence
    rather than whenever a visitor happened to load the site.
    """
    board, poly = await asyncio.gather(
        fetch_scoreboard(league),
        fetch_league_markets(league),
    )
    ledger.grade_board(league, board.games)
    ratings.reconcile()
    due = [g for g in board.games if g.state == "pre" and is_current(g)]
    # Concurrent, and tolerant of one game failing: `_slate_entries` drops a
    # game that raises rather than letting it cost the rest of the slate its
    # snapshot. The ledger serialises its own writes.
    entries = await _slate_entries(league, due, poly, snapshot=True)
    return sum(1 for e in entries if e["mapped"])


@router.get("/today/{league}", tags=["Predictions"])
async def today(league: str) -> dict:
    """
    The whole slate, auto-predicted: every game on today's board for a league
    (nfl | cfl | mlb) gets a model prediction with live weather + lineups,
    compared against the live sportsbook market from the ESPN feed —
    model probability vs where the public's money actually is.
    """
    league = league.lower()
    if league not in _TEAM_GETTERS:
        raise HTTPException(status_code=404, detail="league must be one of: nfl, cfl, mlb")
    # Same answer for everyone who asks, so a burst of traffic costs one build
    # rather than one per reader. Grading still runs on every build, and the
    # scheduled job grades regardless of whether anyone loads a page.
    return await response_cache.cached(f"today:{league}", lambda: _build_today(league))


async def _build_today(league: str) -> dict:
    board, poly_markets = await asyncio.gather(
        fetch_scoreboard(league),
        fetch_league_markets(league),
    )
    # Settle any finished games first (including yesterday's, which the date
    # window still covers), fold results into the self-correcting ratings, then
    # keep only games that belong on today's board.
    ledger.grade_board(league, board.games)
    ratings.reconcile()
    current = [g for g in board.games if is_current(g)]
    out_games = await _slate_entries(league, current, poly_markets)

    return {
        "league": league,
        "fetched_at": board.fetched_at,
        "source_ok": board.ok,
        "market_source": next(
            (g.market_provider for g in current if g.market_provider), "",
        ),
        "games": out_games,
    }


# Every scheduled game is returned. A week of college football is several
# hundred, and running the model on all of them in one request would be slow
# and would hammer the upstream feeds, so the projection is computed for the
# earliest kickoffs and the rest are listed with `projected: false`.
#
# Listing everything is the point: a schedule that silently stops at sixty is
# not a schedule. A game without a projection still shows its teams, kickoff
# and line, and opening it computes the projection for that one game.
MAX_UPCOMING_PREDICTIONS = 120


@router.get("/upcoming/{league}", tags=["Predictions"])
async def upcoming(league: str, days: int = 7) -> dict:
    """
    The week ahead, already predicted.

    Every scheduled game in the next `days` (default 7) with a model
    projection, in kickoff order. Games in progress and finished games are not
    here — this board is only what has yet to start.
    """
    league = league.lower()
    if league not in FOCUS_LEAGUES:
        raise HTTPException(
            status_code=404,
            detail=f"league must be one of: {', '.join(FOCUS_LEAGUES)}",
        )
    days = max(1, min(int(days), 14))

    board, poly_markets = await asyncio.gather(
        fetch_upcoming(league, days),
        fetch_league_markets(league),
    )
    predicted = board.games[:MAX_UPCOMING_PREDICTIONS]
    out_games = await _slate_entries(league, predicted, poly_markets)
    for entry in out_games:
        entry["projected"] = True

    # The rest of the week, listed without a projection rather than omitted.
    for game in board.games[MAX_UPCOMING_PREDICTIONS:]:
        out_games.append({
            "game": LiveGameOut(**game.__dict__).model_dump(),
            "mapped": False,
            "model": None,
            "edges": [],
            "polymarket": None,
            "projected": False,
        })

    return {
        "league": league,
        "days": days,
        "fetched_at": board.fetched_at,
        "source_ok": board.ok,
        "total_scheduled": len(board.games),
        "predicted": sum(1 for e in out_games if e.get("projected")),
        # Every scheduled game is present; some are listed without a
        # projection. Kept in the response so the page can say which.
        "truncated": False,
        "market_source": next(
            (g.market_provider for g in predicted if g.market_provider), "",
        ),
        "games": out_games,
    }


# How far forward the board will look for something to show. A Wednesday in
# September has no college football and one NFL game; a Tuesday has neither. The
# board rolls forward rather than rendering an empty page, because "nothing on"
# is almost never true — it just is not true *today*.
BOARD_LOOKAHEAD_DAYS = 8

# Games carrying a full projection. Beyond this they still appear with teams,
# kickoff and line; a schedule that stops is not a schedule.
#
# This was 60, which was sized for a cost that is not there. Measured on a
# real slate with the models run concurrently and the weather cache warm:
#
#     60 games   25 ms      98 games   34 ms      120 games   42 ms
#
# The 22 seconds a full Saturday used to take was almost entirely the weather
# feed, and that is per stadium, cached for 15 minutes, and NFL-only — college
# football does not use it at all. So the ceiling is now high enough that a
# normal weekend is projected in full, and exists only to bound the absurd.
BOARD_MAX_PREDICTED = 200


def _projection_budget(
    items: list[tuple[str, str, "LiveGame"]], limit: int,
) -> set[tuple[str, str]]:
    """Which games get a full projection when there are more than we can model.

    "The first N by kickoff" is wrong on a Saturday, and wrong in a way that
    hides an entire league. College football fills the whole of Saturday — 81
    games in one day is a normal week — so the budget was spent before Sunday
    had been reached, and every NFL game on the board showed without a
    projection. The board exists to be both leagues at once; the budget has to
    be shared the same way.

    So it is handed out a game at a time, rotating between each day-and-league
    on the board, in kickoff order within each. Games in progress go first
    whatever day they belong to: a game being played is the reason someone
    opened the page.

    Returns the `(league, event_id)` pairs to model.
    """
    live: dict[tuple[str, str], list] = {}
    later: dict[tuple[str, str], list] = {}
    for day, league, game in items:
        bucket = live if game.state == "in" else later
        bucket.setdefault((day, league), []).append(game)

    chosen: set[tuple[str, str]] = set()
    for queues in (live, later):
        keys = sorted(queues)
        while len(chosen) < limit:
            handed_out = 0
            for key in keys:
                if len(chosen) >= limit:
                    break
                queue = queues[key]
                if not queue:
                    continue
                chosen.add((key[1], str(queue.pop(0).event_id)))
                handed_out += 1
            if not handed_out:      # every queue is empty
                break
    return chosen


def _et_day(kickoff: str) -> str:
    """The ET calendar day a kickoff belongs to, which is the sports day."""
    try:
        when = datetime.fromisoformat((kickoff or "").replace("Z", "+00:00"))
    except ValueError:
        return ""
    return when.astimezone(_ET).strftime("%Y-%m-%d")


def _day_label(day: str, today: str, tomorrow: str) -> str:
    if day == today:
        return "Today"
    if day == tomorrow:
        return "Tomorrow"
    try:
        return datetime.strptime(day, "%Y-%m-%d").strftime("%A %-d %b")
    except ValueError:
        return day


# ─── Best edges ──────────────────────────────────────────────────────────────

_CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}

# How many rows the scan will hand back at most. A college Saturday is two
# hundred games and three markets each; a ranked list is only useful if it
# stops somewhere a person can read to the end of.
EDGES_MAX_ROWS = 100


def _edge_rows(board: dict) -> list[dict]:
    """
    Flatten the board into one row per market side worth considering.

    Built from the board the homepage already has rather than re-fetching and
    re-modelling the slate: the numbers on this page and the numbers on that
    one are then the same numbers, which they were not when the old best-bets
    scan ran its own pass over the feeds.
    """
    rows: list[dict] = []
    for day in board.get("days") or []:
        for entry in day.get("games") or []:
            model = entry.get("model") or {}
            value = entry.get("value") or {}
            if not entry.get("projected") or not value:
                continue
            g = entry.get("game") or {}
            if g.get("state") != "pre":
                continue        # an edge you can no longer take is not an edge

            confidence = (value.get("confidence") or {}).get("level") or "low"
            why = entry.get("why") or {}
            spread, total = value.get("spread") or {}, value.get("total") or {}

            for market in entry.get("markets") or []:
                kind = market.get("key")
                for sel in market.get("selections") or []:
                    ev = sel.get("ev_per_unit")
                    if ev is None:
                        continue
                    # Points of disagreement, where the market has a number to
                    # disagree with. The moneyline has no line, so it has none.
                    if kind == "spread":
                        points = (
                            spread.get("points")
                            if spread.get("side") == sel.get("side") else None
                        )
                    elif kind == "total":
                        points = (
                            total.get("points")
                            if total.get("side") == sel.get("side") else None
                        )
                    else:
                        points = None

                    rows.append({
                        "league": entry.get("league"),
                        "event_id": str(g.get("event_id") or ""),
                        "kickoff": g.get("kickoff") or "",
                        "home": g.get("home") or "",
                        "away": g.get("away") or "",
                        "home_abbr": g.get("home_abbr") or "",
                        "away_abbr": g.get("away_abbr") or "",
                        "market": kind,
                        "market_label": market.get("label") or "",
                        "line": market.get("line"),
                        "selection": sel.get("label") or "",
                        "side": sel.get("side"),
                        "price_american": sel.get("price_american"),
                        # Said plainly: ESPN publishes spread and total lines
                        # without a price, so those are priced at the standard
                        # -110 and the EV is only as good as that assumption.
                        "assumed_price": bool(market.get("assumed_price")),
                        "model_prob": sel.get("model_prob"),
                        "break_even_prob": sel.get("break_even_prob"),
                        "ev_per_unit": ev,
                        "edge_pp": sel.get("edge_pp"),
                        "grade": sel.get("grade"),
                        "fair_label": spread.get("fair_label") or "",
                        "market_label_spread": spread.get("market_label") or "",
                        "edge_points": points,
                        "confidence": confidence,
                        "source": market.get("source") or "",
                        # The first couple of reasons, so a ranked row is not a
                        # bare number. The full list is on the game page.
                        "why": [r["label"] for r in (why.get("reasons") or [])[:3]],
                    })
    return rows


@router.get("/edges", tags=["Predictions"])
async def edges(
    league: str = "all",
    market: str = "all",
    min_ev: float = 0.0,
    confidence: str = "low",
    hours: int = 0,
    limit: int = 25,
) -> dict:
    """
    Every disagreement between StatEdge and the market, ranked by expected value.

    Filterable by league, market, minimum EV, minimum model confidence and how
    soon the game kicks off. Ranked by EV rather than by raw probability: a
    90% favourite at a 92% price is a worse bet than a 55% call at even money,
    and ranking by probability puts the first one top.

    Built from the same cached board the homepage reads, so the numbers here
    and the numbers there cannot disagree.
    """
    league = (league or "all").lower()
    market = (market or "all").lower()
    confidence = (confidence or "low").lower()
    limit = max(1, min(int(limit), EDGES_MAX_ROWS))
    floor = _CONFIDENCE_RANK.get(confidence, 0)

    data = await response_cache.cached(
        f"board:{BOARD_LOOKAHEAD_DAYS}",
        lambda: _build_board(BOARD_LOOKAHEAD_DAYS),
    )
    rows = _edge_rows(data)

    cutoff = ""
    if hours > 0:
        cutoff = (
            datetime.now(timezone.utc) + timedelta(hours=int(hours))
        ).isoformat()

    def keep(r: dict) -> bool:
        if league != "all" and r["league"] != league:
            return False
        if market != "all" and r["market"] != market:
            return False
        if (r["ev_per_unit"] or 0) < min_ev:
            return False
        if _CONFIDENCE_RANK.get(r["confidence"], 0) < floor:
            return False
        if cutoff and (r["kickoff"] or "") > cutoff:
            return False
        return True

    kept = [r for r in rows if keep(r)]
    kept.sort(key=lambda r: (-(r["ev_per_unit"] or 0), r["kickoff"] or ""))

    return {
        "edges": kept[:limit],
        "total_matching": len(kept),
        "scanned": len(rows),
        "filters": {
            "league": league, "market": market, "min_ev": min_ev,
            "confidence": confidence, "hours": hours, "limit": limit,
        },
        "leagues": list(FOCUS_LEAGUES),
        "markets": list(MARKET_KINDS),
        "source_ok": data.get("source_ok", True),
        "market_source": data.get("market_source", ""),
        "fetched_at": data.get("fetched_at", ""),
        "note": (
            ""
            if kept
            else "No game on the board clears these filters right now."
            if rows
            else "Nothing is projected on the board yet, so there is nothing to rank."
        ),
        # Said once, here, so the page never has to imply otherwise.
        "ranking": (
            "Ranked by expected value on a one-unit stake, not by how likely "
            "the pick is to win."
        ),
    }


@router.get("/board", tags=["Predictions"])
async def board(days: int = BOARD_LOOKAHEAD_DAYS) -> dict:
    """
    One board across both leagues, grouped by the day a game is played.

    Replaces asking for NFL and college separately. A person opening StatEdge
    on a Wednesday wants to know what is on — not to discover that one of two
    tabs is empty and guess which. Live games sort to the top of their day,
    then kickoff order.

    Identical for everyone who asks, so it is built at most once every few
    seconds however many people ask at once — see `api.cache`.
    """
    days = max(1, min(int(days), 14))
    return await response_cache.cached(f"board:{days}", lambda: _build_board(days))


async def _build_board(days: int) -> dict:
    boards = await asyncio.gather(*(
        asyncio.gather(fetch_scoreboard(lg), fetch_upcoming(lg, days))
        for lg in FOCUS_LEAGUES
    ))

    seen: set[tuple[str, str]] = set()
    collected: list[tuple[str, LiveGame]] = []
    ok = True
    for league, (live_board, ahead) in zip(FOCUS_LEAGUES, boards):
        ok = ok and live_board.ok
        # Today's board first: it carries scores and clocks that the schedule
        # endpoint does not.
        for game in list(live_board.games) + list(ahead.games):
            key = (league, str(game.event_id))
            if key in seen:
                continue
            seen.add(key)
            collected.append((league, game))

    # Anything already finished belongs on the results page, not on a board
    # about what to watch — except a game that finished today, which people are
    # still looking for.
    today = datetime.now(_ET).strftime("%Y-%m-%d")
    tomorrow = (datetime.now(_ET) + timedelta(days=1)).strftime("%Y-%m-%d")
    collected = [
        (lg, g) for lg, g in collected
        if g.state != "post" or _et_day(g.kickoff) == today
    ]

    def sort_key(item):
        _, g = item
        # Live first, then by kickoff. A game in progress is the reason someone
        # opened the page.
        return (0 if g.state == "in" else 1, g.kickoff or "")

    collected.sort(key=sort_key)

    poly_results = await asyncio.gather(*(fetch_league_markets(lg) for lg in FOCUS_LEAGUES))
    poly = dict(zip(FOCUS_LEAGUES, poly_results))

    # A game in progress belongs to today whatever day it kicked off on. A late
    # kickoff crosses ET midnight while it is still being played, and grouping
    # it by kickoff dropped it off the board entirely at exactly the moment
    # people were watching it.
    dated = [
        (today if g.state == "in" else (_et_day(g.kickoff) or today), lg, g)
        for lg, g in collected
    ]
    dated = [(day, lg, g) for day, lg, g in dated if day >= today]

    budget = _projection_budget(dated, BOARD_MAX_PREDICTED)

    # Model the chosen games concurrently rather than one after another. Sixty
    # sequential model runs is the difference between a board that is built
    # before anyone asks for it and one that is still being built when they do.
    modelled: dict[tuple[str, str], dict] = {}
    for league in FOCUS_LEAGUES:
        wanted = [
            g for _, lg, g in dated
            if lg == league and (league, str(g.event_id)) in budget
        ]
        entries = await _slate_entries(league, wanted, poly[league])
        for entry in entries:
            modelled[(league, str(entry["game"]["event_id"]))] = entry

    def unprojected(game) -> dict:
        """On the board with its teams, kickoff and line — just no model."""
        return {
            "game": LiveGameOut(**game.__dict__).model_dump(),
            "mapped": False, "model": None, "edges": [],
            "polymarket": None, "projected": False,
        }

    grouped: dict[str, list[dict]] = {}
    predicted = 0
    for day, league, game in dated:
        # A game inside the budget whose model failed is not in `modelled` —
        # `_slate_entries` drops it rather than letting one bad game empty the
        # board — so it falls back to appearing without a projection.
        entry = modelled.get((league, str(game.event_id)))
        if entry is None:
            entry = unprojected(game)
        else:
            entry = {**entry, "projected": True}
            predicted += 1
        entry["league"] = league
        grouped.setdefault(day, []).append(entry)

    day_list = [
        {
            "date": day,
            "label": _day_label(day, today, tomorrow),
            "games": grouped[day],
            "live": sum(1 for e in grouped[day] if e["game"].get("state") == "in"),
            "by_league": {
                lg: sum(1 for e in grouped[day] if e["league"] == lg)
                for lg in FOCUS_LEAGUES
            },
        }
        for day in sorted(grouped)
    ]

    return {
        "days": day_list,
        "live_count": sum(d["live"] for d in day_list),
        "total_games": sum(len(d["games"]) for d in day_list),
        "predicted": predicted,
        "leagues": list(FOCUS_LEAGUES),
        "source_ok": ok,
        # Named so the page can attribute the lines it shows rather than
        # presenting a price as if StatEdge set it.
        "market_source": next(
            (g.market_provider for _, g in collected if g.market_provider), ""
        ),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        # An empty board has two completely different causes and they must not
        # look the same. "No games scheduled" is a claim about the world; when
        # the feed is unreachable we do not know what is scheduled, and saying
        # it anyway is stating something false as fact — on a Thursday in
        # September, with the NFL playing on Sunday, it is plainly wrong.
        "note": (
            ""
            if day_list
            else f"No games scheduled in the next {days} days."
            if ok
            else "The live schedule feed is unreachable, so what is on cannot "
                 "be listed right now. This is a feed problem, not an empty "
                 "schedule."
        ),
    }


# How often the boards are rebuilt in the background. Slightly under the
# response cache's TTL while a game is in progress, so a warm copy is always
# fresh rather than merely recent — the point is that nobody ever arrives to a
# cold key.
BOARD_WARM_SECONDS = 6.0

# With nothing in progress there is nothing moving at six-second resolution: a
# kickoff time does not change, and a line moves in minutes. This is still well
# inside the stale-while-revalidate window, so a reader is still never the one
# who waits — it just stops us polling a keyless public feed 600 times an hour,
# from every machine, around the clock, for answers that did not change.
BOARD_IDLE_WARM_SECONDS = 45.0

# The feed answered with a failure rather than raising. Retrying hard against a
# source that is refusing or rate-limiting us is how we stay refused.
BOARD_FEED_DOWN_WARM_SECONDS = 90.0


def _value_has_live(value: object) -> bool:
    """Is anything in this built payload actually in progress right now?"""
    if not isinstance(value, dict):
        return False
    if "live_count" in value:
        return bool(value.get("live_count"))
    return any(
        (entry.get("game") or {}).get("state") == "in"
        for entry in value.get("games") or []
        if isinstance(entry, dict)
    )


def _warm_every(value: object) -> float:
    """Run each warm loop at the rate its own content actually changes."""
    if isinstance(value, dict) and value.get("source_ok") is False:
        return BOARD_FEED_DOWN_WARM_SECONDS
    if _value_has_live(value):
        return BOARD_WARM_SECONDS
    # `None` is the pre-first-build case: assume live, so a restart during a
    # Sunday afternoon does not idle its way to a slow first board.
    return BOARD_WARM_SECONDS if value is None else BOARD_IDLE_WARM_SECONDS


async def keep_boards_warm() -> None:
    """
    Keep the homepage board and both league slates built and waiting.

    "It does not load straight away" is a cold cache: the first person after a
    deploy, a restart, or a quiet spell pays for every upstream feed while
    everyone behind them does not. Building on a loop moves that cost off the
    request path entirely.

    The loop paces itself against what it just built, rather than running flat
    out: fast while a game is live, slow when the board is only fixtures, and
    slower still while the feed is unhappy with us.
    """
    async def board_build():
        return await _build_board(BOARD_LOOKAHEAD_DAYS)

    warmers = [
        response_cache.keep_warm(
            f"board:{BOARD_LOOKAHEAD_DAYS}", board_build, _warm_every,
        ),
    ]
    for league in FOCUS_LEAGUES:
        warmers.append(response_cache.keep_warm(
            f"today:{league}",
            (lambda lg: lambda: _build_today(lg))(league),
            _warm_every,
        ))
    await asyncio.gather(*warmers)


# ─── Best bets scanner ────────────────────────────────────────────────────────

_LEAGUE_FLAGS = {"nfl": "🏈", "ncaaf": "🏈"}

# The three markets a football bettor actually shops. Ordered as they are read.
MARKET_KINDS = ("moneyline", "spread", "total")


def _market_kind(market: str) -> str:
    """Which of the three markets an edge label belongs to."""
    m = (market or "").lower()
    if "total" in m or m.startswith("over") or m.startswith("under"):
        return "total"
    if "spread" in m:
        return "spread"
    if "moneyline" in m or " ml" in m:
        return "moneyline"
    return "other"


def _best_per_market(edges: list[dict]) -> list[dict]:
    """
    The strongest qualifying edge in each of moneyline, spread and total.

    Taking a game's top two edges overall meant one market could crowd the
    others out entirely: a game with two strong total signals would never
    surface its moneyline, however good that was. Someone shopping a spread
    wants the spread pick, not whichever market happened to disagree loudest.
    """
    best: dict[str, dict] = {}
    for e in edges:
        if e.get("rating") not in ("A", "B"):
            continue
        kind = _market_kind(e.get("market", ""))
        if kind not in MARKET_KINDS:
            continue
        current = best.get(kind)
        if current is None or (e.get("edge_pp") or 0) > (current.get("edge_pp") or 0):
            best[kind] = e
    return [best[k] for k in MARKET_KINDS if k in best]

# The product is focused on American football: the NFL and NCAA FBS.
FOCUS_LEAGUES = ("nfl", "ncaaf")


@router.get("/best-bets", response_model=BestBetsResponse, tags=["Predictions"])
async def best_bets() -> BestBetsResponse:
    """
    Scan today's live NFL and NCAA football slates, comparing our (de-biased)
    model to the live sportsbook prices, and rank the strongest disagreements.
    Games already played never appear.
    """
    bets: list[BestBetOut] = []

    for lg in FOCUS_LEAGUES:
        board, poly = await asyncio.gather(
            fetch_scoreboard(lg),
            fetch_league_markets(lg),
        )
        ledger.grade_board(lg, board.games)
        flag = _LEAGUE_FLAGS[lg]
        label = lg.upper()
        for g in board.games:
            if g.state != "pre" or not is_current(g):
                continue
            entry = await _slate_entry(lg, g, poly)
            if not entry["mapped"]:
                continue
            for e in _best_per_market(entry["edges"]):
                bets.append(BestBetOut(
                    fixture_id=f"{lg}:{g.event_id}",
                    league=lg, event_id=g.event_id,
                    kickoff=g.kickoff, venue="",
                    home=g.home, away=g.away,
                    home_flag=flag, away_flag=flag,
                    market=f"{label} · {e['market']}",
                    market_kind=_market_kind(e["market"]),
                    selection=e["selection"],
                    model_prob=e["model_prob"], market_prob=e["market_prob"],
                    edge_pp=e["edge_pp"], rating=e["rating"],
                    note=f"Model vs live {g.market_provider or 'market'} price",
                ))

    bets.sort(key=lambda b: (b.edge_pp is None, -(b.edge_pp or 0), -b.model_prob))
    return BestBetsResponse(
        generated_with="Live NFL + NCAA football slates, model de-biased and anchored to the market line",
        bets=bets[:24],
    )


# ─── Best parlay builder ──────────────────────────────────────────────────────

def _american_from_decimal(dec: float) -> int:
    """Decimal odds → American odds (rounded)."""
    if dec >= 2.0:
        return round((dec - 1.0) * 100.0)
    return round(-100.0 / (dec - 1.0))


# A parlay is built from what is still to be played, not just from today. On a
# Saturday evening today's games have all kicked off and the page had nothing
# to show until the next morning.
PARLAY_LOOKAHEAD_DAYS = 7

# Enough of the week to choose from without modelling a whole college slate for
# a three-leg ticket.
PARLAY_MAX_GAMES = 40


async def _scan_parlay_legs() -> list[ParlayLeg]:
    """One strongest qualifying leg per upcoming football game.

    A parlay only makes sense out of plays the model both *likes to win* and
    sees *value* on, so a leg must clear the A/B edge bar (de-biased vs the
    market) AND be a better-than-even pick. One leg per game keeps outcomes
    independent-ish.
    """
    legs: list[ParlayLeg] = []
    for lg in FOCUS_LEAGUES:
        # Today's board *and* the week ahead. Looking only at today meant the
        # page went blank the moment the day's games kicked off — on a Saturday
        # evening there is nothing left to build a parlay from until Sunday,
        # even though Sunday's slate is right there. The board already shows a
        # week; this was still reading a day.
        board, ahead, poly = await asyncio.gather(
            fetch_scoreboard(lg),
            fetch_upcoming(lg, PARLAY_LOOKAHEAD_DAYS),
            fetch_league_markets(lg),
        )
        ledger.grade_board(lg, board.games)

        seen: set[str] = set()
        candidates = []
        for g in list(board.games) + list(ahead.games):
            # A game can appear on both feeds; it is still one game.
            if str(g.event_id) in seen or g.state != "pre":
                continue
            seen.add(str(g.event_id))
            candidates.append(g)
        # Soonest first, so a ticket is built from games that are about to be
        # played rather than whatever the feed happened to list.
        candidates.sort(key=lambda g: g.kickoff or "")
        candidates = candidates[:PARLAY_MAX_GAMES]

        entries = await _slate_entries(lg, candidates, poly)
        for g, entry in zip(candidates, entries):
            if not entry["mapped"]:
                continue
            best = None
            for e in entry["edges"]:
                if e["rating"] not in ("A", "B"):
                    continue
                if e["model_prob"] < 0.50:          # parlay legs should be favourites
                    continue
                if e["decimal_odds"] <= 1.0:
                    continue
                if best is None or e["edge_pp"] > best["edge_pp"]:
                    best = e
            if best is not None:
                dec = best["decimal_odds"]
                legs.append(ParlayLeg(
                    fixture_id=f"{lg}:{g.event_id}", league=lg, kickoff=g.kickoff,
                    home=g.home, away=g.away,
                    market=f"{lg.upper()} · {best['market']}", selection=best["selection"],
                    model_prob=best["model_prob"], market_prob=best["market_prob"],
                    decimal_odds=dec, edge_pp=best["edge_pp"],
                    rating=best["rating"],
                    ev_per_unit=round(best["model_prob"] * dec - 1.0, 4),
                    break_even_prob=round(1.0 / dec, 4) if dec > 0 else 0.0,
                ))
    # Ranked by expected value, not by the probability gap.
    #
    # For independent legs the ticket's return is the product of each leg's
    # price times its probability, so the highest-EV legs give the highest-EV
    # ticket — that is arithmetic, not taste. Sorting by `edge_pp` ignored the
    # price entirely, and a wide probability gap at a bad number is not value.
    legs.sort(key=lambda leg: -leg.ev_per_unit)
    return legs


# Leg counts offered. Two is the shortest thing that is still a parlay; past
# four the price looks exciting and the probability is doing all the work in
# the other direction, so showing more would be flattering the format.
PARLAY_LEG_COUNTS = (2, 3, 4)


def _price_ticket(legs: list[ParlayLeg]) -> ParlayTicket:
    """
    One ticket, priced end to end.

    Three numbers that a parlay page usually shows one of. The offered price,
    the fair price the no-vig legs imply, and the gap between them — which is
    the book's hold, and it compounds with every leg. A four-leg ticket at
    -110 a side keeps far more than four times a single bet's hold, and that
    is the single most important thing about the format.
    """
    dec = 1.0
    fair_dec = 1.0
    model_p = 1.0
    for leg in legs:
        dec *= leg.decimal_odds
        model_p *= leg.model_prob
        if leg.market_prob > 0:
            fair_dec *= 1.0 / leg.market_prob

    implied = 1.0 / dec if dec > 0 else 0.0
    ev = model_p * dec - 1.0
    vig = ((fair_dec - dec) / fair_dec * 100.0) if fair_dec > 0 else 0.0

    return ParlayTicket(
        leg_count=len(legs),
        legs=legs,
        model_prob=round(model_p, 4),
        decimal_odds=round(dec, 2),
        american_odds=_american_from_decimal(dec),
        implied_prob=round(implied, 4),
        edge_pp=round((model_p - implied) * 100, 1),
        ev_per_unit=round(ev, 3),
        payout_per_unit=round(dec - 1.0, 2),
        vig_pct=round(max(vig, 0.0), 1),
        fair_decimal_odds=round(fair_dec, 2),
    )


INDEPENDENCE_NOTE = (
    "One leg per game. That is the standard way to keep legs close to "
    "independent, and the combined probability below multiplies them as if "
    "they were — it is not a guarantee that they are. Games on the same slate "
    "still share weather, pace and officiating."
)

VIG_NOTE = (
    "A parlay multiplies the book's margin as well as the price. Each ticket "
    "shows the fair price its own legs imply, so the hold is visible rather "
    "than buried in a big American number."
)


@router.get("/best-parlay", response_model=BestParlayResponse, tags=["Predictions"])
async def best_parlay(max_legs: int = 3) -> BestParlayResponse:
    """
    The model's best-value parlays from the upcoming NFL and college slate.

    Legs are the plays the model both favours to win and prices as value, one
    per game, chosen by expected value. A ticket is offered at each leg count
    so the cost of adding a leg is visible: more price, less probability, and
    more of the book's margin.
    """
    max_legs = max(2, min(max_legs, 5))
    pool = await _scan_parlay_legs()

    if not pool:
        return BestParlayResponse(
            generated_with=(
                "No qualifying value legs on the board right now — the model "
                "only parlays plays it both favours and prices as value."
            ),
            legs=[], leg_count=0, model_prob=0.0, decimal_odds=1.0,
            american_odds=0, implied_prob=0.0, edge_pp=0.0, ev_per_unit=0.0,
            payout_per_unit=0.0, pool=[], tickets=[],
            independence_note=INDEPENDENCE_NOTE, vig_note=VIG_NOTE,
        )

    # The pool is already in EV order, so the best ticket at each length is
    # its first n legs.
    tickets = [
        _price_ticket(pool[:n]) for n in PARLAY_LEG_COUNTS if len(pool) >= n
    ]
    featured = next(
        (t for t in tickets if t.leg_count == max_legs),
        tickets[-1] if tickets else _price_ticket(pool[:1]),
    )

    return BestParlayResponse(
        generated_with=(
            "Legs the model favours to win and prices as value, one per game, "
            "chosen by expected value rather than by the size of the "
            "probability gap"
        ),
        legs=featured.legs,
        leg_count=featured.leg_count,
        model_prob=featured.model_prob,
        decimal_odds=featured.decimal_odds,
        american_odds=featured.american_odds,
        implied_prob=featured.implied_prob,
        edge_pp=featured.edge_pp,
        ev_per_unit=featured.ev_per_unit,
        payout_per_unit=featured.payout_per_unit,
        pool=pool[:8],
        tickets=tickets,
        independence_note=INDEPENDENCE_NOTE,
        vig_note=VIG_NOTE,
    )


# ─── World Cup spotlight for the dashboard ────────────────────────────────────

# Map an ESPN World Cup entrant (display name or abbreviation) to our team.
_WC_NAME_TO_CODE = {t.name.lower(): t.code for t in TEAMS.values()}
_WC_ABBR_ALIASES = {"USA": "USA", "MEX": "MEX", "KOR": "KOR", "NED": "NED"}


def _map_wc_team(name: str, abbr: str) -> Optional[str]:
    """Resolve a live World Cup team to our code by name first, then abbr."""
    if name and name.lower() in _WC_NAME_TO_CODE:
        return _WC_NAME_TO_CODE[name.lower()]
    code = _WC_ABBR_ALIASES.get(abbr.upper(), abbr.upper())
    return code if code in TEAMS else None


async def _wc_model_games() -> list[dict]:
    """
    Real World Cup games from the live ESPN feed (scheduled or in progress),
    each with the model run. Returns [] when nothing is on — we never invent
    fixtures for the front page.
    """
    board = await fetch_scoreboard("wc")
    ledger.grade_board("wc", board.games)
    games: list[dict] = []
    for g in board.games:
        if g.state == "post" or not is_current(g):
            continue
        home = _map_wc_team(g.home, g.home_abbr)
        away = _map_wc_team(g.away, g.away_abbr)
        if not (home and away and home != away):
            continue
        ht, at = get_team(home), get_team(away)
        r = predict_match(
            home, away,
            ratings.adjust("wc", home, ht.elo),
            ratings.adjust("wc", away, at.elo),
            neutral=True,
        )
        b = r.blended_probs
        games.append({
            "id": g.event_id, "kickoff": g.kickoff, "state": g.state, "detail": g.detail,
            "home": {"code": ht.code, "name": ht.name, "flag": ht.flag},
            "away": {"code": at.code, "name": at.name, "flag": at.flag},
            "home_score": g.home_score, "away_score": g.away_score,
            "home_win": b.home_win, "draw": b.draw, "away_win": b.away_win,
            "expected_scoreline": list(r.totals.expected_scoreline),
            "over_2_5": r.totals.over_2_5,
        })
    return games


@router.get("/soccer/upcoming", tags=["Predictions"])
async def soccer_upcoming(limit: int = 8) -> dict:
    """
    Real, scheduled/live World Cup games (from the ESPN feed) with the model
    already run. Empty when no World Cup games are actually on — the front page
    never shows invented fixtures.
    """
    games = sorted(await _wc_model_games(), key=lambda x: (x["state"] != "in", x["kickoff"]))
    return {"generated_with": "Dixon-Coles model on live ESPN fixtures", "games": games[:limit]}


# ─── Track record ─────────────────────────────────────────────────────────────

@router.get("/accuracy", tags=["Track record"])
def accuracy() -> dict:
    """
    The verifiable track record: every mapped pre-game prediction is
    snapshotted (model + book + crowd at the same instant) and auto-graded
    when the game goes final. Brier scores head-to-head on identical games.
    """
    try:
        ratings.reconcile()
    except Exception as exc:
        # Reconciling ratings is bookkeeping. It must not be able to stop the
        # page whose entire job is showing the record.
        log.warning("ratings reconcile failed on /accuracy: %s", type(exc).__name__)
    return {
        **ledger.accuracy_summary(),
        "performance": ledger.performance(),
        "recent": ledger.recent_graded(25),
    }


@router.get("/ratings/{league}/form", tags=["Track record"])
def ratings_form(league: str) -> dict:
    """
    How much recent results have moved each team's rating off its static prior
    (Elo points). Positive = playing above its baseline, negative = below.
    """
    league = league.lower()
    ratings.reconcile()
    rows = [r for r in ratings.standings(league) if abs(r["delta"]) >= 0.05]
    for r in rows:
        r["delta"] = round(r["delta"], 1)
    return {"league": league, "teams": rows}


# ─── Rankings ─────────────────────────────────────────────────────────────────

@router.get("/rankings/soccer", response_model=RankingsResponse, tags=["Rankings"])
def soccer_rankings() -> RankingsResponse:
    teams = [
        RankedTeam(
            rank=i + 1, code=t.code, name=t.name, flag=t.flag,
            elo=t.elo, group=t.group,
        )
        for i, t in enumerate(all_teams_sorted())
    ]
    return RankingsResponse(sport="soccer", teams=teams)


@router.get("/rankings/nfl", response_model=RankingsResponse, tags=["Rankings"])
def nfl_rankings() -> RankingsResponse:
    teams = [
        RankedTeam(
            rank=i + 1, code=t.code, name=f"{t.city} {t.name}",
            flag=t.flag, elo=t.elo, conference=t.conference,
        )
        for i, t in enumerate(all_nfl_teams_sorted())
    ]
    return RankingsResponse(sport="nfl", teams=teams)


# ─── Fixtures ─────────────────────────────────────────────────────────────────

@router.get("/fixtures/r16", tags=["Fixtures"])
def get_r16_fixtures() -> list[dict]:
    out = []
    for f in R16_FIXTURES:
        try:
            ht = get_team(f.home)
            at = get_team(f.away)
        except KeyError:
            continue
        out.append({
            "id": f.id,
            "stage": f.stage,
            "home": {"code": f.home, "name": ht.name, "flag": ht.flag, "elo": ht.elo},
            "away": {"code": f.away, "name": at.name, "flag": at.flag, "elo": at.elo},
            "venue": f.venue,
            "kickoff": f.kickoff,
            "sr_home_win": f.sr_home_win,
            "sr_draw": f.sr_draw,
            "sr_away_win": f.sr_away_win,
        })
    return out
