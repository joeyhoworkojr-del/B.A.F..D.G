"""
ESPN serves the same API from more than one hostname.

The college feed has been refused with a flat 403 from the API host for over
a week, on every endpoint including news, while the identical URLs answer
normally from elsewhere. That is a block on the caller, not on the request:
the path is right, the query is right, and browser headers were a guess at
the reason that changed nothing.

A second hostname is a different kind of attempt. It is not a theory about
why the first one refuses — it is different infrastructure, and it either
answers or it does not. What these pin is that asking costs nothing when the
first host is healthy, that a refusal falls through rather than failing the
board, and that both outcomes are recorded so one deploy settles the question.
"""
from __future__ import annotations

import httpx
import pytest

from src.ingest import espn


def _refusing(*, status=403):
    req = httpx.Request("GET", "https://site.api.espn.com/x")
    return httpx.HTTPStatusError(
        f"{status}", request=req, response=httpx.Response(status, request=req))


class _Client:
    """Answers or refuses per host, and records the order it was asked in."""

    def __init__(self, refuse_hosts=(), payload=None):
        self.refuse_hosts = set(refuse_hosts)
        self.payload = payload if payload is not None else {"events": []}
        self.asked: list[str] = []

    async def get(self, url, params=None):
        host = url.split("/")[2]
        self.asked.append(host)
        if host in self.refuse_hosts:
            raise _refusing()

        payload = self.payload

        class Resp:
            def raise_for_status(self): pass
            def json(self): return payload

        return Resp()


PRIMARY = "site.api.espn.com"
SECONDARY = "site.web.api.espn.com"


def test_both_hosts_serve_the_same_path_shape():
    # Same API, same path, so no second parser is needed for the second host.
    for base in espn.ESPN_BASES:
        assert base.endswith("/apis/site/v2/sports")
    assert espn.ESPN_BASE == espn.ESPN_BASES[0]
    hosts = [espn._host_of(b) for b in espn.ESPN_BASES]
    assert hosts == [PRIMARY, SECONDARY]
    assert len(set(hosts)) == len(hosts), "a fallback must be a different host"


@pytest.mark.asyncio
async def test_a_healthy_primary_is_not_followed_by_a_second_request():
    espn.reset_hosts()
    client = _Client()
    await espn._espn_get(client, "football/nfl/scoreboard", {})
    assert client.asked == [PRIMARY], "the fallback must cost nothing when unused"


@pytest.mark.asyncio
async def test_a_refused_primary_falls_through_to_the_other_host():
    espn.reset_hosts()
    client = _Client(refuse_hosts={PRIMARY}, payload={"events": [{"id": "1"}]})
    resp = await espn._espn_get(client, "football/college-football/scoreboard", {})
    assert client.asked == [PRIMARY, SECONDARY]
    assert resp.json()["events"] == [{"id": "1"}]


@pytest.mark.asyncio
async def test_a_host_that_works_is_preferred_next_time():
    """
    Retrying a refused host on every single request is how the volume got
    high enough to be worth refusing. Once one answers, go there first.
    """
    espn.reset_hosts()
    client = _Client(refuse_hosts={PRIMARY})
    await espn._espn_get(client, "football/college-football/scoreboard", {})
    client.asked.clear()
    await espn._espn_get(client, "football/college-football/scoreboard", {})
    assert client.asked == [SECONDARY], "the refused host should not be asked first again"


@pytest.mark.asyncio
async def test_both_hosts_refusing_still_raises_so_the_standby_takes_over():
    espn.reset_hosts()
    client = _Client(refuse_hosts={PRIMARY, SECONDARY})
    with pytest.raises(httpx.HTTPStatusError):
        await espn._espn_get(client, "football/nfl/scoreboard", {})
    assert client.asked == [PRIMARY, SECONDARY]


@pytest.mark.asyncio
async def test_each_host_records_what_it_last_did():
    espn.reset_hosts()
    client = _Client(refuse_hosts={PRIMARY})
    await espn._espn_get(client, "football/college-football/scoreboard", {})

    report = espn.host_report()
    assert report[PRIMARY]["ok"] is False
    assert "403" in report[PRIMARY]["error"]
    assert report[SECONDARY]["ok"] is True
    # The point of recording both: it distinguishes "ESPN refuses this machine"
    # from "one of ESPN's front doors refuses this machine".
    assert set(report) == {PRIMARY, SECONDARY}


@pytest.mark.asyncio
async def test_a_board_is_built_from_whichever_host_answers():
    """The fallback has to reach the board, not just the request helper."""
    from datetime import datetime, timedelta, timezone

    kickoff = (datetime.now(timezone.utc) + timedelta(hours=20))
    event = {
        "id": "99", "date": kickoff.strftime("%Y-%m-%dT%H:%MZ"),
        "status": {"type": {"state": "pre", "detail": "Fri"}},
        "competitions": [{
            "id": "99", "competitors": [
                {"homeAway": "home", "score": None,
                 "team": {"displayName": "Texas", "abbreviation": "TEX"}},
                {"homeAway": "away", "score": None,
                 "team": {"displayName": "Ohio State", "abbreviation": "OSU"}},
            ],
        }],
    }

    espn.reset_hosts()
    client = _Client(refuse_hosts={PRIMARY}, payload={"events": [event]})

    class Ctx:
        async def __aenter__(self): return client
        async def __aexit__(self, *a): return False

    import unittest.mock as m
    with m.patch.object(espn, "espn_client", lambda **k: Ctx()):
        board = await espn.fetch_upcoming("ncaaf", days=8)

    assert board.ok is True
    assert [g.event_id for g in board.games] == ["99"]
    assert espn.host_report()[SECONDARY]["ok"] is True
