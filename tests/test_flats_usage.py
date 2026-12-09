"""Task 087: our own count of billed Google requests, the daily caps, and the admin routes."""
import time
from datetime import datetime

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aioresponses import aioresponses

from core import auth, db, server
from core.config import config
from flats import commute, usage
from flats.models import Listing
from flats.sources import Http

NOON = time.mktime((2026, 12, 9, 12, 0, 0, 0, 0, -1))
DAY = 86400


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "usage.db")
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    (out / "index.html").write_text("<p>hi</p>")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "editor_github_username": "cutguy",
                                          "site_out_dir": str(out), "flats_open_login": True})


def test_add_today_month_and_day_rollover():
    usage.add("routes", now=NOON)
    usage.add("routes", 4, now=NOON + 60)
    usage.add("places", now=NOON)
    usage.add("routes", now=NOON + DAY)  # next day, same month
    usage.add("routes", now=NOON + 30 * DAY)  # next month
    assert usage.today("routes", NOON) == 5 and usage.today("places", NOON) == 1
    assert usage.today("routes", NOON + DAY) == 1 and usage.month("routes", NOON) == 6
    assert usage.month("routes", NOON + 30 * DAY) == 1 and usage.month("places", NOON + 30 * DAY) == 0


def test_allow_against_caps_and_defaults():
    assert usage.cap("routes") == 300 and usage.cap("places") == 100
    config._data["flats_route_per_day"] = 2
    assert usage.allow("routes", NOON)
    usage.add("routes", 2, now=NOON)
    assert not usage.allow("routes", NOON) and usage.allow("routes", NOON + DAY)
    config._data["flats_google_suggest_per_day"] = 0
    assert not usage.allow("places", NOON)


def test_old_rows_are_pruned():
    usage.add("routes", now=NOON - 121 * DAY)
    usage.add("routes", now=NOON - 100 * DAY)
    usage.add("routes", now=NOON)
    assert [r[0] for r in db.get().execute("SELECT day FROM flat_google_usage ORDER BY day")] == [
        time.strftime("%Y-%m-%d", time.localtime(NOON - 100 * DAY)), "2026-12-09"]


@pytest.mark.asyncio
async def test_router_refuses_past_the_daily_cap_without_a_request():
    config._data["flats_route_per_day"] = 3
    usage.add("routes", 3)
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    flat = Listing(source="nobroker", id="1", url="https://x", mode="rent", price=30000, bhk=2, lat=12.94, lon=77.66)
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": "1800s"}]}, repeat=True)

        async def nosleep(_):
            pass

        async with Http(sleep=nosleep) as http:
            r = commute.Router(http, "k", "car", 150, datetime(2026, 12, 9).date())
            errors = {}
            kept = await commute.route_all([r], [flat], offices, {"max_ttt_min": 90, "max_gap_min": 30}, errors)
        assert not m.requests
    assert kept == [] and r.stopped == "daily"
    assert r.spent == [0]  # a refused route spends none of the per-search budget
    assert errors["commute"] == "daily route limit reached (Flat finder settings): 1 flats left out"


@pytest.mark.asyncio
async def test_router_counts_every_billed_request():
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, status=429)
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": "60s"}]}, repeat=True)

        async def nosleep(_):
            pass

        async with Http(sleep=nosleep) as http:
            r = commute.Router(http, "k", "car", 150, datetime(2026, 12, 9).date())
            assert await r.seconds((12.95, 77.60), (12.93, 77.68), "wed0900") == 60
            assert await r.seconds((12.95, 77.60), (12.93, 77.68), "wed0900") == 60  # memo, no request
    assert usage.today("routes") == 2  # the 429 and its retry


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, auth.role_for_username(user))}"}


@pytest.mark.asyncio
async def test_google_routes_are_admin_only(client):
    for user in ("cutguy", "stranger"):
        assert (await client.get("/api/flats/admin/google", headers=H(user))).status == 403
        assert (await client.put("/api/flats/admin/google", json={"routes_per_day": 1, "places_per_day": 1},
                                 headers=H(user))).status == 403
    assert (await client.get("/api/flats/admin/google")).status in (401, 302)
    usage.add("routes", 7)
    body = await (await client.get("/api/flats/admin/google", headers=H("aryan"))).json()
    assert body["routes"] == {"today": 7, "month": 7, "cap_day": 300}
    assert body["places"] == {"today": 0, "month": 0, "cap_day": 100} and "Cloud Console" in body["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, [], {"routes_per_day": 5}, {"routes_per_day": -1, "places_per_day": 5},
                                 {"routes_per_day": 100001, "places_per_day": 5},
                                 {"routes_per_day": "5", "places_per_day": 5},
                                 {"routes_per_day": True, "places_per_day": 5},
                                 {"routes_per_day": 5.5, "places_per_day": 5}])
async def test_google_put_validates_and_writes_nothing_on_error(client, bad):
    r = await client.put("/api/flats/admin/google", json=bad, headers=H("aryan"))
    assert r.status == 400 and "flats_route_per_day" not in config._data


@pytest.mark.asyncio
async def test_google_put_saves_both_caps(client, monkeypatch):
    saved = []
    monkeypatch.setattr(config, "save", lambda: saved.append(dict(config._data)))
    r = await client.put("/api/flats/admin/google", json={"routes_per_day": 0, "places_per_day": 100000},
                         headers=H("aryan"))
    body = await r.json()
    assert r.status == 200 and body["routes"]["cap_day"] == 0 and body["places"]["cap_day"] == 100000
    assert saved[-1]["flats_route_per_day"] == 0 and saved[-1]["flats_google_suggest_per_day"] == 100000
