"""
Live weather fetching via Open-Meteo (https://open-meteo.com).

Completely free, no API key required. Updates hourly.
Provides: temperature, precipitation probability, wind speed, weather condition.

Venue coordinates for all 2026 World Cup stadiums are pre-seeded.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Optional

import httpx

log = logging.getLogger(__name__)

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# Fetch cache: (lat, lon) → (monotonic timestamp, report)
CACHE_TTL_SECONDS = 900.0
_weather_cache: dict[tuple[float, float], tuple[float, "WeatherReport"]] = {}
# Kickoff forecasts, keyed by place *and* the hour being asked about: two
# games at one venue on different days are different questions.
_forecast_cache: dict[tuple[float, float, str], tuple[float, "WeatherReport"]] = {}

# WMO weather code → human label (subset)
WMO_CODES: dict[int, str] = {
    0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Icy fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow",
    80: "Light showers", 81: "Showers", 82: "Heavy showers",
    95: "Thunderstorm", 96: "Thunderstorm + hail",
}

# ── Venues, keyed by ESPN's own venue id ────────────────────────────────────
#
# Bowl season is played almost entirely at neutral sites, and a neutral site
# breaks every assumption the team-code tables below make: the Rose Bowl is
# not the home stadium of either team in it, so looking weather up by the
# nominal home team returns conditions a continent away, which is worse than
# returning nothing. ESPN publishes a venue id, name, city and an `indoor`
# flag on every competition, so the venue is the thing to key on.
#
# These ids and names were read from the live college feed rather than typed
# from memory; the coordinates are stadium- or city-level, which is all a
# weather forecast resolves to anyway. A venue missing from this table yields
# no weather and says so, rather than being guessed at.
VENUE_COORDS_BY_ESPN_ID: dict[str, tuple[float, float]] = {
    "1056": (34.1613, -118.1676),   # Rose Bowl, Pasadena CA
    "3493": (29.9511, -90.0812),    # Caesars Superdome, New Orleans LA
    "3604": (29.4169, -98.4791),    # Alamodome, San Antonio TX
    "3616": (32.7098, -97.3684),    # Amon G. Carter Stadium, Fort Worth TX
    "3619": (32.2226, -110.9747),   # Casino Del Sol Stadium, Tucson AZ
    "3628": (35.2258, -80.8528),    # Bank of America Stadium, Charlotte NC
    "3652": (28.6077, -81.1924),    # Acrisure Bounce House, Orlando FL
    "3653": (43.6031, -116.1956),   # Albertsons Stadium, Boise ID
    "3654": (33.7930, -79.0130),    # Brooks Stadium, Conway SC
    "3687": (32.7473, -97.0945),    # AT&T Stadium, Arlington TX
    "3689": (32.3668, -86.2928),    # Cramton Bowl, Montgomery AL
    "3712": (30.3239, -81.6373),    # EverBank Stadium, Jacksonville FL
    "3715": (26.3717, -80.1017),    # Flagler Credit Union Stadium, Boca Raton FL
    "3735": (32.8396, -96.7836),    # Gerald J. Ford Stadium, Dallas TX
    "3766": (32.4752, -93.7960),    # Independence Stadium, Shreveport LA
    "3801": (40.2577, -111.6544),   # LaVell Edwards Stadium, Provo UT
    "3805": (35.1211, -89.9430),    # Simmons Bank Liberty Stadium, Memphis TN
    "3810": (36.1665, -86.7713),    # Nissan Stadium, Nashville TN
    "3852": (38.9847, -76.5050),    # Navy-Marine Corps Memorial, Annapolis MD
    "3853": (35.9550, -83.9250),    # Neyland Stadium, Knoxville TN
    "3886": (27.9759, -82.5033),    # Raymond James Stadium, Tampa FL
    "3891": (29.6847, -95.4107),    # NRG Stadium, Houston TX
    "3910": (30.2837, -97.7325),    # DKR-Texas Memorial Stadium, Austin TX
    "3946": (31.7724, -106.5063),   # Sun Bowl, El Paso TX
    "3947": (33.4265, -111.9325),   # Mountain America Stadium, Tempe AZ
    "3948": (25.9580, -80.2389),    # Hard Rock Stadium, Miami Gardens FL
    "3970": (33.5276, -112.2626),   # State Farm Stadium, Glendale AZ
    "3971": (35.0674, -106.6256),   # University Stadium, Albuquerque NM
    "4013": (28.5392, -81.4028),    # Camping World Stadium, Orlando FL
    "4102": (40.8296, -73.9262),    # Yankee Stadium, Bronx NY
    "4245": (42.3467, -71.0972),    # Fenway Park, Boston MA
    "4882": (18.4256, -66.0706),    # Hiram Bithorn Stadium, San Juan PR
    "5348": (33.7554, -84.4008),    # Mercedes-Benz Stadium, Atlanta GA
    "5455": (33.0932, -96.8350),    # Ford Center At The Star, Frisco TX
    "6501": (36.0909, -115.1833),   # Allegiant Stadium, Las Vegas NV
    "6526": (30.6954, -88.1839),    # Hancock Whitney Stadium, Mobile AL
    "7220": (21.2969, -157.8171),   # Ching Athletics Complex, Honolulu HI
    "7221": (33.5207, -86.8100),    # Protective Stadium, Birmingham AL
    "7311": (32.7831, -117.1196),   # Snapdragon Stadium, San Diego CA
    "11946": (18.3917, -66.1583),   # Juan Ramon Loubriel Stadium, Bayamon PR
}


# NFL stadium coordinates by home-team code (indoor/fixed-roof teams flagged below)
NFL_STADIUM_COORDS: dict[str, tuple[float, float]] = {
    "BAL": (39.2780, -76.6227), "CIN": (39.0955, -84.5161),
    "CLE": (41.5061, -81.6995), "PIT": (40.4468, -80.0158),
    "HOU": (29.6847, -95.4107), "IND": (39.7601, -86.1639),
    "JAX": (30.3239, -81.6373), "TEN": (36.1665, -86.7713),
    "BUF": (42.7738, -78.7870), "MIA": (25.9580, -80.2389),
    "NE":  (42.0909, -71.2643), "NYJ": (40.8136, -74.0744),
    "KC":  (39.0489, -94.4839), "LAC": (33.9534, -118.3387),
    "LV":  (36.0909, -115.1833), "DEN": (39.7439, -105.0201),
    "CHI": (41.8623, -87.6167), "DET": (42.3400, -83.0456),
    "GB":  (44.5013, -88.0622), "MIN": (44.9738, -93.2575),
    "ATL": (33.7554, -84.4007), "CAR": (35.2258, -80.8528),
    "NO":  (29.9511, -90.0812), "TB":  (27.9759, -82.5033),
    "DAL": (32.7480, -97.0931), "NYG": (40.8136, -74.0744),
    "PHI": (39.9008, -75.1675), "WSH": (38.9077, -76.8645),
    "ARI": (33.5276, -112.2626), "LA": (33.9534, -118.3387),
    "SF":  (37.4032, -121.9698), "SEA": (47.5952, -122.3316),
}

# Teams that play in domes / fixed-roof stadiums — weather never applies
NFL_INDOOR_TEAMS: set[str] = {
    "ATL", "NO", "DET", "MIN", "LV", "LAC", "LA", "ARI", "HOU", "IND", "DAL",
}

# CFL stadium coordinates by home-team code
CFL_STADIUM_COORDS: dict[str, tuple[float, float]] = {
    "SSK": (50.4488, -104.6197),   # Mosaic Stadium, Regina
    "WPG": (49.8077, -97.1433),    # Princess Auto Stadium, Winnipeg
    "BC":  (49.2768, -123.1116),   # BC Place, Vancouver (dome)
    "CGY": (51.0703, -114.1216),   # McMahon Stadium, Calgary
    "EDM": (53.5599, -113.4763),   # Commonwealth Stadium, Edmonton
    "MTL": (45.5100, -73.5800),    # Percival Molson Stadium, Montreal
    "HAM": (43.2521, -79.8300),    # Tim Hortons Field, Hamilton
    "TOR": (43.6332, -79.4179),    # BMO Field, Toronto
    "OTT": (45.3983, -75.6832),    # TD Place, Ottawa
}

CFL_INDOOR_TEAMS: set[str] = {"BC"}   # BC Place has a fixed roof

# MLB ballpark coordinates by team code
MLB_STADIUM_COORDS: dict[str, tuple[float, float]] = {
    "NYY": (40.8296, -73.9262), "BOS": (42.3467, -71.0972),
    "TOR": (43.6414, -79.3894), "TB":  (27.7683, -82.6534),
    "BAL": (39.2839, -76.6217), "DET": (42.3390, -83.0485),
    "CLE": (41.4962, -81.6852), "KC":  (39.0517, -94.4803),
    "MIN": (44.9817, -93.2776), "CHW": (41.8299, -87.6338),
    "HOU": (29.7573, -95.3555), "SEA": (47.5914, -122.3325),
    "TEX": (32.7473, -97.0842), "LAA": (33.8003, -117.8827),
    "ATH": (38.5802, -121.5000), "PHI": (39.9061, -75.1665),
    "NYM": (40.7571, -73.8458), "ATL": (33.8907, -84.4677),
    "WSH": (38.8730, -77.0074), "MIA": (25.7781, -80.2197),
    "MIL": (43.0280, -87.9712), "CHC": (41.9484, -87.6553),
    "STL": (38.6226, -90.1928), "CIN": (39.0975, -84.5061),
    "PIT": (40.4469, -80.0057), "LAD": (34.0739, -118.2400),
    "SD":  (32.7076, -117.1570), "SF": (37.7786, -122.3893),
    "ARI": (33.4455, -112.0667), "COL": (39.7559, -104.9942),
}

# Domes / roofs usually closed — weather doesn't move the total
MLB_INDOOR_TEAMS: set[str] = {"TB", "MIA", "HOU", "TEX", "ARI", "TOR", "MIL"}

# All 2026 World Cup venue coordinates
VENUE_COORDS: dict[str, tuple[float, float]] = {
    "AT&T Stadium, Dallas":            (32.7480,  -97.0931),
    "MetLife Stadium, NJ":             (40.8136,  -74.0744),
    "SoFi Stadium, LA":                (33.9534, -118.3387),
    "Rose Bowl, Pasadena":             (34.1614, -118.1676),
    "Estadio Azteca, CDMX":            (19.3029,  -99.1505),
    "Levi's Stadium, SF":              (37.4032, -121.9698),
    "Hard Rock Stadium, Miami":        (25.9580,  -80.2389),
    "BC Place, Vancouver":             (49.2768, -123.1116),
    "BMO Field, Toronto":              (43.6332,  -79.4179),
    "NRG Stadium, Houston":            (29.6847,  -95.4107),
    "Gillette Stadium, Boston":        (42.0909,  -71.2643),
    "Lincoln Financial Field, Philly": (39.9008,  -75.1675),
    "Mercedes-Benz Stadium, Atlanta":  (33.7554,  -84.4007),
    "State Farm Stadium, Glendale":    (33.5276, -112.2626),
}


@dataclass
class WeatherReport:
    venue: str
    temperature_c: float
    temperature_f: float
    precipitation_prob: int    # 0-100 %
    wind_speed_kmh: float
    condition: str             # human-readable
    wmo_code: int
    is_indoor: bool = False
    source: str = "Open-Meteo"


async def fetch_weather_at(
    lat: float,
    lon: float,
    *,
    venue: str = "",
    is_indoor: bool = False,
) -> Optional[WeatherReport]:
    """Fetch current weather for arbitrary coordinates (15-min cache)."""
    now = time.monotonic()
    cached = _weather_cache.get((lat, lon))
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,precipitation_probability,wind_speed_10m,weather_code",
        "wind_speed_unit": "kmh",
        "timezone": "auto",
    }

    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(OPEN_METEO_URL, params=params)
            resp.raise_for_status()
            data = resp.json()

        # 200 with an error body is how this feed reports a rate limit.
        if data.get("error"):
            raise RuntimeError(str(data.get("reason") or "feed refused the request"))

        current = data["current"]
        temp_c = float(current["temperature_2m"])
        precip = int(current.get("precipitation_probability", 0) or 0)
        wind = float(current.get("wind_speed_10m", 0))
        wmo = int(current.get("weather_code", 0))

        report = WeatherReport(
            venue=venue,
            temperature_c=temp_c,
            temperature_f=temp_c * 9 / 5 + 32,
            precipitation_prob=precip,
            wind_speed_kmh=wind,
            condition=WMO_CODES.get(wmo, f"Code {wmo}"),
            wmo_code=wmo,
            is_indoor=is_indoor,
        )
        _weather_cache[(lat, lon)] = (now, report)
        _record_forecast(True, venue or f"{lat},{lon}")
        return report
    except Exception as exc:  # weather is an enhancement — never break predictions
        log.error("Weather fetch failed for %r: %s", venue, exc)
        # Recorded for the same reason the forecast path records: this call
        # returning None is how a board ends up with no weather on any game,
        # and without a line here that is indistinguishable from a board that
        # was never asked. Production showed exactly that — sixteen games,
        # weather null on every one, and nothing anywhere saying why.
        _record_forecast(False, venue or f"{lat},{lon}", f"{type(exc).__name__}: {exc}"[:160])
        return None


# Forecast telemetry, so the data-sources page can say whether this feed is
# actually answering. It was reporting nothing at all before: no last success,
# no last error, which reads as "fine" and is indistinguishable from a feed
# that has never once worked.
_last_forecast: dict[str, object] = {"ok": None, "error": "", "at": "", "venue": ""}


def _record_forecast(ok: bool, venue: str, error: str = "") -> None:
    _last_forecast.update({
        "ok": ok,
        "error": error,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "venue": venue,
    })


def status() -> dict:
    """Whether the weather feed is answering, for the data-sources page."""
    return {
        "provider": "Open-Meteo",
        "requires_key": False,
        "configured": True,
        "leagues": ["nfl", "ncaaf"],
        "used_for": "stadium weather at kickoff",
        "last_success": bool(_last_forecast.get("ok")),
        "last_error": _last_forecast.get("error") or "",
        "last_attempt_at": _last_forecast.get("at") or "",
        "last_venue": _last_forecast.get("venue") or "",
        "note": (
            "Hourly forecast for the hour a game kicks off, not the weather "
            "at the moment the page is built. Open-Meteo is keyless but rate "
            "limits by IP, and a refusal is reported here rather than quietly "
            "dropping the adjustment."
        ),
    }


def _hour_index(times: list[str], kickoff: datetime) -> Optional[int]:
    """
    The forecast hour closest to kickoff, or None if the feed does not reach
    that far. Open-Meteo returns naive local-or-UTC stamps depending on the
    timezone parameter; these are requested in UTC so they compare directly.
    """
    best, best_gap = None, None
    for i, raw in enumerate(times):
        try:
            when = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        gap = abs((when - kickoff).total_seconds())
        if best_gap is None or gap < best_gap:
            best, best_gap = i, gap
    # More than 90 minutes from any published hour means the kickoff is
    # outside the forecast window, not that the nearest hour is a good guess.
    if best is None or best_gap is None or best_gap > 5400:
        return None
    return best


async def forecast_at_kickoff(
    lat: float,
    lon: float,
    kickoff_iso: str,
    *,
    venue: str = "",
    is_indoor: bool = False,
) -> Optional[WeatherReport]:
    """
    The forecast for the hour a game kicks off.

    This is the distinction that matters for a board showing games days out.
    Asking Open-Meteo for `current` returns the weather over the stadium at
    the moment the request is made, which for a Friday bowl fetched on a
    Wednesday is two days early and can be the opposite of the forecast. Every
    weather adjustment to a total was being computed from that number.
    """
    if not kickoff_iso:
        return None
    try:
        kickoff = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00"))
    except ValueError:
        log.warning("Unparseable kickoff for weather: %r", kickoff_iso)
        return None
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    kickoff = kickoff.astimezone(timezone.utc)

    key = (round(lat, 3), round(lon, 3), kickoff.strftime("%Y-%m-%dT%H"))
    now = time.monotonic()
    cached = _forecast_cache.get(key)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    # Open-Meteo's free tier publishes 16 days; anything beyond that has no
    # forecast to read and must not be filled in with today's conditions.
    days_out = (kickoff - datetime.now(timezone.utc)).total_seconds() / 86400.0
    if days_out > 15 or days_out < -1:
        _record_forecast(False, venue, f"kickoff {days_out:.1f} days out, outside the forecast window")
        return None

    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": ("temperature_2m,precipitation_probability,precipitation,"
                   "wind_speed_10m,weather_code"),
        "wind_speed_unit": "kmh",
        "timezone": "UTC",
        "forecast_days": 16,
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(OPEN_METEO_URL, params=params)
            resp.raise_for_status()
            data = resp.json()

        # A keyless feed answers 200 with an error body when it rate limits.
        if data.get("error"):
            raise RuntimeError(str(data.get("reason") or "feed refused the request"))

        hourly = data["hourly"]
        idx = _hour_index(list(hourly["time"]), kickoff)
        if idx is None:
            _record_forecast(False, venue, "kickoff hour not in the forecast")
            return None

        temp_c = float(hourly["temperature_2m"][idx])
        wmo = int(hourly["weather_code"][idx] or 0)
        report = WeatherReport(
            venue=venue,
            temperature_c=temp_c,
            temperature_f=temp_c * 9 / 5 + 32,
            precipitation_prob=int(hourly["precipitation_probability"][idx] or 0),
            wind_speed_kmh=float(hourly["wind_speed_10m"][idx] or 0.0),
            condition=WMO_CODES.get(wmo, f"Code {wmo}"),
            wmo_code=wmo,
            is_indoor=is_indoor,
        )
        _forecast_cache[key] = (now, report)
        _record_forecast(True, venue)
        return report
    except Exception as exc:    # weather is an enhancement — never break a prediction
        log.error("Kickoff forecast failed for %r: %s", venue, exc)
        _record_forecast(False, venue, f"{type(exc).__name__}: {exc}"[:160])
        return None


async def forecast_for_venue(
    espn_venue_id: str,
    kickoff_iso: str,
    *,
    venue_name: str = "",
    is_indoor: bool = False,
) -> Optional[WeatherReport]:
    """Kickoff forecast for an ESPN venue id, or None if we have no fix on it."""
    coords = VENUE_COORDS_BY_ESPN_ID.get(str(espn_venue_id or "").strip())
    if coords is None:
        return None
    lat, lon = coords
    return await forecast_at_kickoff(
        lat, lon, kickoff_iso, venue=venue_name or f"venue {espn_venue_id}",
        is_indoor=is_indoor,
    )


async def fetch_weather(venue: str) -> Optional[WeatherReport]:
    """
    Fetch current weather for a named World Cup venue.
    Returns None if venue is unknown or request fails.
    """
    coords = VENUE_COORDS.get(venue)
    if coords is None:
        log.warning("No coordinates for venue: %r", venue)
        return None

    # Retractable roof / indoor venues don't need weather
    indoor_venues = {"BC Place, Vancouver", "NRG Stadium, Houston",
                     "State Farm Stadium, Glendale", "Mercedes-Benz Stadium, Atlanta"}
    lat, lon = coords
    return await fetch_weather_at(lat, lon, venue=venue, is_indoor=venue in indoor_venues)


async def fetch_nfl_weather(team_code: str) -> Optional[WeatherReport]:
    """Fetch current weather at an NFL team's home stadium."""
    return await fetch_gridiron_weather("nfl", team_code)


_LEAGUE_STADIUMS: dict[str, tuple[dict, set]] = {
    "nfl": (NFL_STADIUM_COORDS, NFL_INDOOR_TEAMS),
    "cfl": (CFL_STADIUM_COORDS, CFL_INDOOR_TEAMS),
    "mlb": (MLB_STADIUM_COORDS, MLB_INDOOR_TEAMS),
}


async def fetch_gridiron_weather(league: str, team_code: str) -> Optional[WeatherReport]:
    """Fetch current weather at a team's home stadium (NFL / CFL / MLB)."""
    code = team_code.upper()
    coords_map, indoor = _LEAGUE_STADIUMS.get(league, (NFL_STADIUM_COORDS, NFL_INDOOR_TEAMS))
    coords = coords_map.get(code)
    if coords is None:
        log.warning("No stadium coordinates for %s team: %r", league.upper(), code)
        return None
    lat, lon = coords
    return await fetch_weather_at(
        lat, lon,
        venue=f"{code} home stadium",
        is_indoor=code in indoor,
    )


async def fetch_all_venue_weather() -> dict[str, Optional[WeatherReport]]:
    """Fetch weather for all WC venues concurrently."""
    tasks = {v: fetch_weather(v) for v in VENUE_COORDS}
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    return {
        venue: (r if isinstance(r, WeatherReport) else None)
        for venue, r in zip(tasks.keys(), results)
    }
