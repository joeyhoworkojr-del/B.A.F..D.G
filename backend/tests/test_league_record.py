"""
Each league's record, kept apart from the others.

The weighting the board publishes rests on which league the model is actually
doing better in, and a single blended record cannot answer that. It also used
to be answered by a fixed sentence: the NFL quoted a backtest, and every other
league said "not backtested … unknown rather than good or bad". A full college
season has since been graded, so that sentence became a false claim about the
product's own evidence while hundreds of college results sat in the ledger.

These pin the split, and that the page reports what the ledger holds.
"""
from __future__ import annotations

import pytest

from src.track import ledger


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("LEDGER_PATH", str(tmp_path / "leagues.db"))
    ledger.reset()
    yield
    ledger.reset()


def _version():
    from src.api.routes.predictions import MODEL_VERSION
    return MODEL_VERSION


def graded_game(event, league, *, spread, side, home_score, away_score,
                closing=None):
    """One pre-game snapshot, optionally moved, then graded."""
    ledger.record_pregame(
        event_id=event, league=league, kickoff="2026-11-07T17:00Z",
        home="Home Team", away="Away Team",
        model_home_prob=0.60, model_total=48.0,
        book_home_prob=None, market_spread=spread, market_total=44.0,
        home_code="HOM", away_code="AWY",
        consensus_home_prob=0.60, model_version=_version(),
        pick_spread_side=side, pick_total_side="over",
    )
    if closing is not None:
        # A second snapshot moves `market_spread`; grading freezes it as the
        # close, which is where closing line value comes from.
        ledger.record_pregame(
            event_id=event, league=league, kickoff="2026-11-07T17:00Z",
            home="Home Team", away="Away Team",
            model_home_prob=0.60, model_total=48.0,
            book_home_prob=None, market_spread=closing, market_total=44.0,
            home_code="HOM", away_code="AWY",
            consensus_home_prob=0.60, model_version=_version(),
            pick_spread_side=side, pick_total_side="over",
        )
    ledger.grade(event, home_score=home_score, away_score=away_score)


def test_each_league_gets_its_own_spread_record():
    # College: home laying 3.5 and winning by 10 — covered.
    graded_game("ncaaf:1", "ncaaf", spread=-3.5, side="home",
                home_score=31, away_score=21)
    graded_game("ncaaf:2", "ncaaf", spread=-3.5, side="home",
                home_score=24, away_score=20)      # won by 4, covered
    # NFL: same bet, lost by 3 — did not cover.
    graded_game("nfl:1", "nfl", spread=-3.5, side="home",
                home_score=17, away_score=20)

    by_league = ledger.performance()["by_league"]
    assert by_league["ncaaf"]["ats"]["wins"] == 2
    assert by_league["ncaaf"]["ats"]["losses"] == 0
    assert by_league["nfl"]["ats"]["wins"] == 0
    assert by_league["nfl"]["ats"]["losses"] == 1


def test_one_league_doing_badly_is_not_averaged_away_by_another():
    """The whole point: a blended 50% hides a good league and a bad one."""
    for i in range(4):
        graded_game(f"ncaaf:{i}", "ncaaf", spread=-3.5, side="home",
                    home_score=31, away_score=21)
    for i in range(4):
        graded_game(f"nfl:{i}", "nfl", spread=-3.5, side="home",
                    home_score=17, away_score=20)

    perf = ledger.performance()
    assert perf["ats"]["win_rate"] == 0.5                 # the blended figure
    assert perf["by_league"]["ncaaf"]["ats"]["win_rate"] == 1.0
    assert perf["by_league"]["nfl"]["ats"]["win_rate"] == 0.0


def test_closing_line_value_is_tracked_per_league():
    # Took the home side at -3.5 and the line moved to -5.0: 1.5 points in hand.
    graded_game("ncaaf:1", "ncaaf", spread=-3.5, side="home",
                home_score=31, away_score=21, closing=-5.0)
    entry = ledger.performance()["by_league"]["ncaaf"]
    assert entry["clv_tracked"] == 1
    assert entry["clv_beat_close"] == 1
    assert entry["avg_clv_points"] == 1.5


def test_the_failure_path_carries_the_same_shape_as_the_success_path():
    """A caller reading `by_league` must not have to handle its absence."""
    assert "by_league" in ledger._EMPTY_PERFORMANCE


# ─── What the board says about a league ──────────────────────────────────────

def test_a_college_season_on_file_is_no_longer_called_unmeasured():
    from src.api.routes import predictions

    for i in range(3):
        graded_game(f"ncaaf:{i}", "ncaaf", spread=-3.5, side="home",
                    home_score=31, away_score=21)

    note = predictions._validation_note("ncaaf")
    assert note["measured"] is True
    assert note["games"] == 3
    assert "not backtested" not in note["note"].lower()
    # Accuracy is not the same claim as beating a book, and the ledger holds no
    # college closing price to score one against.
    assert note["beats_market"] is None
    assert "unmeasured" in note["note"]


def test_a_league_with_nothing_graded_still_says_so_plainly():
    from src.api.routes import predictions

    note = predictions._validation_note("ncaaf")
    assert note["measured"] is False
    assert note["games"] == 0
    assert "not backtested" in note["note"].lower()


def test_the_nfl_note_keeps_the_backtest_and_adds_the_season():
    from src.api.routes import predictions

    graded_game("nfl:1", "nfl", spread=-3.5, side="home",
                home_score=31, away_score=21)
    note = predictions._validation_note("nfl")
    assert note["beats_market"] is False          # measured twice now
    assert "750" in note["note"]
    assert "1 graded NFL games" in note["note"]
    assert note["games"] == 751
