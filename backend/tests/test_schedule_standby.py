"""
A second source for the NFL board, for when ESPN will not answer.

Everything on this board has run on one keyless feed, and twice it has
withdrawn: a 400 on ranged queries in October, and in December a flat 403 on
every endpoint — news included — from the machine the API runs on, while the
same URLs were served normally from elsewhere. Headers and query shapes are
guesses at why that happened. A second source is not a guess.

nflverse publishes the schedule from a host with nothing to do with ESPN's
edge, carrying ESPN's own event ids so the rest of the product keeps working
across the switch. Two things it cannot do: live, and unplayed. There is no
clock and no in-game score, and the betting columns are a record rather than a
quote — filled in after a game is done, so upcoming fixtures arrive blank.
These pin all of that: that it takes over, that it does not pretend to be
live, and that it does not present a schedule with no prices on it as a board
you could bet into.
"""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import httpx
import pytest

from src.ingest import espn, nfl_schedule


def _refused():
    """An ESPN client that refuses everything, as production's does."""
    class Refused:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k):
            req = httpx.Request("GET", "https://site.api.espn.com/x")
            raise httpx.HTTPStatusError(
                "403 Forbidden", request=req,
                response=httpx.Response(403, request=req))
    return lambda **k: Refused()



# Dates relative to today, not written down. The first version of this file
# hardcoded the week of 2026-12-24; a week later those games were in the past,
# every window query returned nothing, and two tests failed for reasons that
# had nothing to do with the standby. A fixture that expires is a fixture that
# will fail on a day nobody is looking at it.
TOMORROW = date.today() + timedelta(days=1)
DAY_AFTER = date.today() + timedelta(days=2)
LAST_WEEK = date.today() - timedelta(days=7)


def _d(day: date) -> str:
    return day.isoformat()

ROWS = [
    # Home favoured: nflverse writes +3.5, the book quotes CHI -3.5, and the
    # moneylines agree (CHI -184 is the favourite).
    {"season": "2026", "gameday": _d(DAY_AFTER), "gametime": "13:00",
     "away_team": "GB", "home_team": "CHI", "away_score": "", "home_score": "",
     "spread_line": "3.5", "total_line": "48.5",
     "away_moneyline": "154", "home_moneyline": "-184", "espn": "401873141"},
    # Away favoured: nflverse writes -7, the book quotes HOU -7, HOU -362.
    {"season": "2026", "gameday": _d(TOMORROW), "gametime": "20:15",
     "away_team": "HOU", "home_team": "PHI", "away_score": "", "home_score": "",
     "spread_line": "-7", "total_line": "36.5",
     "away_moneyline": "-362", "home_moneyline": "289", "espn": "401873140"},
    # Played.
    {"season": "2026", "gameday": _d(LAST_WEEK), "gametime": "20:15",
     "away_team": "MIN", "home_team": "NE", "away_score": "10", "home_score": "9",
     "spread_line": "2.5", "total_line": "41.5",
     "away_moneyline": "120", "home_moneyline": "-142", "espn": "401873100"},
]


@pytest.fixture(autouse=True)
def _standby_rows():
    async def loaded():
        return ROWS, "ok"
    nfl_schedule.reset_cache()
    with patch.object(nfl_schedule, "_load_games", loaded):
        yield
    nfl_schedule.reset_cache()


# ─── The convention that would invert every recommendation ───────────────────

def test_the_spread_is_flipped_into_the_books_convention():
    """
    nflverse writes the spread from the home team's point of view: positive
    means the home team is favoured. A sportsbook quotes the line the home team
    is *laying*, so the same game is +3.5 in one convention and -3.5 in the
    other. Getting this backwards inverts every pick on the board, so it is
    checked against the moneylines, which cannot be flipped by accident.
    """
    home_favoured = nfl_schedule.to_live_game(ROWS[0])
    assert home_favoured.market_home_ml == -184      # CHI is the favourite...
    assert home_favoured.market_spread == -3.5       # ...so CHI lays the points
    assert home_favoured.market_details == "CHI -3.5"

    away_favoured = nfl_schedule.to_live_game(ROWS[1])
    assert away_favoured.market_away_ml == -362      # HOU is the favourite...
    assert away_favoured.market_spread == 7.0        # ...so PHI, at home, gets 7
    assert away_favoured.market_details == "HOU -7"


def test_kickoff_is_read_as_eastern_and_published_as_utc():
    game = nfl_schedule.to_live_game(ROWS[0])        # 13:00 ET on 25 Dec
    assert game.kickoff == f"{_d(DAY_AFTER)}T18:00:00Z"


def test_espns_own_event_id_is_carried_across():
    """Without this the switch would orphan every game page, chat room and
    ledger row for the games it covers."""
    assert nfl_schedule.to_live_game(ROWS[0]).event_id == "401873141"


def test_a_row_without_an_espn_id_still_gets_a_stable_one():
    row = dict(ROWS[0], espn="")
    assert nfl_schedule.to_live_game(row).event_id == "nflverse:2026-GB-CHI"


def test_a_finished_game_carries_its_score_and_never_reads_as_live():
    game = nfl_schedule.to_live_game(ROWS[2])
    assert (game.away_score, game.home_score) == (10, 9)
    assert game.state == "post"


def test_no_game_from_this_source_is_ever_reported_as_in_progress():
    """There is no clock in this file. A game that has kicked off but has not
    been republished reads as not started, which is thin — a live card built
    from it would be a fiction."""
    games = [nfl_schedule.to_live_game(r) for r in ROWS]
    assert all(g.state != "in" for g in games)


# ─── Taking over from a refused feed ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_nfl_board_survives_espn_refusing_everything():
    with patch.object(espn, "espn_client", _refused()):
        board = await espn.fetch_upcoming("nfl", days=8)

    assert board.ok is True
    assert len(board.games) == 2                    # the two unplayed games
    assert "nflverse" in board.source
    # The limitation travels with the data rather than being left to the page.
    assert "no live clock" in board.source
    assert {g.event_id for g in board.games} == {"401873140", "401873141"}


@pytest.mark.asyncio
async def test_the_diagnosis_records_that_the_standby_answered():
    with patch.object(espn, "espn_client", _refused()):
        await espn.fetch_upcoming("nfl", days=8)

    report = espn.fetch_report()["upcoming:nfl"]
    assert report["ok"] is True
    assert "standby" in report["query"]
    # ESPN's own failure is still on the record: a board that quietly works
    # off the standby for a month is a thing we would want to know about.
    assert "HTTPStatusError" in report["error"]


@pytest.mark.asyncio
async def test_college_has_no_standby_and_still_reports_the_feed_as_down():
    """There is no keyless college schedule with lines to fall back to, and
    saying the board is fine when it is empty would be the worse answer."""
    with patch.object(espn, "espn_client", _refused()):
        board = await espn.fetch_upcoming("ncaaf", days=8)

    assert board.ok is False
    assert board.games == []
    assert "ESPN" in board.source


@pytest.mark.asyncio
async def test_both_sources_failing_is_reported_as_down_not_empty():
    async def nothing():
        return [], "request failed: ConnectError"

    with patch.object(nfl_schedule, "_load_games", nothing):
        with patch.object(espn, "espn_client", _refused()):
            board = await espn.fetch_upcoming("nfl", days=8)

    assert board.ok is False
    assert board.games == []


@pytest.mark.asyncio
async def test_a_working_feed_does_not_reach_for_the_standby():
    """The standby is for the failure, not the normal path: ESPN carries a
    live clock and this does not, so it must not be preferred."""
    calls = {"n": 0}

    async def counted():
        calls["n"] += 1
        return ROWS, "ok"

    event = {
        "id": "1",
        "date": f"{date.today():%Y-%m-%d}T17:00Z",
        "status": {"type": {"state": "pre", "shortDetail": "Sun 1:00 PM"}},
        "competitions": [{"competitors": [
            {"homeAway": "home", "score": "0",
             "team": {"id": "BUF", "abbreviation": "BUF",
                      "displayName": "BUF", "logo": ""}},
            {"homeAway": "away", "score": "0",
             "team": {"id": "KC", "abbreviation": "KC",
                      "displayName": "KC", "logo": ""}},
        ]}],
    }

    class Serving:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k):
            class R:
                def raise_for_status(self): pass
                def json(self): return {"events": [event]}
            return R()

    with patch.object(nfl_schedule, "_load_games", counted):
        with patch.object(espn, "espn_client", lambda **k: Serving()):
            board = await espn.fetch_upcoming("nfl", days=8)

    assert board.ok and len(board.games) == 1
    assert calls["n"] == 0, "the standby was consulted while ESPN was working"


# ─── The shape the live file actually has for games not yet played ───────────

# Recorded from raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv
# on 2026-12-23: every one of the sixteen games in the week beginning 12-24 had
# empty betting columns. ROWS above fills them in, which is why the standby
# looked fully working in testing and arrived on production as a board of
# games with no spread, total or moneyline on any of them. The fixture was
# kinder than the feed.
UNPRICED_ROWS = [
    {"season": "2026", "gameday": _d(TOMORROW), "gametime": "20:15",
     "away_team": "HOU", "home_team": "PHI", "away_score": "", "home_score": "",
     "spread_line": "", "total_line": "",
     "away_moneyline": "", "home_moneyline": "", "espn": "401873140"},
    {"season": "2026", "gameday": _d(DAY_AFTER), "gametime": "13:00",
     "away_team": "GB", "home_team": "CHI", "away_score": "", "home_score": "",
     "spread_line": "", "total_line": "",
     "away_moneyline": "", "home_moneyline": "", "espn": "401873141"},
]


@pytest.mark.asyncio
async def test_a_schedule_with_no_lines_says_so_rather_than_looking_priced():
    """
    The games are real and worth showing; the absence of a price is not a
    detail to leave the page to discover. A board of blanks with a confident
    source line underneath it is the failure this records.
    """
    async def unpriced():
        return UNPRICED_ROWS, "ok"

    nfl_schedule.reset_cache()
    with patch.object(nfl_schedule, "_load_games", unpriced):
        games, note = await nfl_schedule.fetch_window(TOMORROW, DAY_AFTER)

    assert len(games) == 2, "the games themselves must still come through"
    assert all(g.market_spread is None for g in games)
    assert all(g.market_over_under is None for g in games)
    assert "no betting lines" in note


@pytest.mark.asyncio
async def test_a_priced_window_is_not_labelled_unpriced():
    """The note must distinguish the two, or it tells the page nothing."""
    games, note = await nfl_schedule.fetch_window(TOMORROW, DAY_AFTER)

    assert len(games) == 2
    assert any(g.market_spread is not None for g in games)
    assert "no betting lines" not in note


def test_the_board_names_the_missing_lines_in_its_source_line():
    # Whatever else it says, a reader must be able to see from the source line
    # alone why there is nothing to bet into.
    assert "no betting lines" in espn.STANDBY_SOURCE
