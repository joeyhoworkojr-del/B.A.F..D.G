"""
Telling apart the reasons a board comes back empty, and asking for the
schedule in a way the feed will still answer.

From outside the machine, "the schedule really is empty", "the feed refused
us" and "the feed answered and we could not read any of it" all look the same:
zero games. They need completely different responses, so the ingest layer
records the raw event count beside the parsed count, and whether the call
failed at all. Without that, diagnosing an empty board in production is
guesswork — which is exactly what it was.

The second half of this file is about the request itself, which has broken
twice. In September a hyphenated `dates=` range began answering with an empty
list on one league; in October it began being rejected outright with 400; in
December the whole service was refused with 403 from one host while the same
URLs were served normally from elsewhere. The day-by-day fallback that fixed
October cost nine requests per league per refresh, and that volume is the
likeliest reason the refusal came. These tests pin the shape that replaced it:
one request per calendar month, filtered back down to the window asked for.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from datetime import datetime, timedelta

import pytest

from src.ingest import espn


def _client_returning(payload):
    """A patched httpx.AsyncClient whose single GET returns this JSON."""
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None

    ctx = patch("httpx.AsyncClient")
    started = ctx.start()
    client = AsyncMock()
    client.get.return_value = response
    started.return_value.__aenter__.return_value = client
    return ctx


def _today():
    return espn.datetime.now(espn._ET).date()


def _one_event(on=None, event_id="1"):
    """A minimally well-formed ESPN event the parser can read.

    Dated inside the window by default. 17:00Z is midday in ET on the same
    calendar day whichever side of a daylight-saving change it falls, so the
    event lands on the date asked for rather than the one before it.
    """
    on = on or (_today() + espn.timedelta(days=1))

    def team(abbr, side):
        return {
            "homeAway": side,
            "score": "0",
            "team": {"id": abbr, "abbreviation": abbr,
                     "displayName": abbr, "logo": ""},
        }
    return {
        "id": event_id,
        "date": f"{on:%Y-%m-%d}T17:00Z",
        "status": {"type": {"state": "pre", "shortDetail": "Sun 1:00 PM"}},
        "competitions": [{"competitors": [team("BUF", "home"), team("KC", "away")]}],
    }


@pytest.mark.asyncio
async def test_a_readable_feed_reports_what_it_returned_and_what_we_kept():
    ctx = _client_returning({"events": [_one_event()]})
    try:
        board = await espn.fetch_upcoming("nfl", days=8)
    finally:
        ctx.stop()

    assert board.ok
    assert len(board.games) == 1
    report = espn.fetch_report()["upcoming:nfl"]
    assert report["ok"] is True
    assert report["events_returned"] == 1
    assert report["games_parsed"] == 1
    assert report["error"] == ""


@pytest.mark.asyncio
async def test_a_feed_we_can_no_longer_read_does_not_look_like_an_empty_week():
    """
    The failure that would be invisible: ESPN changes shape, every event is
    swallowed by the parser's per-event guard, and the board reports a quiet
    week in the middle of the season. The counts are what expose it.

    An unrecognised event has no date either, so the window filter has to let
    it through to be counted — dropping it would hide the very thing the
    counts exist to show.
    """
    ctx = _client_returning({"events": [{"nothing": "we recognise"} for _ in range(12)]})
    try:
        board = await espn.fetch_upcoming("ncaaf", days=8)
    finally:
        ctx.stop()

    assert board.games == []
    report = espn.fetch_report()["upcoming:ncaaf"]
    # One request per calendar month the window touches, so the count is
    # twelve per month rather than a flat twelve. Derived rather than written
    # down: an eight-day window spans one month for most of the year and two
    # across a month end, and this read 12 until the last day of December
    # turned it into 24 — a failure about the calendar, not about the feed.
    today = datetime.now(espn._ET).date()
    months = len(espn._months_spanning(today, today + timedelta(days=8)))
    assert report["events_returned"] == 12 * months
    assert report["games_parsed"] == 0


@pytest.mark.asyncio
async def test_a_genuinely_quiet_week_is_recorded_as_a_quiet_week():
    ctx = _client_returning({"events": []})
    try:
        board = await espn.fetch_upcoming("nfl", days=8)
    finally:
        ctx.stop()

    assert board.ok and board.games == []
    report = espn.fetch_report()["upcoming:nfl"]
    assert report["events_returned"] == 0
    assert report["games_parsed"] == 0


@pytest.mark.asyncio
async def test_an_unreachable_feed_records_the_error_rather_than_a_count():
    class Boom:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k): raise OSError("connection refused")

    with patch("httpx.AsyncClient", lambda **k: Boom()):
        board = await espn.fetch_scoreboard("nfl")

    assert board.ok is False
    report = espn.fetch_report()["scoreboard:nfl"]
    assert report["ok"] is False
    assert "OSError" in report["error"]
    assert report["games_parsed"] == 0


def test_the_public_data_sources_page_carries_the_diagnosis():
    from fastapi.testclient import TestClient
    from src.api.main import app

    body = TestClient(app).get("/api/v1/data/sources").json()
    espn_entry = next(
        p for p in body["providers"] if p["provider"] == "ESPN site API"
    )
    assert "last_fetch" in espn_entry


# --- how the schedule is asked for -------------------------------------------


def _tiered_client(answer):
    """A client whose response depends on the `dates` value it was asked for.

    `answer(dates)` returns a list of events, or raises to simulate an HTTP
    error for that particular query shape. `dates` is "" for the undated tier.
    """
    calls: list[str] = []

    async def get(url, params=None, **kw):
        dates = (params or {}).get("dates", "")
        calls.append(dates)
        events = answer(dates)          # may raise
        response = MagicMock()
        response.json.return_value = {"events": events}
        response.raise_for_status.return_value = None
        return response

    cls = patch("httpx.AsyncClient")
    started = cls.start()
    client = AsyncMock()
    client.get.side_effect = get
    started.return_value.__aenter__.return_value = client
    return cls, calls


def _http_error(status: int, url: str) -> Exception:
    import httpx
    return httpx.HTTPStatusError(
        f"Client error '{status}' for url '{url}'",
        request=httpx.Request("GET", url),
        response=httpx.Response(status, request=httpx.Request("GET", url)),
    )


def test_every_request_carries_a_browser_user_agent():
    """
    ESPN's site API needs no key, so these headers are the only thing
    identifying the caller. It began refusing this service in December 2026
    while serving the same URLs elsewhere, and a default `python-httpx` agent
    on a datacenter address is the most likely reason. Nothing here proves the
    header is sufficient — it proves we send one at all, which is what silently
    regressed when a new call site was added without it.
    """
    assert "Mozilla/" in espn.REQUEST_HEADERS["User-Agent"]
    assert "httpx" not in espn.REQUEST_HEADERS["User-Agent"].lower()
    with patch("httpx.AsyncClient") as cls:
        espn.espn_client(timeout=3.0)
    assert cls.call_args.kwargs["headers"] is espn.REQUEST_HEADERS


@pytest.mark.asyncio
async def test_the_hyphenated_date_range_is_never_asked_for_again():
    """
    The regression guard. `dates=20261222-20261230` has been answered with an
    empty list, with 400, and with 403 depending on the month and the caller.
    It is not a form this feed supports any more, and asking anyway cost a
    wasted request on every refresh and put the wrong error in the diagnosis
    (the range's, not the one from the tier that actually mattered).
    """
    cls, calls = _tiered_client(lambda dates: [_one_event()])
    try:
        await espn.fetch_upcoming("nfl", days=8)
        await espn.fetch_scoreboard("ncaaf")
    finally:
        cls.stop()

    assert calls, "no request was made at all"
    assert not any("-" in dates for dates in calls), calls


@pytest.mark.asyncio
async def test_a_window_inside_one_month_costs_one_request():
    """
    Nine days of college football used to cost ten requests. One month of it
    costs one, and that difference is the point of the change.
    """
    cls, calls = _tiered_client(lambda dates: [_one_event()])
    try:
        board = await espn.fetch_upcoming("ncaaf", days=8)
    finally:
        cls.stop()

    today = _today()
    if (today + espn.timedelta(days=8)).month == today.month:
        assert calls == [f"{today:%Y%m}"]
    else:                      # the window straddles a month end
        assert len(calls) == 2
    assert len(board.games) == 1
    assert espn.fetch_report()["upcoming:ncaaf"]["query"].startswith("month(")


@pytest.mark.asyncio
async def test_a_window_spanning_two_months_asks_for_both():
    today = _today()
    first, last = espn.date(2026, 12, 28), espn.date(2027, 1, 3)
    cls, calls = _tiered_client(lambda dates: [])
    try:
        async with espn.espn_client() as client:
            await espn._events_over(client, "football/nfl", "nfl", first, last)
    finally:
        cls.stop()

    assert calls == ["202612", "202701"]
    assert today == _today()           # no hidden dependence on the clock


@pytest.mark.asyncio
async def test_games_outside_the_window_are_not_put_on_the_board():
    """
    A month is wider than the window asked for, which is the cost of asking
    for one. A board that showed every game ESPN listed in December would put
    three-week-old finals next to tonight's kickoff, so the month is filtered
    back down to the days that were actually requested.
    """
    today = _today()
    inside = _one_event(on=today + espn.timedelta(days=1), event_id="inside")
    # Same month, far outside an eight-day window.
    outside_day = today.replace(day=1) if today.day > 20 else today.replace(day=28)
    outside = _one_event(on=outside_day, event_id="outside")

    cls, _ = _tiered_client(lambda dates: [inside, outside])
    try:
        board = await espn.fetch_upcoming("nfl", days=3)
    finally:
        cls.stop()

    ids = {g.event_id for g in board.games}
    assert "inside" in ids
    assert "outside" not in ids


@pytest.mark.asyncio
async def test_a_refused_month_falls_through_to_no_date_filter():
    """Last resort: ask for whatever the feed considers current. One request,
    and it is the one shape that has never been withdrawn."""
    def answer(dates):
        if dates:
            raise _http_error(403, f"scoreboard?dates={dates}")
        return [_one_event()]

    cls, calls = _tiered_client(answer)
    try:
        board = await espn.fetch_upcoming("nfl", days=8)
    finally:
        cls.stop()

    assert board.ok
    assert len(board.games) == 1
    assert espn.fetch_report()["upcoming:nfl"]["query"].startswith("undated")
    assert calls[-1] == ""              # the undated request came last


@pytest.mark.asyncio
async def test_a_feed_that_rejects_everything_is_reported_as_down_not_empty():
    """
    The distinction the whole change exists for. If every way of asking fails,
    we do not know what is scheduled, and "no games this week" would be a
    false claim rather than a cautious one. This is the state production was
    actually in: 403 on every endpoint, board blank, site apparently up.
    """
    def answer(dates):
        raise _http_error(403, f"scoreboard?dates={dates}")

    cls, _ = _tiered_client(answer)
    try:
        board = await espn.fetch_upcoming("ncaaf", days=8)
    finally:
        cls.stop()

    assert board.ok is False
    report = espn.fetch_report()["upcoming:ncaaf"]
    assert report["ok"] is False
    assert "403" in report["error"]


@pytest.mark.asyncio
async def test_a_month_that_answers_with_nothing_is_believed():
    """A month that answers "nothing in those days" is a real answer about a
    quiet week, and must not escalate to an undated request that would drag in
    games from outside the window."""
    cls, calls = _tiered_client(lambda dates: [])
    try:
        board = await espn.fetch_upcoming("nfl", days=8)
    finally:
        cls.stop()

    assert board.ok and board.games == []
    assert "" not in calls              # no undated request was made
    assert espn.fetch_report()["upcoming:nfl"]["query"].startswith("month(")


@pytest.mark.asyncio
async def test_the_same_month_is_not_fetched_twice_for_two_boards():
    """
    Today's board and the week-ahead board are answered out of the same month
    of schedule on different refresh clocks. Asking ESPN for it once per
    caller is what the request volume is being cut to avoid.
    """
    cls, calls = _tiered_client(lambda dates: [_one_event()])
    try:
        await espn.fetch_upcoming("nfl", days=8)
        before = len(calls)
        await espn.fetch_scoreboard("nfl")
    finally:
        cls.stop()

    assert len(calls) == before, f"the month was re-fetched: {calls}"


@pytest.mark.asyncio
async def test_the_held_month_does_not_mask_a_feed_that_has_since_failed():
    """The coalescer holds answers, not failures: a feed that starts refusing
    must show up as refusing rather than be papered over indefinitely."""
    espn._month_requests.clear()
    state = {"fail": False}

    def answer(dates):
        if state["fail"]:
            raise _http_error(403, "scoreboard")
        return [_one_event()]

    cls, _ = _tiered_client(answer)
    try:
        await espn.fetch_upcoming("nfl", days=8)
        state["fail"] = True
        espn._month_requests.clear()        # as it expires after a few seconds
        espn._upcoming_cache.clear()
        board = await espn.fetch_upcoming("nfl", days=8)
    finally:
        cls.stop()

    assert board.ok is False
