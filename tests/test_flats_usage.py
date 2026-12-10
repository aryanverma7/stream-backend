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
    monkeypatch.setattr(usage, "_notified", set())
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
            assert await r.seconds((12.95, 77.60), (12.93, 77.68), "wed0930") == 60
            assert await r.seconds((12.95, 77.60), (12.93, 77.68), "wed0930") == 60  # memo, no request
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
    assert body["routes"] == {"today": 7, "month": 7, "cap_day": 300, "month_free_left": 4993}
    assert body["places"] == {"today": 0, "month": 0, "cap_day": 100, "month_free_left": 10000}
    assert "Cloud Console" in body["note"] and "not Google's billing" in body["note"]
    assert body["geocode"] == {"today": 0, "month": 0, "cap_day": 150, "month_free_left": 10000}
    assert body["enabled"] is True and body["blocked"] == {"routes": None, "places": None, "geocode": None}
    assert body["spend"] == {"today_inr": 0, "month_inr": 0, "routes_month_inr": 0, "places_month_inr": 0,
                             "geocode_month_inr": 0, "month_limit_inr": 500}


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
    assert len(saved) == 1 and "google_spend_limit_month_inr" not in saved[-1] and "flats_google_enabled" not in saved[-1]


# 087-2: rupee estimate, monthly limit, stop switch, Discord.

def _outbox():
    return [tuple(r) for r in db.get().execute("SELECT recipient_role, dedupe_key, content FROM dm_outbox ORDER BY id")]


def test_estimate_free_allowance_and_zero_price():
    assert usage.estimate("routes", 5000) == 0 and usage.estimate("routes", 6000) == 880
    assert usage.estimate("places", 12000) == 500
    config._data["google_free_routes_per_month"] = 0
    config._data["google_price_routes_per_1000_inr"] = 0
    assert usage.estimate("routes", 9999) == 0


def test_spend_view_today_vs_month():
    config._data["google_free_routes_per_month"] = 1000
    usage.add("routes", 1500, now=NOON - DAY)  # yesterday: 500 past the free 1000
    usage.add("routes", 1000, now=NOON)
    usage.add("places", 10500, now=NOON)
    usage.add("routes", 9999, now=NOON - 30 * DAY)  # last month: not counted
    s = usage.spend_view(NOON)
    assert s["routes_month_inr"] == 1320 and s["places_month_inr"] == 125
    assert s["today_inr"] == 880 + 125 and s["month_inr"] == 1445 and s["month_limit_inr"] == 500


def test_blocked_precedence():
    assert usage.blocked("routes", NOON) is None
    config._data["flats_route_per_day"] = 1
    usage.add("routes", now=NOON)
    assert usage.blocked("routes", NOON) == "daily" and usage.blocked("places", NOON) is None
    config._data["google_free_places_per_month"] = 0
    usage.add("places", 2, now=NOON)  # Rs 0.50 of type-ahead
    config._data["google_spend_limit_month_inr"] = 0.5
    assert usage.blocked("routes", NOON) == "monthly" and usage.blocked("places", NOON) == "monthly"
    config._data["google_spend_limit_month_inr"] = 0  # 0 = no limit
    assert usage.blocked("places", NOON) is None
    config._data["flats_google_enabled"] = False
    assert usage.blocked("routes", NOON) == "stopped" and not usage.allow("places", NOON)


def test_discord_once_per_day_per_api_and_never_for_stopped():
    config._data["flats_route_per_day"] = 1
    config._data["flats_google_suggest_per_day"] = 1
    usage.add("routes", now=NOON)
    usage.add("places", now=NOON)
    for _ in range(3):
        assert not usage.allow("routes", NOON) and not usage.allow("places", NOON)
    rows = _outbox()
    assert [r[:2] for r in rows] == [("streamer", "google_cap:routes:2026-12-09"),
                                     ("streamer", "google_cap:places:2026-12-09")]
    assert rows[0][2] == ("Flat finder: the daily Google routes limit (1) was reached. Estimated spend this month: "
                          "Rs 0. Commute searches are paused until tomorrow.")
    usage.add("routes", now=NOON + DAY)
    assert not usage.allow("routes", NOON + DAY) and len(_outbox()) == 3  # a new day, a new DM
    config._data["flats_google_enabled"] = False
    assert not usage.allow("routes", NOON + 2 * DAY) and len(_outbox()) == 3


def test_discord_once_per_month_for_the_spend_limit():
    config._data["google_free_routes_per_month"] = 0
    config._data["google_spend_limit_month_inr"] = 1
    usage.add("routes", 2, now=NOON)  # Rs 1.76
    assert not usage.allow("routes", NOON) and not usage.allow("places", NOON + DAY)
    rows = _outbox()
    assert [r[1] for r in rows] == ["google_spend:2026-12"] and "(Rs 2)" in rows[0][2] and "of Rs 1." in rows[0][2]


def test_enqueue_failure_never_breaks_the_caller(monkeypatch):
    config._data["flats_route_per_day"] = 1
    usage.add("routes", now=NOON)

    def boom(*a, **k):
        raise RuntimeError("outbox down")
    monkeypatch.setattr(usage.notify_outbox, "enqueue", boom)
    assert usage.allow("routes", NOON) is False
    assert not usage._notified  # a failed enqueue is tried again on the next refusal


def test_cap_of_zero_is_off_and_sends_no_dm():
    config._data["flats_route_per_day"] = 0
    assert usage.refused("routes", NOON) == "daily" and not db.get().execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'dm_outbox'").fetchone()  # the outbox was never touched


def test_repeat_refusal_skips_the_db_work(monkeypatch):
    config._data["flats_google_suggest_per_day"] = 1
    usage.add("places", now=NOON)
    calls = []
    monkeypatch.setattr(usage.notify_outbox, "enqueue", lambda *a, **k: calls.append(a[2]))
    monkeypatch.setattr(usage, "spend_view", lambda now=None, _f=usage.spend_view: calls.append("view") or _f(now))
    for _ in range(5):
        assert not usage.allow("places", NOON)
    assert calls == ["view", "google_cap:places:2026-12-09"]


@pytest.mark.asyncio
async def test_router_checks_usage_once_per_request(monkeypatch):
    seen = []
    real = usage.refused
    monkeypatch.setattr(usage, "refused", lambda api, now=None: seen.append(api) or real(api, now))
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": "60s"}]}, repeat=True)

        async def nosleep(_):
            pass

        async with Http(sleep=nosleep) as http:
            r = commute.Router(http, "k", "car", 150, datetime(2026, 12, 9).date())
            assert await r.seconds((12.95, 77.60), (12.93, 77.68), "wed0930") == 60
    assert seen == ["routes"] and usage.today("routes") == 1


@pytest.mark.asyncio
async def test_stop_switch_refuses_routes_with_no_request():
    config._data["flats_google_enabled"] = False
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    flat = Listing(source="nobroker", id="1", url="https://x", mode="rent", price=30000, bhk=2, lat=12.94, lon=77.66)
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": "1800s"}]}, repeat=True)

        async def nosleep(_):
            pass

        async with Http(sleep=nosleep) as http:
            r = commute.Router(http, "k", "car", 150, datetime(2026, 12, 9).date())
            errors = {}
            await commute.route_all([r], [flat], offices, {"max_ttt_min": 90, "max_gap_min": 30}, errors)
        assert not m.requests
    assert r.stopped == "stopped" and usage.today("routes") == 0
    assert errors["commute"] == "Google requests are switched off (Flat finder settings): 1 flats left out"
    assert not db.get().execute("SELECT name FROM sqlite_master WHERE name='dm_outbox'").fetchone()


def test_stop_switch_refuses_places_with_no_count():
    from flats import suggest
    config._data["flats_google_enabled"] = False
    assert suggest._google_allowed(NOON) is False and usage.today("places", NOON) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"month_limit_inr": -1}, {"month_limit_inr": 10000001}, {"month_limit_inr": "5"},
                                 {"month_limit_inr": True}, {"enabled": 1}, {"enabled": "false"}])
async def test_google_put_validates_optional_fields(client, bad):
    r = await client.put("/api/flats/admin/google", json={"routes_per_day": 5, "places_per_day": 5, **bad},
                         headers=H("aryan"))
    assert r.status == 400 and "flats_route_per_day" not in config._data


@pytest.mark.asyncio
async def test_google_put_saves_limit_and_stop_switch(client, monkeypatch):
    saved = []
    monkeypatch.setattr(config, "save", lambda: saved.append(dict(config._data)))
    r = await client.put("/api/flats/admin/google", json={"routes_per_day": 5, "places_per_day": 5,
                                                          "geocode_per_day": 9,
                                                          "month_limit_inr": 250.5, "enabled": False},
                         headers=H("aryan"))
    body = await r.json()
    assert r.status == 200 and len(saved) == 1
    assert saved[0]["google_spend_limit_month_inr"] == 250.5 and saved[0]["flats_google_enabled"] is False
    assert saved[0]["flats_google_geocode_per_day"] == 9 and body["geocode"]["cap_day"] == 9
    assert body["enabled"] is False and body["spend"]["month_limit_inr"] == 250.5
    assert body["blocked"] == {"routes": "stopped", "places": "stopped", "geocode": "stopped"}


def test_geocode_is_its_own_api_in_the_spend_estimate_and_monthly_limit(monkeypatch):
    monkeypatch.setattr(config, "_data", {"google_free_geocode_per_month": 0, "google_spend_limit_month_inr": 1})
    usage.add("geocode", 10)  # 10 x Rs 440 / 1000 = Rs 4.4
    assert usage.estimate("geocode", 10) == 4.4
    v = usage.spend_view()
    assert v["geocode_month_inr"] == 4.4 == v["month_inr"] and v["places_month_inr"] == 0
    assert usage.blocked("routes") == "monthly" and usage.today("places") == 0
