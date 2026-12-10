"""Office positions: Google first (Place Details for a suggestion's place_id, Geocoding for a typed address),
cached at most 30 days; OpenStreetMap (geocode_office) when Google is off, capped or failing."""
import re

import pytest
from aioresponses import CallbackResult, aioresponses

from core import db
from core.config import config
from flats import search, store, usage
from flats.models import Query
from flats.sources import Http

KEY = "office-google-key-1"
ADDR = re.compile(re.escape(search.ADDRESS_URL) + r"Manyata%20Tech%20Park(,|%2C)%20Bengaluru\?regionCode=in$")
HER = {"label": "Her", "address": "Manyata Tech Park", "place_id": ""}
ME = {"label": "Me", "address": "Embassy Tech Village", "place_id": "ChIJabc"}


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "office.db")
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": KEY})


@pytest.mark.asyncio
async def test_google_hit_wins_over_osm_key_in_header_only_and_cached():
    store.geocode_put("embassy tech village, bengaluru", (1.0, 1.0))  # what OSM would say
    seen = []

    def details(url, headers=None, **_):
        seen.append((str(url), headers))
        return CallbackResult(payload={"location": {"latitude": 12.93, "longitude": 77.69}})

    def address(url, headers=None, **_):
        seen.append((str(url), headers))
        return CallbackResult(payload={"results": [
            {"types": ["locality", "political"], "location": {"latitude": 12.97, "longitude": 77.59}},  # the city
            {"types": ["premise"], "location": {"latitude": 13.04, "longitude": 77.62}}]})

    async with Http() as http:
        with aioresponses() as m:
            m.get(search.PLACE_URL + "ChIJabc", callback=details)
            m.get(ADDR, callback=address)
            assert await search.google_office(http, ME, "Bengaluru", now=1000) == (12.93, 77.69)
            assert await search.google_office(http, HER, "Bengaluru", now=1000) == (13.04, 77.62)
            assert await search.google_office(http, ME, "Bengaluru", now=2000) == (12.93, 77.69)  # cached
            assert await search.google_office(http, HER, "Bengaluru", now=2000) == (13.04, 77.62)
    assert len(seen) == 2 and all(KEY not in u and h["X-Goog-Api-Key"] == KEY for u, h in seen)
    assert seen[0][1]["X-Goog-FieldMask"] == "location"
    assert usage.today("places", 1000) == 1 and usage.today("geocode", 1000) == 1


@pytest.mark.asyncio
async def test_place_id_miss_retries_the_typed_address_once():
    office = {**HER, "place_id": "ChIJgone"}
    async with Http() as http:
        with aioresponses() as m:
            m.get(search.PLACE_URL + "ChIJgone", status=404)
            m.get(ADDR, payload={"results": [{"types": ["premise"], "location": {"latitude": 13.04, "longitude": 77.62}}]})
            assert await search.google_office(http, office, "Bengaluru", now=1000) == (13.04, 77.62)
    assert usage.today("places", 1000) == 1 and usage.today("geocode", 1000) == 1


@pytest.mark.asyncio
async def test_only_a_city_level_answer_is_no_hit():
    async with Http() as http:
        with aioresponses() as m:
            m.get(ADDR, payload={"results": [{"types": ["locality", "political"],
                                              "location": {"latitude": 12.97, "longitude": 77.59}}]})
            assert await search.google_office(http, HER, "Bengaluru") is None


@pytest.mark.asyncio
async def test_cache_expires_after_30_days():
    async with Http() as http:
        with aioresponses() as m:
            m.get(search.PLACE_URL + "ChIJabc", payload={"location": {"latitude": 12.93, "longitude": 77.69}})
            m.get(search.PLACE_URL + "ChIJabc", payload={"location": {"latitude": 12.94, "longitude": 77.70}})
            assert await search.google_office(http, ME, "B", now=0) == (12.93, 77.69)
            assert await search.google_office(http, ME, "B", now=30 * 86400 - 1) == (12.93, 77.69)
            assert await search.google_office(http, ME, "B", now=30 * 86400 + 1) == (12.94, 77.70)


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg", [{"flats_google_geocode_per_day": 0}, {"flats_google_enabled": False},
                                 {"google_routes_api_key": ""}, {}])
async def test_capped_off_or_failing_google_gives_none_so_osm_is_used(cfg, caplog):
    config._data.update(cfg)
    called = []

    def fail(*a, **k):
        called.append(1)
        return CallbackResult(status=500, body=f"bad {KEY}")

    async with Http() as http:
        with aioresponses() as m:
            m.get(ADDR, callback=fail)
            assert await search.google_office(http, HER, "Bengaluru") is None
    assert called == ([1] if not cfg else [])
    assert all(KEY not in r.getMessage() for r in caplog.records)


def test_office_place_id_is_checked():
    q = Query(mode="rent", city="B", areas=["x"], commute={"offices": [
        {"label": "a", "address": "A", "place_id": "ChIJ-_1"}, {"label": "b", "address": "B"}]})
    assert [o["place_id"] for o in q.commute["offices"]] == ["ChIJ-_1", ""]
    with pytest.raises(ValueError, match="place id"):
        Query(mode="rent", city="B", areas=["x"], commute={"offices": [
            {"label": "a", "address": "A", "place_id": "../x?key=1"}, {"label": "b", "address": "B"}]})
