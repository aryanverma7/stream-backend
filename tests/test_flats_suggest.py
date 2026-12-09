"""Type-ahead: Photon (then Geoapify) answers are narrowed to Indian localities (areas) or any place (offices); failures are empty."""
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


KEY = "sekret-geo-key-123"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    suggest.cache.clear()
    monkeypatch.setattr(suggest, "photon_skip_until", 0.0)
    monkeypatch.setattr(config, "_data", {"geoapify_api_key": KEY})


GEO = [
    {"properties": {"result_type": "suburb", "name": "Baner", "formatted": "Baner, Pune City, Pune, Maharashtra, 411045, India"}},
    {"properties": {"result_type": "street", "name": "Baner Road", "formatted": "Baner Road, Baner, Pune, Maharashtra, India"}},
    {"properties": {"result_type": "state", "name": "Maharashtra", "formatted": "Maharashtra, India"}},
    {"properties": {"result_type": "postcode", "name": "411045", "formatted": "411045, Pune, Maharashtra, India"}},
    {"properties": {"result_type": "amenity", "name": "Cafe", "formatted": "Cafe, Baner, Pune, India"}},
]


def test_geoapify_area_keeps_localities_only():
    assert suggest.pick_geoapify(GEO, "area") == [{"value": "Baner", "label": "Baner, Pune City, Pune"}]


def test_geoapify_place_keeps_anything():
    assert len(suggest.pick_geoapify(GEO, "place")) == 5


def fake_session(calls, photon_ok=True, geo_ok=True, headers=None):
    """A session whose Photon/Geoapify answers can each fail; records every URL asked. A failure's text holds
    the URL, as aiohttp's does."""
    class R:
        def __init__(self, url): self.url = url
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def raise_for_status(self):
            if not (photon_ok if "photon" in self.url else geo_ok):
                raise TimeoutError(f"timed out: {self.url}")
        async def text(self): return __import__("json").dumps({"features": F if "photon" in self.url else GEO})

    class S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, headers=None, _seen=headers):
            calls.append(url)
            if _seen is not None:
                _seen.append(headers)
            return R(url)
    return S()


@pytest.mark.asyncio
async def test_photon_gets_the_user_agent_and_geoapify_none():
    calls, headers = [], []
    await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False, headers=headers), now=1000)
    assert headers == [{"User-Agent": "flat-finder (personal)"}, None]


@pytest.mark.asyncio
async def test_photon_failure_falls_back_to_geoapify_and_skips_photon_for_ten_minutes():
    calls = []
    got = await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False), now=1000)
    assert got == [{"value": "Baner", "label": "Baner, Pune City, Pune"}]
    assert "photon" in calls[0] and calls[1].startswith(suggest.GEOAPIFY_URL + "?")
    assert "filter=countrycode%3Ain" in calls[1] and "limit=8" in calls[1] and f"apiKey={KEY}" in calls[1]
    calls.clear()
    await suggest.lookup("Aundh", "Pune", "area", session=fake_session(calls), now=1000 + 599)
    assert len(calls) == 1 and "geoapify" in calls[0]  # still in the skip window
    calls.clear()
    got = await suggest.lookup("Wakad", "Pune", "area", session=fake_session(calls), now=1000 + 600)
    assert len(calls) == 1 and "photon" in calls[0] and got == [{"value": "Baner", "label": "Baner, Pune, Maharashtra"}]


@pytest.mark.asyncio
async def test_no_key_gives_empty_without_asking_or_caching():
    config._data["geoapify_api_key"] = " "
    calls = []
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False)) == []
    assert len(calls) == 1 and "photon" in calls[0] and not suggest.cache


@pytest.mark.asyncio
async def test_both_failing_is_empty_uncached_and_key_never_logged(caplog):
    calls = []
    with caplog.at_level("DEBUG"):
        assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, False, False)) == []
    assert len(calls) == 2 and not suggest.cache
    assert caplog.records and KEY not in caplog.text and "geoapify.com" not in caplog.text


def _geo_errors():
    """Geoapify failures whose own text would carry the key if anyone logged it."""
    import types
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    url = URL(f"{suggest.GEOAPIFY_URL}?text=Baner&apiKey={KEY}")
    info = aiohttp.RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
    key = types.SimpleNamespace(host=f"apiKey={KEY}.geoapify.com", port=443, ssl=True)
    return {
        "response": aiohttp.ClientResponseError(info, (), status=401, message=f"bad apiKey={KEY}"),
        "connector": aiohttp.ClientConnectorError(key, OSError(111, f"refused apiKey={KEY}")),
        "timeout": TimeoutError(f"timed out: {url}"),
        "bad_json": None,  # answered 200 with a body that is not JSON
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["response", "connector", "timeout", "bad_json"])
async def test_geoapify_failures_never_leak_the_key(how, caplog, tmp_path):
    from flats import alerts
    db.use_path_for_tests(tmp_path / "suggest.db")
    err = _geo_errors()[how]

    class R:
        def __init__(self, url): self.url = url
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def raise_for_status(self):
            if "photon" in self.url:
                raise TimeoutError(f"timed out: {self.url}")
            if err is not None:
                raise err
        async def text(self): return f"<html>apiKey={KEY} oops</html>"

    class S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, headers=None): return R(url)

    with caplog.at_level("DEBUG"):
        assert await suggest.lookup("Baner", "Pune", "area", session=S()) == []
    assert caplog.records
    for rec in caplog.records:
        text = rec.getMessage()
        assert KEY not in text and "apiKey" not in text and rec.exc_info is None
        assert not any(isinstance(a, BaseException) for a in (rec.args or ()))
        if err is not None:
            assert str(err) not in text
    assert all(KEY not in a["message"] and "apiKey" not in a["message"] for a in alerts.recent())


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
