"""Flat finder: nearby essentials (Overpass), where coordinates came from, two-office commute (Google Routes)."""
import asyncio
import math
from datetime import datetime

import pytest
from aioresponses import aioresponses
from yarl import URL

from core import db
from flats import commute, nearby, search, store
from flats.models import NEARBY, Listing, Query
from flats.sources import Http

OVERPASS_FX = {"elements": [
    {"type": "node", "lat": 12.9701, "lon": 77.6001, "tags": {"leisure": "fitness_centre", "name": "Cult"}},
    {"type": "way", "center": {"lat": 12.9720, "lon": 77.6000}, "tags": {"shop": "supermarket", "name": "More"}},
    {"type": "node", "lat": 12.9702, "lon": 77.6002, "tags": {"amenity": "bank"}},
    {"type": "node", "lat": 12.9703, "lon": 77.6003, "tags": {"railway": "station", "station": "subway", "name": "MG Road"}},
    {"type": "node", "lat": 12.9800, "lon": 77.6000, "tags": {"amenity": "cafe", "name": "Too far"}},  # ~1.1 km
    {"type": "node", "lat": 12.9704, "lon": 77.6004, "tags": {"amenity": "bench"}},                   # no category
    {"type": "way", "tags": {"leisure": "park"}},                                                    # no position
]}
GOOG = commute.GOOGLE_URL


@pytest.fixture(autouse=True)
def _db(tmp_path):
    db.use_path_for_tests(tmp_path / "flats.db")


async def _nosleep(_):
    pass


def L(**kw):
    return Listing(**{"source": "nobroker", "id": "1", "url": "https://x", "mode": "rent", "price": 30000, "bhk": 2,
                      "lat": 12.97, "lon": 77.60, **kw})


def calls(m, pattern=None):
    return sum(len(v) for (meth, url), v in m.requests.items() if pattern is None or pattern.match(str(url)))


# --- nearby --------------------------------------------------------------------------------------

def test_parse_maps_categories_and_distance_is_local():
    pois = nearby.parse(OVERPASS_FX)
    assert sorted(p[0] for p in pois) == ["atm", "grocery", "gym", "metro", "restaurant"]
    out = nearby.summarize(12.97, 77.60, pois)
    assert set(out) == set(NEARBY)
    assert out["gym"] == {"count": 1, "nearest": {"name": "Cult", "m": 16}}
    assert out["atm"]["nearest"]["name"] is None and out["metro"]["count"] == 1
    assert out["grocery"]["count"] == 1 and out["restaurant"] == {"count": 0, "nearest": None}
    assert nearby.categories({"railway": "station", "light_rail": "yes"}) == {"metro"}
    assert nearby.categories({"railway": "station"}) == set()


@pytest.mark.asyncio
async def test_one_overpass_query_per_search_then_the_cells_are_cached():
    ls = [L(id=str(i), lat=12.97 + i * 0.003, lon=77.60 + i * 0.003) for i in range(5)]
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload=OVERPASS_FX, repeat=True)
        async with Http(sleep=_nosleep) as http:
            errors = {}
            await nearby.annotate(http, ls, errors)
            assert calls(m) == 1 and errors == {}
            assert ls[0].nearby["gym"]["count"] == 1 and ls[0].nearby_score == 4
            again = [L(id="9", lat=12.971, lon=77.601)]
            await nearby.annotate(http, again, errors)
        assert calls(m) == 1 and again[0].nearby is not None  # whole tile cached: not asked again


@pytest.mark.asyncio
async def test_spread_results_are_split_and_capped_at_six_queries():
    ls = [L(id=str(i), lat=12.0 + i * 0.2, lon=77.0) for i in range(8)]  # eight ~22 km apart
    slept = []

    async def sleep(s):
        slept.append(s)

    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload={"elements": []}, repeat=True)
        async with Http(sleep=sleep) as http:
            errors = {}
            await nearby.annotate(http, ls, errors)
    assert calls(m) == 6 and slept == [2] * 5
    assert "too wide" in errors["nearby"] and sum(l.nearby is None for l in ls) == 2


@pytest.mark.asyncio
async def test_overpass_down_leaves_nearby_unknown_and_nothing_else_fails():
    ls = [L()]
    with aioresponses() as m:
        m.post(nearby.OVERPASS, status=429)
        async with Http(sleep=_nosleep) as http:
            errors = {}
            await nearby.annotate(http, ls, errors)
    assert "Overpass" in errors["nearby"] and ls[0].nearby is None and ls[0].nearby_score is None


@pytest.mark.asyncio
async def test_overpass_error_remark_is_not_cached():
    partial = {**OVERPASS_FX, "remark": "runtime error: Query timed out in \"query\" at line 1"}
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload=partial)
        m.post(nearby.OVERPASS, payload=OVERPASS_FX)
        async with Http(sleep=_nosleep) as http:
            ls, errors = [L()], {}
            await nearby.annotate(http, ls, errors)
            assert ls[0].nearby is None and "Overpass" in errors["nearby"]
            ls, errors = [L()], {}
            await nearby.annotate(http, ls, errors)
        assert calls(m) == 2 and ls[0].nearby is not None and errors == {}


def test_nearby_required_drops_listings_missing_a_category():
    hit = {c: {"count": 0, "nearest": None} for c in NEARBY}
    has_gym = L(nearby={**hit, "gym": {"count": 2, "nearest": {"name": None, "m": 90}}})
    no_gym, unknown = L(nearby=hit), L()
    assert search.near_enough(has_gym, ["gym"]) and not search.near_enough(no_gym, ["gym"])
    assert search.near_enough(unknown, ["gym"]) and "nearby places" in unknown.unverified


# --- where the coordinates came from ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_locate_marks_listing_society_and_area_positions():
    centers = {"Koramangala": (12.935, 77.624)}
    store.geocode_put("prestige acropolis, koramangala, bengaluru", (12.936, 77.620))
    store.geocode_put("far towers, koramangala, bengaluru", (13.2, 77.7))  # out of the area: not trusted
    own = L()
    soc = L(lat=None, lon=None, area="Koramangala", society_name="Prestige Acropolis", locality="Koramangala")
    far = L(lat=None, lon=None, area="Koramangala", society_name="Far Towers", locality="Koramangala")
    bare = L(lat=None, lon=None, area="Koramangala")
    q = Query(mode="rent", city="Bengaluru", areas=["Koramangala"])
    async with Http(sleep=_nosleep) as http:
        await search.locate(http, [own, soc, far, bare], centers, q)
    assert (own.geo, own.approx) == ("listing", False)
    assert (soc.geo, soc.lat, soc.approx) == ("society", 12.936, False)
    assert (far.geo, far.lat, far.approx) == ("area", 12.935, True)
    assert (bare.geo, bare.approx) == ("area", True)


@pytest.mark.asyncio
async def test_a_blocked_nominatim_stops_society_lookups_for_the_search(monkeypatch):
    from flats.sources import Blocked
    asked = []

    async def geocode(http, where, city):
        asked.append(where)
        raise Blocked("429 from nominatim")

    monkeypatch.setattr(search, "geocode", geocode)
    centers = {"Koramangala": (12.935, 77.624)}
    ls = [L(id=str(i), lat=None, lon=None, area="Koramangala", society_name=f"Tower {i}") for i in range(5)]
    q = Query(mode="rent", city="Bengaluru", areas=["Koramangala"])
    await search.locate(None, ls, centers, q)
    assert len(asked) == 1 and all((l.geo, l.lat, l.approx) == ("area", 12.935, True) for l in ls)


# --- commute ----------------------------------------------------------------------------------------

def test_next_wednesday():
    ist = commute.IST
    assert str(commute.next_wednesday(datetime(2026, 12, 7, 15, 0, tzinfo=ist))) == "2026-12-09"   # Monday
    assert str(commute.next_wednesday(datetime(2026, 12, 9, 9, 29, tzinfo=ist))) == "2026-12-09"   # Wed, early
    assert str(commute.next_wednesday(datetime(2026, 12, 9, 9, 30, tzinfo=ist))) == "2026-12-16"
    assert str(commute.next_wednesday(datetime(2026, 12, 9, 17, 30, tzinfo=ist))) == "2026-12-16"  # Wed, late
    assert str(commute.next_wednesday(datetime(2026, 12, 10, 1, 0, tzinfo=ist))) == "2026-12-16"   # Thursday
    # 22:00 UTC Tuesday is already 03:30 Wednesday in Bangalore
    from datetime import timezone
    assert str(commute.next_wednesday(datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc))) == "2026-12-09"
    assert commute.depart_at(commute.next_wednesday(datetime(2026, 12, 7, tzinfo=ist)), "wed1630") \
        == "2026-12-09T16:30:00+05:30"


class FakeRouter:
    """seconds(a, b, slot) from a table keyed by the flat's lat and the slot."""

    def __init__(self, table, provider="google"):
        self.table, self.stopped, self.budget, self.provider = table, None, 0, provider

    async def seconds(self, a, b, slot):
        flat = a if slot in commute.LOGIN else b
        return self.table.get((flat[0], slot))


def _times(lat, login, logout):
    return {(lat, "wed0930"): login * 60, (lat, "wed1630"): logout * 60}


OFFICES = [{"label": "Me", "lat": 12.0, "lon": 77.0}, {"label": "Her", "lat": 12.0, "lon": 77.0}]
C = {"max_ttt_min": 60, "max_gap_min": 15}


@pytest.mark.asyncio
async def test_ttt_is_the_average_of_one_login_and_one_logout_reading():
    r = FakeRouter(_times(1.0, 35, 55))
    assert await commute.person(r, (1.0, 0), (0, 0)) == (35, 55)
    s = commute.summary(["Me", "Her"], [{"google": (35, 55)}, {"google": (20, 30)}])
    tt = {"login_min": 35, "logout_min": 55, "ttt_min": 45}
    assert s == {"people": [{"label": "Me", **tt, "by_provider": {"google": tt}},
                            {"label": "Her", "login_min": 20, "logout_min": 30, "ttt_min": 25,
                             "by_provider": {"google": {"login_min": 20, "logout_min": 30, "ttt_min": 25}}}],
                 "gap_min": 20, "worst_min": 45}


@pytest.mark.asyncio
async def test_route_all_keeps_short_and_equal_commutes():
    # both offices share coordinates here, so each flat's two people get the same times
    table = {**_times(11.0, 40, 40), **_times(12.0, 70, 70)}
    r = FakeRouter(table)
    ok, slow, unrouted = L(id="a", lat=11.0), L(id="b", lat=12.0), L(id="c", lat=13.0)
    errors = {}
    kept = await commute.route_all([r], [ok, slow, unrouted], OFFICES, C, errors)
    assert kept == [ok] and ok.commute["worst_min"] == 40 and slow.commute["worst_min"] == 70
    assert "1 flats left out" in errors["commute"]


@pytest.mark.asyncio
async def test_a_stop_after_every_flat_routed_is_no_error():
    r = FakeRouter(_times(11.0, 40, 40))
    r.stopped, r.budget = "budget", 8
    errors = {}
    assert len(await commute.route_all([r], [L(lat=11.0)], OFFICES, C, errors)) == 1
    assert "commute" not in errors


@pytest.mark.asyncio
async def test_a_stop_that_leaves_flats_unrouted_says_how_many():
    r = FakeRouter(_times(11.0, 40, 40))
    r.stopped, r.budget = "budget", 8
    errors = {}
    await commute.route_all([r], [L(id="a", lat=11.0), L(id="b", lat=13.0)], OFFICES, C, errors)
    assert errors["commute"] == "route limit of 8 requests reached: 1 flats left out"


@pytest.mark.asyncio
async def test_gap_over_the_limit_is_dropped():
    class Lopsided(FakeRouter):
        async def seconds(self, a, b, slot):
            office = b if slot in commute.LOGIN else a
            return 20 * 60 if office[1] == 77.0 else 50 * 60

    offices = [{"label": "Me", "lat": 12.0, "lon": 77.0}, {"label": "Her", "lat": 12.0, "lon": 78.0}]
    l = L()
    assert await commute.route_all([Lopsided({})], [l], offices, C, {}) == []
    assert l.commute["gap_min"] == 30
    assert await commute.route_all([Lopsided({})], [l], offices, {**C, "max_gap_min": 30}, {}) == [l]


def test_prefilter_drops_far_and_lopsided_and_orders_by_balance():
    o1, o2 = (12.90, 77.60), (12.90, 77.70)        # ~10.8 km apart
    mid = L(id="mid", lat=12.90, lon=77.65)         # equal
    near1 = L(id="near1", lat=12.90, lon=77.62)     # 2.2 vs 8.7 km: too lopsided
    slight = L(id="slight", lat=12.92, lon=77.66)   # a bit off centre
    far = L(id="far", lat=13.30, lon=77.65)         # ~44 km from both
    nowhere = L(id="nowhere", lat=None, lon=None)
    out = commute.prefilter([slight, near1, far, mid, nowhere], o1, o2, 60, 10)
    assert [l.id for l in out] == ["mid", "slight"]
    assert "near1" in [l.id for l in commute.prefilter([near1], o1, o2, 60, 15)]  # a raised gap keeps it


def test_prefilter_keeps_a_flat_near_two_close_offices():
    flat = L(lat=12.95, lon=77.635)  # 0.5 vs 1.6 km: lopsided as a ratio, minutes apart by car
    assert commute.prefilter([flat], (12.95, 77.64), (12.95, 77.65), 60, 10) == [flat]


ROUTE = {"routes": [{"duration": "1800s"}]}


@pytest.mark.asyncio
async def test_router_shares_keys_between_nearby_flats_and_caches_them():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    a, b = L(id="a", lat=12.9401, lon=77.6601), L(id="b", lat=12.9404, lon=77.6596)  # same society
    with aioresponses() as m:
        m.post(GOOG, payload=ROUTE, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k3y", "car", 1200, datetime(2026, 12, 9).date())
            kept = await commute.route_all([r], [a, b], offices, C, {})
            assert len(kept) == 2 and calls(m) == 4 and r.calls == 4  # 2 people x (login + logout)
            body = next(iter(m.requests.values()))[0].kwargs["json"]
            assert body["travelMode"] == "DRIVE" and body["departureTime"].startswith("2026-12-09T")
            r2 = commute.Router(http, "k3y", "car", 1200, datetime(2026, 12, 9).date())
            await commute.route_all([r2], [L(id="c", lat=12.9402, lon=77.66)], offices, C, {})
        assert calls(m) == 4 and r2.calls == 0  # all from flat_routes
    assert store.cache_get("flat_routes", f"google|{commute.point((12.9401, 77.6601))}|12.950,77.640|wed0930|car") == 1800


@pytest.mark.asyncio
async def test_budget_cap_stops_routing_and_says_how_many_were_skipped():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    ls = [L(id=str(i), lat=12.94 + i * 0.01, lon=77.66) for i in range(3)]
    with aioresponses() as m:
        m.post(GOOG, payload=ROUTE, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k", "car", 4, datetime(2026, 12, 9).date())
            errors = {}
            kept = await commute.route_all([r], ls, offices, C, errors)
    assert calls(m) == 4 and kept == [ls[0]]
    assert errors["commute"] == "route limit of 4 requests reached: 2 flats left out"


@pytest.mark.asyncio
async def test_a_429_stops_routing_for_the_search():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    ls = [L(id=str(i), lat=12.94 + i * 0.01, lon=77.66) for i in range(3)]
    with aioresponses() as m:
        m.post(GOOG, status=429, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k", "car", 1200, datetime(2026, 12, 9).date())
            errors = {}
            assert await commute.route_all([r], ls, offices, C, errors) == []
    assert calls(m) <= 2 * commute.CONCURRENCY and "Google refused" in errors["commute"]  # one retry each
    assert "3 flats left out" in errors["commute"]


@pytest.mark.asyncio
async def test_router_paces_to_ten_a_second_and_retries_a_429_once(monkeypatch):
    slept, clock = [], [100.0]
    monkeypatch.setattr(commute, "monotonic", lambda: clock[0])

    async def sleep(s):
        slept.append(s)
        clock[0] += s

    with aioresponses() as m:
        m.post(GOOG, status=429)
        m.post(GOOG, payload=ROUTE, repeat=True)
        async with Http(sleep=sleep) as http:
            r = commute.Router(http, "k", "car", 1200, datetime(2026, 12, 9).date())
            got = [await r.seconds((12.95, 77.60 + i * 0.01), (12.93, 77.68), "wed0930") for i in range(4)]
    assert got == [1800] * 4 and r.stopped is None and calls(m) == 5
    # the 2 s backoff already spaces the retry; each later request waits its tenth of a second
    assert slept == pytest.approx([commute.RETRY_429_SECONDS, 0.1, 0.1, 0.1])


DAY = datetime(2026, 12, 9).date()


def test_google_duration_parsing():
    assert commute.google_seconds({"routes": [{"duration": "1234s"}]}) == 1234
    assert commute.google_seconds({"routes": [{"duration": "12.5s"}]}) == 12.5
    for bad in ({}, {"routes": []}, {"routes": [{}]}, {"routes": [{"duration": 5}]}, {"routes": [{"duration": "x"}]},
                None, {"routes": [{"duration": "s"}]}):
        assert commute.google_seconds(bad) is None


@pytest.mark.asyncio
async def test_google_router_posts_the_route_and_caches_it():
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": "1500s"}]})
        async with Http(sleep=_nosleep) as http:
            spent = [0]
            g = commute.Router(http, "gkey", "motorcycle", 1200, DAY, "google", spent)
            assert await g.seconds((12.95, 77.60), (12.93, 77.68), "wed1630") == 1500
            assert spent == [1] and g.calls == 1
            again = commute.Router(http, "gkey", "motorcycle", 1200, DAY, "google")
            assert await again.seconds((12.95, 77.60), (12.93, 77.68), "wed1630") == 1500 and again.calls == 0
    (req,) = m.requests[("POST", URL(commute.GOOGLE_URL))]
    kw = req.kwargs
    assert dict(kw["headers"]).items() >= {"X-Goog-Api-Key": "gkey", "X-Goog-FieldMask": "routes.duration"}.items()
    assert kw["json"] == {"origin": {"location": {"latLng": {"latitude": 12.95, "longitude": 77.6}}},
                          "destination": {"location": {"latLng": {"latitude": 12.93, "longitude": 77.68}}},
                          "travelMode": "TWO_WHEELER", "routingPreference": "TRAFFIC_AWARE_OPTIMAL",
                          "departureTime": "2026-12-09T16:30:00+05:30"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_google_refusing_the_key_stops_it(status):
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, status=status, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "g", "car", 1200, DAY, "google")
            errors = {}
            assert await commute.route_all([r], [L(lat=12.94, lon=77.66)], offices, C, errors) == []
    assert r.stopped == "key" and calls(m) <= commute.CONCURRENCY
    assert errors["commute"] == "Google refused the key; check it in Settings: 1 flats left out"


@pytest.mark.asyncio
async def test_the_google_key_never_reaches_the_log(caplog):
    import aiohttp
    secret = "GOOGSECRET99"
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, status=500)
        m.post(commute.GOOGLE_URL, exception=aiohttp.ClientConnectionError(f"failed X-Goog-Api-Key: {secret}"))
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": 7}]})
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, secret, "car", 1200, DAY, "google")
            for lon in (77.60, 77.62, 77.64):
                assert await r.seconds((12.95, lon), (12.93, 77.68), "wed0930") is None
    assert caplog.records and secret not in caplog.text
    assert "Google route failed: ClientConnectionError from " + commute.GOOGLE_URL in caplog.text


def aiohttp_error():
    import aiohttp
    return aiohttp.ClientConnectionError()


class GridRouter:
    """Minutes by point: times(p) -> (t1, t2); stops after `budget` points like the real budget."""
    def __init__(self, times, budget=10 ** 6):
        self.times, self.budget, self.stopped, self.asked = times, budget, None, set()

    async def seconds(self, a, b, slot):
        assert slot == commute.LOGIN[0]
        if a not in self.asked and len(self.asked) >= self.budget:
            self.stopped = "budget"
            return None
        self.asked.add(a)
        t = self.times(a)
        return None if t is None else t[0 if b == O1 else 1] * 60


O1, O2 = (12.95, 77.60), (12.95, 77.70)


async def _named(p):
    return f"{p[0]:.3f},{p[1]:.3f}"


def test_score_prefers_balanced():
    assert commute.score(30, 32) < commute.score(15, 55)


@pytest.mark.asyncio
async def test_grid_keeps_a_point_north_of_both_offices_when_its_times_balance():
    north = None

    async def name_of(p):  # only one known locality, ~9 km north of the midpoint
        nonlocal north
        if abs(p[0] - 13.03) < 0.014 and abs(p[1] - 77.65) < 0.014 and north in (None, p):
            north = p
            return "North"
        return None

    out = await commute.candidate_areas(O1, O2, 30, GridRouter(lambda p: (25, 26)), name_of)
    assert [c[0] for c in out] == ["North"] and out[0][3:] == [25, 26]


@pytest.mark.asyncio
async def test_ranking_prefers_30_32_over_15_55():
    def times(p):
        return (30, 32) if p[1] > 77.65 else (15, 55)
    out = await commute.candidate_areas(O1, O2, 30, GridRouter(times), _named)
    assert out and len(out) <= commute.CANDIDATES
    assert all(c[3:] == [30, 32] for c in out)


@pytest.mark.asyncio
async def test_budget_cap_stops_the_grid():
    r = GridRouter(lambda p: (20, 20), budget=3)
    out = await commute.candidate_areas(O1, O2, 30, r, _named)
    assert r.stopped == "budget" and len(out) == 3 and len(r.asked) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("budget, stopped, lookups", [(3, None, commute.COARSE_MAX), (10 ** 6, "429", 0)])
async def test_lookups_stop_once_routing_stopped(budget, stopped, lookups):
    asked = []

    async def name_of(p):
        asked.append(p)
        return "x"
    r = GridRouter(lambda p: (20, 20), budget=budget)
    r.stopped = stopped  # a 429 or a refused key before area finding even began
    await commute.candidate_areas(O1, O2, 30, r, name_of)
    assert len(asked) == lookups  # the budget stop during the coarse pass skips every refine lookup


@pytest.mark.asyncio
async def test_route_cache_reused_under_7_days_refetched_and_overwritten_after(monkeypatch):
    import time
    from core.config import config
    monkeypatch.setattr(config, "_data", {})
    monkeypatch.setattr(commute, "MIN_INTERVAL", 0)
    day = datetime(2026, 12, 16).date()
    k = f"google|{commute.point(O1)}|{commute.point(O2)}|wed0930|car"
    with aioresponses() as m:
        m.post(GOOG, payload={"routes": [{"duration": "600s"}]}, repeat=True)
        async with Http(sleep=_nosleep) as http:
            store.cache_put("flat_routes", {k: 1200.0}, now=time.time() - 6 * 86400)
            assert await commute.Router(http, "key", "car", 10, day).seconds(O1, O2, "wed0930") == 1200.0
            assert calls(m) == 0
            store.cache_put("flat_routes", {k: 1200.0}, now=time.time() - 8 * 86400)
            assert await commute.Router(http, "key", "car", 10, day).seconds(O1, O2, "wed0930") == 600.0
            assert calls(m) == 1
    assert store.cache_get("flat_routes", k) == 600.0


@pytest.mark.asyncio
async def test_locality_is_named_by_google_within_1_5_km_and_cached(monkeypatch):
    import re
    from core.config import config
    from flats import usage
    monkeypatch.setattr(config, "_data", {})
    near = {"results": [{"types": ["route"], "location": {"latitude": 12.95, "longitude": 77.65},
                         "addressComponents": [{"longText": "Some Road", "types": ["route"]}]},
                        {"types": ["sublocality", "political"], "location": {"latitude": 12.955, "longitude": 77.65},
                         "addressComponents": [{"longText": "Halfway", "types": ["sublocality", "political"]}]}]}
    far = {"results": [{"types": ["locality"], "location": {"latitude": 13.05, "longitude": 77.65},
                        "addressComponents": [{"longText": "Far", "types": ["locality"]}]}]}
    with aioresponses() as m:
        m.get(re.compile(r".*12\.950000,77\.650000.*"), payload=near)
        m.get(re.compile(r".*12\.900000,77\.650000.*"), payload=far)
        async with Http(sleep=_nosleep) as http:
            name = commute.Namer(http, "key")
            assert await name((12.95, 77.65)) == "Halfway"
            assert await name((12.95, 77.65)) == "Halfway"  # cached
            assert await name((12.90, 77.65)) is None
            assert await commute.Namer(http, "")((12.80, 77.65)) is None  # no Google: dropped
    assert calls(m) == 2 and usage.today("geocode") == 2 and usage.today("places") == 0
    (meth, url), reqs = next(iter(m.requests.items()))
    assert reqs[0].kwargs["headers"]["X-Goog-Api-Key"] == "key" and "key" not in str(url)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [dict(status=500), dict(exception=aiohttp_error()), dict(status=403)])
async def test_a_point_google_cannot_name_is_dropped_and_not_cached(monkeypatch, answer):
    import re
    from core.config import config
    from flats import usage
    monkeypatch.setattr(config, "_data", {})
    with aioresponses() as m:
        m.get(re.compile(r".*geocode.*"), repeat=True, **answer)
        async with Http(sleep=_nosleep) as http:
            name = commute.Namer(http, "key")
            assert await name((12.95, 77.65)) is None
            assert await name((12.96, 77.65)) is None
    assert store.cache_get("flat_places", "rev|" + commute.point((12.95, 77.65))) is None
    assert name.denied == (answer.get("status") == 403)
    assert calls(m) == (1 if name.denied else 2) == usage.today("geocode")  # 401/403 stops every later lookup


@pytest.mark.asyncio
async def test_reverse_lookups_stop_at_40_per_search_and_at_the_daily_cap(monkeypatch):
    import re
    from core.config import config
    from flats import usage
    monkeypatch.setattr(config, "_data", {"flats_google_geocode_per_day": 45, "flats_google_suggest_per_day": 0})
    with aioresponses() as m:
        m.get(re.compile(r".*geocode.*"), payload={"results": []}, repeat=True)
        async with Http(sleep=_nosleep) as http:
            name = commute.Namer(http, "key")
            for i in range(50):
                await name((12.0 + i * 0.01, 77.0))
            assert calls(m) == commute.GEOCODE_MAX == 40
            other = commute.Namer(http, "key")  # the next search: its own 40, but the day's cap is 45
            for i in range(10):
                await other((14.0 + i * 0.01, 77.0))
    assert calls(m) == 45 == usage.today("geocode") and usage.blocked("geocode") == "daily"
    assert usage.blocked("places") == "daily" and usage.today("places") == 0  # its own cap, never type-ahead's


@pytest.mark.asyncio
async def test_the_fine_grid_finds_a_better_point_between_coarse_ones():
    target = (12.99, 77.663)  # off the 3 km grid

    def times(p):
        d = commute.km(p, target)
        return (20 + d, 20 + d)
    coarse = set(commute.grid(((O1[0] + O2[0]) / 2, (O1[1] + O2[1]) / 2), 20, commute.COARSE_KM))
    out = await commute.candidate_areas(O1, O2, 30, GridRouter(times), _named)
    best = (out[0][1], out[0][2])
    assert best not in coarse and commute.km(best, target) < min(commute.km(p, target) for p in coarse)


@pytest.mark.asyncio
async def test_run_in_commute_mode_searches_localities_and_sorts_by_worst_commute(monkeypatch):
    from types import SimpleNamespace

    from aioresponses import CallbackResult

    from core.config import config
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": "k", "flats_route_budget": 1200})
    monkeypatch.setattr(commute, "MIN_INTERVAL", 0)  # pacing has its own test; real sleeps here
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    asked = []

    async def fetch(q, area, center, http):
        asked.append((area, center))
        return [L(source="nobroker", id="slow", lat=12.96, lon=77.65, price=20000),
                L(source="nobroker", id="cheap", lat=12.95, lon=77.65, price=25000),
                L(source="nobroker", id="dear", lat=12.951, lon=77.651, price=40000)]

    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})

    def route(url, json, **_):
        lats = {json[e]["location"]["latLng"]["latitude"] for e in ("origin", "destination")}
        return CallbackResult(payload={"routes": [{"duration": "2400s" if 12.96 in lats else "1800s"}]})

    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    async def cands(*_):
        return [["Halfway", 12.95, 77.65, 30, 30]]
    monkeypatch.setattr(commute, "candidate_areas", cands)
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload=OVERPASS_FX)
        m.post(GOOG, callback=route, repeat=True)
        out = await search.run(q)
    assert asked == [("Halfway", (12.95, 77.65))] and q.max_pages == 1
    assert out["commute_areas"] == ["Halfway"]
    assert out["offices"] == [{"label": "Me", "lat": 12.95, "lon": 77.60}, {"label": "Her", "lat": 12.95, "lon": 77.70}]
    assert [l["id"] for l in out["listings"]] == ["cheap", "dear", "slow"]
    assert [l["commute"]["worst_min"] for l in out["listings"]] == [30, 30, 40]
    assert all(l["geo"] == "listing" and l["nearby"] is not None for l in out["listings"])
    assert out["errors"] == {}


@pytest.mark.asyncio
async def test_candidate_matching_a_user_area_in_another_case_is_not_scraped_twice(monkeypatch):
    from types import SimpleNamespace

    from core.config import config
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": "k"})
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    store.geocode_put("koramangala, bengaluru", (12.95, 77.65))
    asked = []

    async def fetch(q, area, center, http):
        asked.append(area)
        return []

    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    q = Query(mode="rent", city="Bengaluru", areas=["koramangala"], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    async def cands(*_):
        return [["Koramangala", 12.951, 77.651, 30, 30], ["Halfway", 12.95, 77.66, 30, 31]]
    monkeypatch.setattr(commute, "candidate_areas", cands)
    await search.run(q)
    assert asked == ["koramangala", "Halfway"]


@pytest.mark.asyncio
@pytest.mark.parametrize("found, says", [
    ([], "no localities were found between the offices; add areas by hand"),
    (None, "locality search failed; add areas by hand")])
async def test_commute_search_with_no_areas_and_no_localities_says_so(monkeypatch, found, says):
    from core.config import config
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": "k"})

    async def cands(*_):
        if found is None:
            raise RuntimeError("down")
        return found
    monkeypatch.setattr(commute, "candidate_areas", cands)
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    out = await search.run(q)
    assert out["listings"] == [] and out["errors"]["commute"] == says and "commute_areas" not in out["errors"]


@pytest.mark.asyncio
@pytest.mark.parametrize("what, says", [
    ("denied", "Google refused the locality lookup: enable the Geocoding API for the Google key in Settings"),
    ("daily", "daily route limit reached (Flat finder settings); fewer localities searched"),
    ("budget", "half the daily route allowance used on localities (the rest is kept for flats); "
               "fewer localities searched")])
async def test_area_search_problems_land_in_commute_areas(monkeypatch, what, says):
    from types import SimpleNamespace

    from core.config import config
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": "k", "flats_route_budget": 150})
    seen = {}

    async def cands(o1, o2, max_min, router, namer):
        seen["budget"], router.spent[0] = router.budget, 7  # 7 area routes made with no per-search cap
        if what == "denied":
            namer.denied = True
        else:
            router.stopped = what
        return [["Halfway", 12.95, 77.65, 30, 30]]

    async def route_all(routers, kept, offices, c, errors):
        seen["flat_budget"], seen["flat_spent"] = routers[0].budget, routers[0].spent[0]
        routers[0].spent[0] += 2
        return []

    async def fetch(q, area, center, http):
        return [L(source="nobroker", id="a", lat=12.95, lon=77.65, price=20000)]
    monkeypatch.setattr(commute, "candidate_areas", cands)
    monkeypatch.setattr(commute, "route_all", route_all)
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    monkeypatch.setattr(search.nearby, "annotate", lambda *a: asyncio.sleep(0))
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    spent = [0]
    out = await search.run(q, spent=spent)
    assert out["errors"]["commute_areas"] == says and out["commute_areas"] == ["Halfway"]
    # area finding has no per-search cap; flats keep the whole per-search budget; each call counted once
    assert seen == {"budget": math.inf, "flat_budget": 150, "flat_spent": 0} and spent == [9]


@pytest.mark.asyncio
@pytest.mark.parametrize("geocode_limit, route_limit, limit, budget", [
    (None, None, 40, math.inf), (5, None, 5, math.inf), (5, 0, 0, 0), (None, 1, 0, 0), (None, 7, 40, 3)])
async def test_lookups_follow_the_callers_allowance(monkeypatch, geocode_limit, route_limit, limit, budget):
    from core.config import config
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": "k"})
    seen = {}

    async def cands(o1, o2, max_min, router, namer):
        seen["limit"], seen["budget"], namer.n = namer.limit, router.budget, 3
        return []
    monkeypatch.setattr(commute, "candidate_areas", cands)
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    used = [0]
    await search.run(q, route_limit=route_limit, geocode_limit=geocode_limit, geocode_spent=used)
    assert seen == {"limit": limit, "budget": budget} and used == [3]


@pytest.mark.asyncio
async def test_a_non_admins_locality_search_leaves_routes_for_the_flats(monkeypatch):
    from types import SimpleNamespace

    from core.config import config
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": "k", "flats_route_budget": 150})
    seen = {}

    async def cands(o1, o2, max_min, router, namer):
        seen["area_budget"], router.spent[0], router.stopped = router.budget, router.budget, "budget"
        return [["Halfway", 12.95, 77.65, 30, 30]]

    async def route_all(routers, kept, offices, c, errors):
        seen["flat_budget"] = routers[0].budget
        routers[0].spent[0] += routers[0].budget
        return []

    async def fetch(q, area, center, http):
        return [L(source="nobroker", id="a", lat=12.95, lon=77.65, price=20000)]
    monkeypatch.setattr(commute, "candidate_areas", cands)
    monkeypatch.setattr(commute, "route_all", route_all)
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    monkeypatch.setattr(search.nearby, "annotate", lambda *a: asyncio.sleep(0))
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    spent = [0]
    await search.run(q, route_limit=7, spent=spent)
    # localities stop at half the allowance (3); the flats still get the other 4
    assert seen == {"area_budget": 3, "flat_budget": 4} and spent == [7]


def test_position_outside_india_is_dropped_and_a_pole_gives_no_cells():
    assert (L(lat=90, lon=77.6).lat, L(lat=90, lon=77.6).lon) == (None, None)
    assert L(lat=12.97, lon=0).lat is None and L(lat=12.97, lon=77.6).lat == 12.97
    assert nearby.cells_around(89.99999, 77.6) == [] and len(nearby.cells_around(12.97, 77.6)) <= 9


@pytest.mark.asyncio
async def test_search_with_a_lat_90_listing_finishes(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    store.geocode_put("koramangala, bengaluru", (12.935, 77.624))
    store.geocode_put("north pole, bengaluru", (90.0, 77.624))

    async def fetch(q, area, center, http):
        return [L(id=f"pole-{area}", lat=90, lon=77.6, locality=area),
                L(id=f"ok-{area}", lat=None, lon=None, locality=area)]

    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    q = Query(mode="rent", city="Bengaluru", areas=["Koramangala", "North Pole"], sources=["nobroker"], society="any")
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload=OVERPASS_FX, repeat=True)
        out = await asyncio.wait_for(search.run(q), 10)
    got = {l["id"]: l for l in out["listings"]}
    assert set(got) == {"pole-Koramangala", "ok-Koramangala", "pole-North Pole", "ok-North Pole"}
    assert got["pole-Koramangala"]["lat"] == 12.935 and got["pole-Koramangala"]["geo"] == "area"
    assert got["pole-North Pole"]["lat"] is None and got["pole-North Pole"]["nearby"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("where", [(51.5, -0.12), None])
async def test_office_abroad_or_missing_ends_the_search_before_scraping(monkeypatch, where):
    from types import SimpleNamespace
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("london, bengaluru", where)
    asked = []

    async def fetch(q, area, center, http):
        asked.append(area)
        return []

    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "London"}]})
    with aioresponses() as m:  # any Overpass call would fail: nothing is mocked
        out = await search.run(q)
    assert asked == [] and out["listings"] == [] and calls(m) == 0
    assert out["errors"] == {"commute": "office Her not found on the map; try the tech park or area name"}


def test_corrupt_cache_row_is_a_miss():
    store.cache_put("flat_pois", {"good": [1], "bad": 0})
    db.get().execute("UPDATE flat_pois SET data='{not json' WHERE key='bad'")
    assert store.cache_get("flat_pois", "good") == [1] and store.cache_get("flat_pois", "bad") is None


# --- Query validation -------------------------------------------------------------------------------

OFF = [{"label": "Me", "address": "Embassy Tech Village"}, {"label": "Her", "address": "Manyata Tech Park"}]


def test_commute_query_defaults_and_areas_optional():
    q = Query(mode="rent", city="Bengaluru", areas=[], commute={"offices": OFF})
    assert q.commute == {"offices": [{**o, "place_id": ""} for o in OFF], "max_ttt_min": 60, "max_gap_min": 10, "travel_mode": "car"}
    assert q.max_pages == 1
    assert Query(mode="rent", city="B", areas=["x"]).max_pages == 2
    assert Query(mode="rent", city="B", areas=[], commute={"offices": OFF}, max_pages=3).max_pages == 3


@pytest.mark.parametrize("commute_value,says", [
    ("x", "object"),
    ({"offices": OFF[:1]}, "exactly two"),
    ({"offices": OFF * 2}, "exactly two"),
    ({"offices": [OFF[0], {"label": "", "address": "a"}]}, "label and an address"),
    ({"offices": [OFF[0], {"label": "a", "address": 3}]}, "label and an address"),
    ({"offices": [OFF[0], {"label": "a", "address": "b", "x": 1}]}, "label and an address"),
    ({"offices": OFF, "max_ttt_min": "60"}, "max_ttt_min"),
    ({"offices": OFF, "max_ttt_min": 1}, "max_ttt_min"),
    ({"offices": OFF, "max_ttt_min": True}, "max_ttt_min"),
    ({"offices": OFF, "max_gap_min": -1}, "max_gap_min"),
    ({"offices": OFF, "max_gap_min": float("nan")}, "max_gap_min"),
    ({"offices": OFF, "travel_mode": "bus"}, "travel_mode"),
    ({"offices": OFF, "speed": 3}, "unknown commute field"),
])
def test_commute_query_validation(commute_value, says):
    with pytest.raises(ValueError, match=says):
        Query(mode="rent", city="B", areas=["x"], commute=commute_value)


def test_nearby_required_validation():
    assert Query(mode="rent", city="B", areas=["x"], nearby_required=["gym", "gym", "metro"]).nearby_required \
        == ["gym", "metro"]
    with pytest.raises(ValueError, match="unknown nearby"):
        Query(mode="rent", city="B", areas=["x"], nearby_required=["spa"])
    with pytest.raises(ValueError, match="list of strings"):
        Query(mode="rent", city="B", areas=["x"], nearby_required="gym")
    with pytest.raises(ValueError, match="area"):
        Query(mode="rent", city="B", areas=[])


def test_listing_coerces_new_fields_from_stored_rows():
    l = L(geo="moon", approx="yes", nearby=[1], commute="x", nearby_score="3")
    assert (l.geo, l.approx, l.nearby, l.commute, l.nearby_score) == (None, False, None, None, None)


@pytest.mark.asyncio
async def test_an_office_falls_back_to_the_park_or_area_when_the_building_is_unknown():
    store.geocode_put("bangalore, india", (12.97, 77.59))  # the city's own position
    store.geocode_put("mahogany, manayata tech park, nagavara, bangalore", None)
    store.geocode_put("manayata tech park, nagavara, bangalore", None)
    store.geocode_put("nagavara, bangalore", (13.04, 77.62))  # ~8 km out: a place
    assert await search.geocode_office(None, "Mahogany, Manayata Tech Park, Nagavara", "Bangalore") == \
        ((13.04, 77.62), "Nagavara", False)
    assert await search.geocode_office(None, "Nagavara", "Bangalore") == ((13.04, 77.62), "Nagavara", True)
    assert await search.geocode_office(None, "Nagavara,", "Bangalore") == ((13.04, 77.62), "Nagavara", True)
    store.geocode_put("nowhere, bangalore", None)
    assert await search.geocode_office(None, "Nowhere", "Bangalore") is None
    store.geocode_put("far, bangalore", (51.5, -0.12))  # abroad is no hit
    assert await search.geocode_office(None, "Far", "Bangalore") is None
    # a fallback at the city centre, or as far out as a state, is never an office, however it is spelled
    for tail, where in (("Bangalore", (12.971, 77.591)), ("Bengaluru Urban", (12.972, 77.594)), ("Karnataka", (15.3, 75.7)),
                        ("India", (22.0, 79.0))):
        store.geocode_put(f"mahogany tower, {tail.lower()}, bangalore", None)
        store.geocode_put(f"{tail.lower()}, bangalore", where)
        assert await search.geocode_office(None, f"Mahogany Tower, {tail}", "Bangalore") is None
    # a neighbouring real place inside the band is a usable fallback (Delhi: "New Delhi" is ~5 km from the node)
    store.geocode_put("delhi, india", (28.66, 77.23))
    store.geocode_put("tower x, new delhi, delhi", None)
    store.geocode_put("new delhi, delhi", (28.61, 77.21))
    assert await search.geocode_office(None, "Tower X, New Delhi", "Delhi") == ((28.61, 77.21), "New Delhi", False)
    # a long address still tries its last part
    for t in ("a, b, c, d, park, bangalore", "b, c, d, park, bangalore", "c, d, park, bangalore"):
        store.geocode_put(t, None)
    store.geocode_put("park, bangalore", (13.0, 77.6))
    assert await search.geocode_office(None, "a, b, c, d, park", "Bangalore") == ((13.0, 77.6), "park", False)
    # the last part loses trailing words one at a time, keeping two ("... Service Road" -> "Bagmane Constellation")
    aquila = "Amazon Development Center, Aquila, Bagmane Constellation Service Road"
    for t in (aquila, "aquila, bagmane constellation service road", "bagmane constellation service road",
              "bagmane constellation service"):
        store.geocode_put(f"{t}, bangalore".lower(), None)
    store.geocode_put("bagmane constellation, bangalore", (12.98, 77.69))  # ~10 km out
    assert await search.geocode_office(None, aquila, "Bangalore") == \
        ((12.98, 77.69), "Bagmane Constellation", False)


def test_name_ok_drops_other_scripts_and_bare_stage_names():
    from flats.commute import name_ok
    assert name_ok("Jayanagar") and name_ok("HRBR Layout")
    assert not name_ok("ಹಿರಂಡಹಳ್ಳಿ") and not name_ok("2nd Stage") and not name_ok("")


@pytest.mark.asyncio
async def test_a_bad_first_name_does_not_hide_a_later_good_one(monkeypatch):
    import re
    from core.config import config
    monkeypatch.setattr(config, "_data", {})
    res = {"results": [{"types": ["sublocality"], "location": {"latitude": 12.95, "longitude": 77.65},
                        "addressComponents": [{"longText": "2nd Stage", "types": ["sublocality"]},
                                              {"longText": "BTM Layout", "types": ["sublocality"]}]}]}
    with aioresponses() as m:
        m.get(re.compile(r".*geocode.*"), payload=res)
        async with Http(sleep=_nosleep) as http:
            assert await commute.Namer(http, "key")((12.95, 77.65)) == "BTM Layout"
