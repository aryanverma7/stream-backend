"""Type-ahead: Photon answers are narrowed to Indian localities (areas) or any place (offices); failures are empty."""
import pytest

from core import auth, db, server
from core.config import config
from flats import flats_api, suggest
from aiohttp.test_utils import TestClient, TestServer

F = [
    {"properties": {"name": "Baner", "osm_value": "suburb", "city": "Pune", "state": "Maharashtra", "countrycode": "IN"}},
    {"properties": {"name": "Baner Road", "osm_value": "residential", "type": "street", "city": "Pune", "countrycode": "IN"}},
    {"properties": {"name": "Baner", "osm_value": "suburb", "city": "Pune", "state": "Maharashtra", "countrycode": "IN"}},
    {"properties": {"name": "Banerji", "osm_value": "suburb", "countrycode": "NP"}},
]


def test_area_keeps_localities_once_india_only():
    assert suggest.pick(F, "area") == [{"value": "Baner", "label": "Baner, Pune, Maharashtra"}]


def test_place_keeps_streets_with_full_label():
    got = suggest.pick(F, "place")
    assert {"value": "Baner Road, Pune", "label": "Baner Road, Pune"} in got and len(got) == 2


@pytest.mark.asyncio
async def test_short_or_bad_input_is_empty_without_a_call():
    assert await suggest.lookup("b", "Pune", "area") == []
    assert await suggest.lookup("baner", "Pune", "nope") == []


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    suggest.cache.clear()
    monkeypatch.setattr(suggest, "photon_skip_until", 0.0)
    monkeypatch.setattr(suggest.search, "nominatim_wait", lambda max_wait=None: 0)


NOM = [
    {"category": "place", "type": "suburb", "name": "Baner", "display_name": "Baner, Pune City, Pune, Maharashtra, 411045, India"},
    {"category": "highway", "type": "residential", "name": "Baner Road", "display_name": "Baner Road, Baner, Pune, Maharashtra, India"},
]
BOUNDARIES = [
    {"category": "boundary", "type": "administrative", "addresstype": "state", "name": "Maharashtra", "display_name": "Maharashtra, India"},
    {"category": "boundary", "type": "postal_code", "addresstype": "postcode", "name": "411045", "display_name": "411045, Pune, Maharashtra, India"},
    {"category": "boundary", "type": "administrative", "addresstype": "suburb", "name": "Aundh", "display_name": "Aundh, Pune, Maharashtra, India"},
]


def test_nominatim_area_drops_states_and_postcodes():
    assert suggest.pick_nominatim(BOUNDARIES, "area") == [{"value": "Aundh", "label": "Aundh, Pune, Maharashtra"}]


def test_nominatim_wait_does_not_claim_a_far_slot(monkeypatch):
    monkeypatch.undo()  # the real limiter
    clock = [100.0]
    monkeypatch.setattr(suggest.search.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(suggest.search, "_last_geocode", 0.0)
    assert suggest.search.nominatim_wait(max_wait=2) == 0
    assert suggest.search.nominatim_wait(max_wait=2) == 1
    assert suggest.search.nominatim_wait(max_wait=2) == 2
    assert suggest.search.nominatim_wait(max_wait=2) is None  # 3 s out: refused, nothing claimed
    assert suggest.search._last_geocode == 102.0
    assert suggest.search.nominatim_wait() == 3  # geocoding still gets the next slot


@pytest.mark.asyncio
async def test_busy_nominatim_gives_empty_without_asking_or_caching(monkeypatch):
    monkeypatch.setattr(suggest.search, "nominatim_wait", lambda max_wait=None: None)
    calls = []
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False)) == []
    assert len(calls) == 1 and "photon" in calls[0] and not suggest.cache


def fake_session(calls, photon_ok=True, nominatim_ok=True):
    """A session whose Photon/Nominatim answers can each fail; records every URL asked."""
    class R:
        def __init__(self, url): self.url = url
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def raise_for_status(self):
            if not (photon_ok if "photon" in self.url else nominatim_ok):
                raise TimeoutError()
        async def text(self): return __import__("json").dumps({"features": F} if "photon" in self.url else NOM)

    class S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, headers=None):
            calls.append(url)
            return R(url)
    return S()


@pytest.mark.asyncio
async def test_photon_failure_falls_back_to_nominatim_and_skips_photon_for_ten_minutes():
    calls = []
    got = await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False), now=1000)
    assert got == [{"value": "Baner", "label": "Baner, Pune City, Pune"}]
    assert "photon" in calls[0] and "nominatim" in calls[1] and "format=jsonv2" in calls[1] and "countrycodes=in" in calls[1]
    calls.clear()
    await suggest.lookup("Aundh", "Pune", "area", session=fake_session(calls), now=1000 + 599)
    assert len(calls) == 1 and "nominatim" in calls[0]  # still in the skip window
    calls.clear()
    got = await suggest.lookup("Wakad", "Pune", "area", session=fake_session(calls), now=1000 + 600)
    assert len(calls) == 1 and "photon" in calls[0] and got == [{"value": "Baner", "label": "Baner, Pune, Maharashtra"}]


def test_nominatim_place_keeps_anything():
    assert [x["value"] for x in suggest.pick_nominatim(NOM, "place")] == ["Baner, Pune City, Pune", "Baner Road, Baner, Pune"]


@pytest.mark.asyncio
async def test_both_failing_is_empty_and_not_cached():
    calls = []
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, False, False)) == []
    assert len(calls) == 2 and not suggest.cache


@pytest.mark.asyncio
async def test_failure_is_empty_and_not_cached(monkeypatch):
    suggest.cache.clear()

    class Boom:
        async def __aenter__(self): raise OSError("down")
        async def __aexit__(self, *a): return False

    assert await suggest.lookup("baner", "Pune", "area", session=Boom()) == []
    assert not suggest.cache


@pytest.mark.asyncio
async def test_route_needs_a_session_and_limits_quietly(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "s.db")
    out = tmp_path / "out"; (out / "_next").mkdir(parents=True); (out / "index.html").write_text("x")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "site_out_dir": str(out)})

    async def fake(q, city, kind): return [{"value": q, "label": q}]
    monkeypatch.setattr(suggest, "lookup", fake)
    monkeypatch.setattr(flats_api, "SUGGESTS_PER_MINUTE", 2)
    flats_api.suggested.clear()
    c = TestClient(TestServer(server.build_app())); await c.start_server()
    try:
        assert (await c.get("/api/flats/suggest?q=ba")).status in (401, 302)
        h = {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session('aryan', 'admin')}"}
        for _ in range(2):
            assert (await (await c.get("/api/flats/suggest?q=ba", headers=h)).json())["items"]
        assert (await (await c.get("/api/flats/suggest?q=ba", headers=h)).json()) == {"items": []}
    finally:
        await c.close()


@pytest.mark.asyncio
async def test_lookup_success_builds_url_picks_and_caches():
    suggest.cache.clear()
    calls = []

    class R:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def raise_for_status(self): pass
        async def text(self): return __import__("json").dumps({"features": F})

    class S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, headers=None):
            calls.append(url)
            return R()

    got = await suggest.lookup("Baner", "Pune", "area", session=S())
    assert got == [{"value": "Baner", "label": "Baner, Pune, Maharashtra"}]
    assert "q=Baner%2C+Pune" in calls[0] and "bbox=68%2C6%2C98%2C36" in calls[0]
    assert await suggest.lookup("baner", "pune", "area", session=S()) == got
    assert len(calls) == 1


def test_browser_status_and_options(monkeypatch):
    import importlib.util
    from flats import browser
    monkeypatch.setattr(config, "_data", {"flats_browser": "off"})
    assert browser.status() == {"mode": "off", "installed": None} and not browser.usable()
    monkeypatch.setattr(config, "_data", {"flats_browser": "camoufox"})
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: None)
    assert browser.status() == {"mode": "camoufox", "installed": False} and not browser.usable()
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: object())
    assert browser.usable()
    # nodriver also needs Chrome on the machine
    monkeypatch.setattr(config, "_data", {"flats_browser": "nodriver"})
    monkeypatch.setattr(browser.os.path, "isdir", lambda p: False)
    monkeypatch.setattr(browser.shutil, "which", lambda n: None)
    assert browser.status() == {"mode": "nodriver", "installed": False} and not browser.usable()
    monkeypatch.setattr(browser.os.path, "isdir", lambda p: p == browser.CHROME_APP)
    assert browser.status() == {"mode": "nodriver", "installed": True} and browser.usable()
