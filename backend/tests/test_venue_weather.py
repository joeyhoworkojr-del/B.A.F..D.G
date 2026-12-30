"""
Weather at the venue, for the hour the game kicks off.

Two things were wrong at once, and bowl season showed both.

The feed was asked for `current` — the weather over the stadium at the moment
the page was built. For a Friday bowl rendered on a Wednesday that is two days
early, and a dry Wednesday in Pasadena says nothing about a wet Friday. Every
weather adjustment to a total was computed from the wrong hour.

And it was keyed off the home team's stadium, which a neutral site makes
meaningless: the Rose Bowl is nobody's home ground. The old code knew this and
dealt with it by skipping weather for neutral sites entirely, so every bowl
game — the whole postseason — had no weather at all. College was excluded
twice over, having no stadium table of its own either.

ESPN publishes a venue id, name, city and indoor flag on every competition,
which is the right key for both problems. The fixture below is a real Rose
Bowl event recorded from the college feed, with only its kickoff moved so the
test does not expire once the game is played.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src.ingest import espn, weather
from src.predict.adjustments import nfl_weather_adjustments

# Kickoff kept a few days out so it stays inside the forecast window.
KICKOFF = (datetime.now(timezone.utc) + timedelta(days=3)).replace(
    minute=0, second=0, microsecond=0)
KICKOFF_ISO = KICKOFF.strftime("%Y-%m-%dT%H:%M") + "Z"

# Recorded from ESPN's college-football scoreboard: venue id 1056, neutral
# site, outdoors. Trimmed to the fields the parser reads.
ROSE_BOWL_EVENT = {
    "id": "401874321",
    "date": KICKOFF_ISO,
    "name": "Texas Longhorns at Wake Forest Demon Deacons",
    "shortName": "TEX VS WAKE",
    "status": {"type": {"state": "pre", "detail": "Fri 5:00 PM PT"}},
    "competitions": [{
        "id": "401874321",
        "date": KICKOFF_ISO,
        "neutralSite": True,
        "venue": {
            "id": "1056",
            "fullName": "Rose Bowl",
            "address": {"city": "Pasadena", "state": "CA", "country": "USA"},
            "indoor": False,
        },
        "competitors": [
            {"homeAway": "home", "score": None,
             "team": {"displayName": "Wake Forest Demon Deacons",
                      "abbreviation": "WAKE"}},
            {"homeAway": "away", "score": None,
             "team": {"displayName": "Texas Longhorns",
                      "abbreviation": "TEX"}},
        ],
    }],
}


def _hourly(rain_at: datetime):
    """A forecast that is calm and dry except for one wet, windy hour."""
    times, temps, probs, winds, codes = [], [], [], [], []
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for h in range(24 * 7):
        when = start + timedelta(hours=h)
        times.append(when.strftime("%Y-%m-%dT%H:%M"))
        wet = when == rain_at.astimezone(timezone.utc).replace(tzinfo=timezone.utc)
        temps.append(11.0 if wet else 21.0)
        probs.append(95 if wet else 0)
        winds.append(34.0 if wet else 3.0)
        codes.append(65 if wet else 0)          # 65 = heavy rain
    return {"time": times, "temperature_2m": temps,
            "precipitation_probability": probs,
            "precipitation": [0.0] * len(times),
            "wind_speed_10m": winds, "weather_code": codes}


def _feed(payload, record=None):
    class Resp:
        def raise_for_status(self): pass
        def json(self): return payload

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None):
            if record is not None:
                record.append(params or {})
            return Resp()

    return patch.object(weather.httpx, "AsyncClient", lambda **k: Client())


@pytest.fixture(autouse=True)
def _clear():
    weather._forecast_cache.clear()
    yield
    weather._forecast_cache.clear()


# ─── What the parser was throwing away ───────────────────────────────────────

def test_the_venue_and_neutral_flag_survive_parsing():
    g = espn._parse_event("ncaaf", ROSE_BOWL_EVENT)
    assert g is not None
    assert g.venue_id == "1056"
    assert g.venue_name == "Rose Bowl"
    assert g.venue_city == "Pasadena"
    assert g.venue_indoor is False
    assert g.neutral_site is True


# ─── The hour, which is the whole point ──────────────────────────────────────

@pytest.mark.asyncio
async def test_the_forecast_is_read_from_the_kickoff_hour_not_from_now():
    asked: list[dict] = []
    with _feed({"hourly": _hourly(KICKOFF)}, record=asked):
        report = await weather.forecast_for_venue(
            "1056", KICKOFF_ISO, venue_name="Rose Bowl")

    assert report is not None
    # Dry and calm in every hour but kickoff. Reading "now" would return 21C
    # and no rain, which is the bug this replaces.
    assert report.condition == "Heavy rain"
    assert report.precipitation_prob == 95
    assert report.temperature_c == 11.0
    assert "hourly" in asked[0]
    assert "current" not in asked[0]


@pytest.mark.asyncio
async def test_a_dry_kickoff_is_not_reported_as_wet_because_it_rains_later():
    """The nearest hour is not good enough if it is the wrong hour."""
    with _feed({"hourly": _hourly(KICKOFF + timedelta(hours=6))}):
        report = await weather.forecast_for_venue(
            "1056", KICKOFF_ISO, venue_name="Rose Bowl")

    assert report is not None
    assert report.precipitation_prob == 0
    assert report.condition == "Clear"


@pytest.mark.asyncio
async def test_heavy_rain_at_kickoff_moves_the_total():
    with _feed({"hourly": _hourly(KICKOFF)}):
        report = await weather.forecast_for_venue(
            "1056", KICKOFF_ISO, venue_name="Rose Bowl")

    labels = [a.label for a in nfl_weather_adjustments(report)]
    assert labels, "a wet, windy kickoff must reach the model"
    assert any("rain" in l.lower() or "weather" in l.lower() for l in labels)


# ─── Refusing to invent what it does not have ────────────────────────────────

@pytest.mark.asyncio
async def test_an_unknown_venue_yields_nothing_rather_than_a_guess():
    with _feed({"hourly": _hourly(KICKOFF)}):
        assert await weather.forecast_for_venue(
            "999999", KICKOFF_ISO, venue_name="Somewhere") is None


@pytest.mark.asyncio
async def test_a_kickoff_beyond_the_forecast_window_is_not_filled_in():
    far = (datetime.now(timezone.utc) + timedelta(days=40)).strftime("%Y-%m-%dT%H:%M") + "Z"
    with _feed({"hourly": _hourly(KICKOFF)}):
        assert await weather.forecast_for_venue("1056", far) is None
    assert weather.status()["last_success"] is False


@pytest.mark.asyncio
async def test_a_rate_limited_feed_is_recorded_rather_than_silently_dropped():
    """
    Open-Meteo answers 200 with an error body when it rate limits by IP —
    which is exactly what it did while this was being written. Treating that
    as a successful fetch would leave a dead feed looking healthy.
    """
    with _feed({"error": True, "reason": "Daily API request limit exceeded."}):
        assert await weather.forecast_for_venue(
            "1056", KICKOFF_ISO, venue_name="Rose Bowl") is None

    status = weather.status()
    assert status["last_success"] is False
    assert "limit" in status["last_error"].lower()


@pytest.mark.asyncio
async def test_an_indoor_venue_reports_but_does_not_adjust():
    with _feed({"hourly": _hourly(KICKOFF)}):
        report = await weather.forecast_for_venue(
            "3493", KICKOFF_ISO, venue_name="Caesars Superdome", is_indoor=True)

    assert report is not None and report.is_indoor is True
    assert nfl_weather_adjustments(report) == []


def test_every_bowl_venue_in_the_table_has_a_plausible_fix():
    for vid, (lat, lon) in weather.VENUE_COORDS_BY_ESPN_ID.items():
        assert -90 <= lat <= 90, vid
        assert -180 <= lon <= 180, vid
        # Every venue in this table is in North America or the Caribbean.
        assert 15 <= lat <= 65, f"{vid} latitude looks wrong"
        assert -170 <= lon <= -60, f"{vid} longitude looks wrong"


# ─── The older path reports itself too ───────────────────────────────────────

@pytest.mark.asyncio
async def test_the_home_stadium_path_records_its_failures():
    """
    NFL games fall back to the home-stadium lookup, which had no telemetry at
    all. Production ran it on sixteen games, got None on every one, and said
    nothing — the board simply had no weather and no reason given.
    """
    class Boom:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k):
            raise RuntimeError("connection refused")

    weather._weather_cache.clear()
    with patch.object(weather.httpx, "AsyncClient", lambda **k: Boom()):
        assert await weather.fetch_gridiron_weather("nfl", "BUF") is None

    status = weather.status()
    assert status["last_success"] is False
    assert "connection refused" in status["last_error"]


@pytest.mark.asyncio
async def test_the_home_stadium_path_records_a_rate_limit_as_a_failure():
    weather._weather_cache.clear()
    with _feed({"error": True, "reason": "Daily API request limit exceeded."}):
        assert await weather.fetch_gridiron_weather("nfl", "BUF") is None
    assert weather.status()["last_success"] is False
    assert "limit" in weather.status()["last_error"].lower()


# ─── The board has to show it, or nobody can see it ──────────────────────────

@pytest.mark.asyncio
async def test_the_board_carries_the_forecast_and_not_only_its_adjustments():
    """
    Mild weather produces no adjustment, so `conditions: []` says nothing
    about whether the forecast was read. Production had sixteen games in that
    state and the only way to tell the difference was a telemetry field on
    another endpoint. The report belongs on the game.
    """
    from src.api.routes import predictions as pred_mod
    from src.api.schemas import NFLPredictRequest

    mild = weather.WeatherReport(
        venue="Lambeau Field", temperature_c=4.0, temperature_f=39.2,
        precipitation_prob=5, wind_speed_kmh=6.0, condition="Clear",
        wmo_code=0,
    )

    async def stub(*a, **k):
        return mild

    with patch.object(pred_mod, "fetch_gridiron_weather", stub):
        out = await pred_mod._predict_gridiron(
            NFLPredictRequest(home="GB", away="HOU"), "nfl")

    # No adjustment from calm, mild conditions — and yet the forecast is there.
    assert out.conditions == [] or all(
        "wind" not in c.label.lower() for c in out.conditions)
    assert out.weather is not None
    assert out.weather.condition == "Clear"
