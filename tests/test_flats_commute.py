"""Flat finder: nearby essentials (Overpass), where coordinates came from, two-office commute (TomTom)."""
import re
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
TOMTOM = re.compile(r"^https://api\.tomtom\.com/routing/1/calculateRoute/.*")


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
    assert str(commute.next_wednesday(datetime(2026, 12, 9, 8, 59, tzinfo=ist))) == "2026-12-09"   # Wed, early
    assert str(commute.next_wednesday(datetime(2026, 12, 9, 9, 0, tzinfo=ist))) == "2026-12-16"
    assert str(commute.next_wednesday(datetime(2026, 12, 9, 17, 30, tzinfo=ist))) == "2026-12-16"  # Wed, late
    assert str(commute.next_wednesday(datetime(2026, 12, 10, 1, 0, tzinfo=ist))) == "2026-12-16"   # Thursday
    # 22:00 UTC Tuesday is already 03:30 Wednesday in Bangalore
    from datetime import timezone
    assert str(commute.next_wednesday(datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc))) == "2026-12-09"
    assert commute.depart_at(commute.next_wednesday(datetime(2026, 12, 7, tzinfo=ist)), "wed1630") \
        == "2026-12-09T16:30:00+05:30"


class FakeRouter:
    """seconds(a, b, slot) from a table keyed by the flat's lat and the slot."""

    def __init__(self, table, provider="tomtom"):
        self.table, self.stopped, self.budget, self.provider = table, None, 0, provider

    async def seconds(self, a, b, slot):
        flat = a if slot in commute.LOGIN else b
        return self.table.get((flat[0], slot))


def _times(lat, login, logout):
    return {(lat, "wed0900"): login[0] * 60, (lat, "wed1000"): login[1] * 60,
            (lat, "wed1630"): logout[0] * 60, (lat, "wed1730"): logout[1] * 60}


OFFICES = [{"label": "Me", "lat": 12.0, "lon": 77.0}, {"label": "Her", "lat": 12.0, "lon": 77.0}]
C = {"max_ttt_min": 60, "max_gap_min": 15}


@pytest.mark.asyncio
async def test_ttt_is_the_average_of_two_login_and_two_logout_slots():
    r = FakeRouter(_times(1.0, (30, 40), (50, 60)))
    assert await commute.person(r, (1.0, 0), (0, 0)) == (35, 55)
    s = commute.summary(["Me", "Her"], [{"tomtom": (35, 55)}, {"tomtom": (20, 30)}])
    tt = {"login_min": 35, "logout_min": 55, "ttt_min": 45}
    assert s == {"people": [{"label": "Me", **tt, "by_provider": {"tomtom": tt, "google": None}},
                            {"label": "Her", "login_min": 20, "logout_min": 30, "ttt_min": 25,
                             "by_provider": {"tomtom": {"login_min": 20, "logout_min": 30, "ttt_min": 25},
                                             "google": None}}],
                 "gap_min": 20, "worst_min": 45}


def test_the_longer_provider_sets_the_minutes_and_both_are_shown():
    s = commute.summary(["Me", "Her"], [{"tomtom": (35, 55), "google": (40, 60)},
                                        {"tomtom": (30, 30), "google": (20, 30)}])
    me, her = s["people"]
    assert (me["ttt_min"], me["login_min"], me["logout_min"]) == (50, 40, 60)
    assert me["by_provider"]["tomtom"]["ttt_min"] == 45 and me["by_provider"]["google"]["ttt_min"] == 50
    assert her["ttt_min"] == 30 and her["by_provider"]["google"]["ttt_min"] == 25
    assert s["worst_min"] == 50 and s["gap_min"] == 20


@pytest.mark.asyncio
async def test_one_provider_missing_uses_the_other_and_the_longer_one_filters():
    fast, slow = _times(11.0, (40, 40), (40, 40)), _times(11.0, (70, 70), (70, 70))
    ok = L(id="a", lat=11.0)
    errors = {}
    assert await commute.route_all([FakeRouter(fast), FakeRouter({}, "google")], [ok], OFFICES, C, errors) == [ok]
    assert ok.commute["people"][0]["by_provider"] == {"tomtom": {"login_min": 40, "logout_min": 40, "ttt_min": 40},
                                                      "google": None}
    assert errors == {}
    # Google says 70: the longer time is over max_ttt_min, so the flat goes
    assert await commute.route_all([FakeRouter(fast), FakeRouter(slow, "google")], [ok], OFFICES, C, {}) == []
    assert ok.commute["worst_min"] == 70


@pytest.mark.asyncio
async def test_route_all_keeps_short_and_equal_commutes():
    # both offices share coordinates here, so each flat's two people get the same times
    table = {**_times(11.0, (40, 40), (40, 40)), **_times(12.0, (70, 70), (70, 70))}
    r = FakeRouter(table)
    ok, slow, unrouted = L(id="a", lat=11.0), L(id="b", lat=12.0), L(id="c", lat=13.0)
    errors = {}
    kept = await commute.route_all([r], [ok, slow, unrouted], OFFICES, C, errors)
    assert kept == [ok] and ok.commute["worst_min"] == 40 and slow.commute["worst_min"] == 70
    assert "1 flats left out" in errors["commute"]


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


ROUTE = {"routes": [{"summary": {"travelTimeInSeconds": 1800}}]}


@pytest.mark.asyncio
async def test_router_shares_keys_between_nearby_flats_and_caches_them():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    a, b = L(id="a", lat=12.9401, lon=77.6601), L(id="b", lat=12.9404, lon=77.6596)  # same society
    with aioresponses() as m:
        m.get(TOMTOM, payload=ROUTE, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k3y", "car", 1200, datetime(2026, 12, 9).date())
            kept = await commute.route_all([r], [a, b], offices, C, {})
            assert len(kept) == 2 and calls(m) == 8 and r.calls == 8
            url = str(next(iter(m.requests))[1])
            assert "travelMode=car" in url and "departAt=2026-12-09T" in url and "traffic=true" in url
            r2 = commute.Router(http, "k3y", "car", 1200, datetime(2026, 12, 9).date())
            await commute.route_all([r2], [L(id="c", lat=12.9402, lon=77.66)], offices, C, {})
        assert calls(m) == 8 and r2.calls == 0  # all from flat_routes
    assert store.cache_get("flat_routes", f"tomtom|{commute.point((12.9401, 77.6601))}|12.950,77.640|wed0900|car") == 1800


@pytest.mark.asyncio
async def test_budget_cap_stops_routing_and_says_how_many_were_skipped():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    ls = [L(id=str(i), lat=12.94 + i * 0.01, lon=77.66) for i in range(3)]
    with aioresponses() as m:
        m.get(TOMTOM, payload=ROUTE, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k", "car", 8, datetime(2026, 12, 9).date())
            errors = {}
            kept = await commute.route_all([r], ls, offices, C, errors)
    assert calls(m) == 8 and kept == [ls[0]]
    assert errors["commute"] == "route limit of 8 requests reached: 2 flats left out"


@pytest.mark.asyncio
async def test_a_429_stops_routing_for_the_search():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    ls = [L(id=str(i), lat=12.94 + i * 0.01, lon=77.66) for i in range(3)]
    with aioresponses() as m:
        m.get(TOMTOM, status=429, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k", "car", 1200, datetime(2026, 12, 9).date())
            errors = {}
            assert await commute.route_all([r], ls, offices, C, errors) == []
    assert calls(m) <= 2 * commute.CONCURRENCY and "TomTom refused" in errors["commute"]  # one retry each
    assert "3 flats left out" in errors["commute"]


@pytest.mark.asyncio
async def test_router_paces_to_four_a_second_and_retries_a_429_once(monkeypatch):
    slept, clock = [], [100.0]
    monkeypatch.setattr(commute, "monotonic", lambda: clock[0])

    async def sleep(s):
        slept.append(s)
        clock[0] += s

    with aioresponses() as m:
        m.get(TOMTOM, status=429)
        m.get(TOMTOM, payload=ROUTE, repeat=True)
        async with Http(sleep=sleep) as http:
            r = commute.Router(http, "k", "car", 1200, datetime(2026, 12, 9).date())
            got = [await r.seconds((12.95, 77.60 + i * 0.01), (12.93, 77.68), "wed0900") for i in range(4)]
    assert got == [1800] * 4 and r.stopped is None and calls(m) == 5
    # the 2 s backoff already spaces the retry; each later request waits its quarter second
    assert slept == [commute.RETRY_429_SECONDS, 0.25, 0.25, 0.25]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_key_stops_routing(status):
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    ls = [L(id=str(i), lat=12.94 + i * 0.01, lon=77.66) for i in range(3)]
    with aioresponses() as m:
        m.get(TOMTOM, status=status, repeat=True)
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, "k", "car", 1200, datetime(2026, 12, 9).date())
            assert await commute.route_all([r], ls, offices, C, {}) == []
    assert r.stopped == "key" and calls(m) <= commute.CONCURRENCY


@pytest.mark.asyncio
async def test_the_tomtom_key_never_reaches_the_log(caplog):
    import aiohttp
    secret = "SECRETKEY123"
    with aioresponses() as m:
        m.get(TOMTOM, status=500)
        m.get(TOMTOM, exception=aiohttp.ClientConnectionError(f"failed https://api.tomtom.com/?key={secret}"))
        m.get(TOMTOM, payload={"nope": 1})
        m.get(TOMTOM, exception=ValueError(f"bad https://api.tomtom.com/x?key={secret}"))
        async with Http(sleep=_nosleep) as http:
            r = commute.Router(http, secret, "car", 1200, datetime(2026, 12, 9).date())
            for lon in (77.60, 77.62, 77.64, 77.66):  # a failed route returns None, never raises
                assert await r.seconds((12.95, lon), (12.93, 77.68), "wed0900") is None
    assert caplog.records and secret not in caplog.text and "key=" not in caplog.text
    assert "ValueError from https://api.tomtom.com/routing/1/calculateRoute/" in caplog.text


DAY = datetime(2026, 12, 9).date()


def test_google_duration_parsing():
    assert commute.google_seconds({"routes": [{"duration": "1234s"}]}) == 1234
    assert commute.google_seconds({"routes": [{"duration": "12.5s"}]}) == 12.5
    for bad in ({}, {"routes": []}, {"routes": [{}]}, {"routes": [{"duration": 5}]}, {"routes": [{"duration": "x"}]},
                None, {"routes": [{"duration": "s"}]}):
        assert commute.google_seconds(bad) is None


@pytest.mark.asyncio
async def test_google_router_posts_the_route_and_caches_it_apart_from_tomtom():
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, payload={"routes": [{"duration": "1500s"}]})
        m.get(TOMTOM, payload=ROUTE)
        async with Http(sleep=_nosleep) as http:
            spent = [0]
            g = commute.Router(http, "gkey", "motorcycle", 1200, DAY, "google", spent)
            t = commute.Router(http, "k", "motorcycle", 1200, DAY, "tomtom", spent)
            assert await g.seconds((12.95, 77.60), (12.93, 77.68), "wed1630") == 1500
            assert await t.seconds((12.95, 77.60), (12.93, 77.68), "wed1630") == 1800  # not Google's cached 1500
            assert spent == [2] and g.calls == t.calls == 2  # one budget for both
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
async def test_google_429_twice_stops_google_and_tomtom_carries_on():
    offices = [{"label": "Me", "lat": 12.95, "lon": 77.64}, {"label": "Her", "lat": 12.93, "lon": 77.68}]
    l = L(lat=12.94, lon=77.66)
    with aioresponses() as m:
        m.post(commute.GOOGLE_URL, status=429, repeat=True)
        m.get(TOMTOM, payload=ROUTE, repeat=True)
        async with Http(sleep=_nosleep) as http:
            rs = [commute.Router(http, "k", "car", 1200, DAY, "tomtom"), commute.Router(http, "g", "car", 1200, DAY, "google")]
            errors = {}
            assert await commute.route_all(rs, [l], offices, C, errors) == [l]
    assert rs[1].stopped == "429" and rs[0].stopped is None
    assert errors["commute"] == "Google refused more requests (daily limit?): some times are from one provider only"
    assert l.commute["people"][0]["by_provider"]["google"] is None and l.commute["worst_min"] == 30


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
                assert await r.seconds((12.95, lon), (12.93, 77.68), "wed0900") is None
    assert caplog.records and secret not in caplog.text
    assert "Google route failed: ClientConnectionError from " + commute.GOOGLE_URL in caplog.text


def test_candidate_localities_inside_the_ellipse_most_balanced_first():
    o1, o2 = (12.95, 77.60), (12.95, 77.70)
    places = [["Halfway", 12.95, 77.65], ["Halfway", 12.951, 77.651], ["Bit Off", 12.96, 77.62],
              ["Next To One", 12.95, 77.601], ["Far North", 13.20, 77.65], ["Slightly North", 12.99, 77.66]]
    out = commute.pick_places(places, o1, o2)
    assert [p[0] for p in out] == ["Halfway", "Slightly North", "Bit Off", "Next To One"]
    assert len(commute.pick_places([[f"P{i}", 12.95, 77.65] for i in range(20)], o1, o2)) == 12


@pytest.mark.asyncio
async def test_candidate_place_list_is_cached():
    fx = {"elements": [{"type": "node", "lat": 12.95, "lon": 77.65, "tags": {"place": "suburb", "name": "Halfway"}},
                       {"type": "node", "lat": 12.95, "lon": 77.66, "tags": {"place": "suburb"}}]}
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload=fx, repeat=True)
        async with Http(sleep=_nosleep) as http:
            assert await commute.candidate_areas(http, (12.95, 77.60), (12.95, 77.70)) == [["Halfway", 12.95, 77.65]]
            await commute.candidate_areas(http, (12.95, 77.60), (12.95, 77.70))
    assert calls(m) == 1


@pytest.mark.asyncio
async def test_run_in_commute_mode_searches_localities_and_sorts_by_worst_commute(monkeypatch):
    from types import SimpleNamespace

    from aioresponses import CallbackResult

    from core.config import config
    monkeypatch.setattr(config, "_data", {"tomtom_api_key": "k", "flats_route_budget": 1200})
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

    def route(url, **_):
        return CallbackResult(payload={"routes": [{"summary": {
            "travelTimeInSeconds": 2400 if "12.960" in url.path else 1800}}]})

    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload={"elements": [  # localities first, then nearby places
            {"type": "node", "lat": 12.95, "lon": 77.65, "tags": {"place": "suburb", "name": "Halfway"}}]})
        m.post(nearby.OVERPASS, payload=OVERPASS_FX)
        m.get(TOMTOM, callback=route, repeat=True)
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
    monkeypatch.setattr(config, "_data", {"tomtom_api_key": "k"})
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
    with aioresponses() as m:
        m.post(nearby.OVERPASS, payload={"elements": [
            {"type": "node", "lat": 12.951, "lon": 77.651, "tags": {"place": "suburb", "name": "Koramangala"}},
            {"type": "node", "lat": 12.95, "lon": 77.66, "tags": {"place": "suburb", "name": "Halfway"}}]})
        await search.run(q)
    assert asked == ["koramangala", "Halfway"]


@pytest.mark.asyncio
@pytest.mark.parametrize("overpass, says", [
    ({"payload": {"elements": []}}, "no localities were found between the offices; add areas by hand"),
    ({"status": 500}, "OpenStreetMap (Overpass) did not answer; add areas by hand")])
async def test_commute_search_with_no_areas_and_no_localities_says_so(monkeypatch, overpass, says):
    from core.config import config
    monkeypatch.setattr(config, "_data", {"tomtom_api_key": "k"})
    store.geocode_put("embassy, bengaluru", (12.95, 77.60))
    store.geocode_put("manyata, bengaluru", (12.95, 77.70))
    q = Query(mode="rent", city="Bengaluru", areas=[], sources=["nobroker"], society="any",
              commute={"offices": [{"label": "Me", "address": "Embassy"}, {"label": "Her", "address": "Manyata"}]})
    with aioresponses() as m:
        m.post(nearby.OVERPASS, repeat=True, **overpass)
        out = await search.run(q)
    assert out["listings"] == [] and out["errors"]["commute"] == says and "commute_areas" not in out["errors"]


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
    assert out["errors"] == {"commute": "office Her not found on the map"}


def test_corrupt_cache_row_is_a_miss():
    store.cache_put("flat_pois", {"good": [1], "bad": 0})
    db.get().execute("UPDATE flat_pois SET data='{not json' WHERE key='bad'")
    assert store.cache_get("flat_pois", "good") == [1] and store.cache_get("flat_pois", "bad") is None


# --- Query validation -------------------------------------------------------------------------------

OFF = [{"label": "Me", "address": "Embassy Tech Village"}, {"label": "Her", "address": "Manyata Tech Park"}]


def test_commute_query_defaults_and_areas_optional():
    q = Query(mode="rent", city="Bengaluru", areas=[], commute={"offices": OFF})
    assert q.commute == {"offices": OFF, "max_ttt_min": 60, "max_gap_min": 10, "travel_mode": "car"}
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
