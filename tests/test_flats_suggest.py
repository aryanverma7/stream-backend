"""Type-ahead: Google Places Autocomplete (then Photon) answers are narrowed to Indian localities (areas) or any place (offices); failures are empty."""
import time

import pytest

from core import auth, db, server
from core.config import config
from flats import flats_api, suggest, usage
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


KEY = "sekret-google-key-123"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    db.use_path_for_tests(tmp_path / "suggest.db")
    suggest.cache.clear()
    monkeypatch.setattr(suggest, "google_cap_logged", "")
    monkeypatch.setattr(suggest, "photon_skip_until", 0.0)
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": KEY})


def _sg(text):
    return {"placePrediction": {"placeId": "x", "text": {"text": text}}}


GA = [{"value": "Baner", "label": "Baner, Pune, Maharashtra", "place_id": "x"},
      {"value": "Baner Road", "label": "Baner Road, Baner, Pune", "place_id": "x"}]
PA = [{"value": "Baner", "label": "Baner, Pune, Maharashtra"}]  # Photon's pick for "Baner", area
G = [_sg("Baner, Pune, Maharashtra, India"), _sg("Baner Road, Baner, Pune, Maharashtra, India"), _sg("Baner, Pune, Maharashtra"), {}]


def test_google_area_value_is_first_part_place_value_is_label():
    assert suggest.pick_google(G, "area") == GA
    assert suggest.pick_google(G, "place") == [
        {"value": "Baner, Pune, Maharashtra", "label": "Baner, Pune, Maharashtra", "place_id": "x"},
        {"value": "Baner Road, Baner, Pune", "label": "Baner Road, Baner, Pune", "place_id": "x"}]


def fake_session(calls, photon_ok=True, google_ok=True):
    """Photon via GET, Google via POST; each can fail. Records (method, url, headers, json) per call. A failure's
    text holds the URL and headers, as a careless log line would."""
    class R:
        def __init__(self, call): self.call = call
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def raise_for_status(self):
            if not (photon_ok if self.call[0] == "GET" else google_ok):
                raise TimeoutError(f"timed out: {self.call[1]} {self.call[2]}")
        async def text(self):
            return __import__("json").dumps({"features": F} if self.call[0] == "GET" else {"suggestions": G})

    class S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, headers=None):
            calls.append(("GET", url, headers, None))
            return R(calls[-1])
        def post(self, url, json=None, headers=None):
            calls.append(("POST", url, headers, json))
            return R(calls[-1])
    return S()


@pytest.mark.asyncio
async def test_google_first_wins_over_photon_with_key_in_header_only():
    calls = []
    got = await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls), now=1000)
    assert got == GA and len(calls) == 1
    method, url, headers, body = calls[0]
    assert method == "POST" and url == "https://places.googleapis.com/v1/places:autocomplete" and KEY not in url
    assert headers == {"X-Goog-Api-Key": KEY,
                       "X-Goog-FieldMask": "suggestions.placePrediction.text.text,suggestions.placePrediction.placeId"}
    assert body == {"input": "Baner, Pune", "includedRegionCodes": ["in"], "languageCode": "en",
                    "includedPrimaryTypes": ["sublocality", "neighborhood", "locality"]}


@pytest.mark.asyncio
async def test_google_failure_falls_back_to_photon():
    calls = []
    got = await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, google_ok=False))
    assert [c[0] for c in calls] == ["POST", "GET"] and got == PA
    assert "photon" in calls[1][1] and calls[1][2] == {"User-Agent": "flat-finder (personal)"}


@pytest.mark.asyncio
async def test_google_place_body_has_no_city_and_no_types():
    calls = []
    got = await suggest.lookup("Baner Road", "Pune", "place", session=fake_session(calls))
    assert calls[0][3] == {"input": "Baner Road", "includedRegionCodes": ["in"], "languageCode": "en"}
    assert got[0] == {"value": "Baner, Pune, Maharashtra", "label": "Baner, Pune, Maharashtra", "place_id": "x"}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "  "])
async def test_no_key_uses_photon_only(key):
    config._data["google_routes_api_key"] = key
    calls = []
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls)) == PA
    assert [c[0] for c in calls] == ["GET"]


@pytest.mark.asyncio
async def test_capped_google_falls_back_to_photon_and_resets_next_day(caplog):
    config._data["flats_google_suggest_per_day"] = 2
    noon = time.mktime((2026, 12, 9, 12, 0, 0, 0, 0, -1))
    calls = []
    for q in ("Baner", "Aundh"):
        assert await suggest.lookup(q, "Pune", "area", session=fake_session(calls, photon_ok=False), now=noon)
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False), now=noon)  # cache hit
    assert [c[0] for c in calls].count("POST") == 2 and usage.today("places", noon) == 2
    calls.clear()
    caplog.set_level("INFO")
    for q in ("Wakad", "Hinjewadi"):  # cap reached: Google not asked, Photon answers
        assert await suggest.lookup(q, "Pune", "area", session=fake_session(calls), now=noon + 60) == PA
    assert [c[0] for c in calls] == ["GET", "GET"]
    suggest.cache.clear()
    assert sum("daily cap" in r.getMessage() for r in caplog.records) == 1
    calls.clear()
    got = await suggest.lookup("Wakad", "Pune", "area", session=fake_session(calls, photon_ok=False), now=noon + 86400)
    assert got and [c[0] for c in calls].count("POST") == 1 and usage.today("places", noon + 86400) == 1


@pytest.mark.asyncio
async def test_google_cap_zero_or_stopped_uses_photon_only():
    for cfg in ({"flats_google_suggest_per_day": 0}, {"flats_google_enabled": False}):
        config._data.update(cfg)
        suggest.cache.clear()
        calls = []
        assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls)) == PA
        assert [c[0] for c in calls] == ["GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg", [{"flats_google_suggest_per_day": 0}, {"google_routes_api_key": ""}, {"google": "fails"}])
async def test_photon_failure_skips_photon_for_ten_minutes(cfg):
    config._data.update(cfg)
    g_ok = "google" not in cfg
    calls = []
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, photon_ok=False, google_ok=g_ok), now=1000) == []
    calls.clear()  # within 10 minutes: Photon not asked, nothing cached
    assert await suggest.lookup("Aundh", "Pune", "area", session=fake_session(calls, google_ok=g_ok), now=1599) == []
    assert "GET" not in [c[0] for c in calls] and not suggest.cache
    assert await suggest.lookup("Baner", "Pune", "area", session=fake_session(calls, google_ok=g_ok), now=1601) == PA


def test_google_cap_default_is_100():
    assert all(suggest._google_allowed(1000.0) for _ in range(100)) and not suggest._google_allowed(1000.0)


def test_google_count_survives_a_fresh_module_state(tmp_path):
    import importlib
    config._data["flats_google_suggest_per_day"] = 3
    assert all(suggest._google_allowed(1000.0) for _ in range(3))
    importlib.reload(suggest)  # a restart: in-memory state gone, app.db kept
    assert not suggest._google_allowed(1000.0) and usage.today("places", 1000.0) == 3


def _google_errors():
    """Google failures whose own text would carry the key if anyone logged it."""
    import types
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    url = URL(suggest.GOOGLE_URL)
    info = aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict({"X-Goog-Api-Key": KEY})), url)
    conn = types.SimpleNamespace(host=f"{KEY}.places.googleapis.com", port=443, ssl=True)
    return {
        "401": aiohttp.ClientResponseError(info, (), status=401, message=f"API key not valid: {KEY}"),
        "connector": aiohttp.ClientConnectorError(conn, OSError(111, f"refused X-Goog-Api-Key={KEY}")),
        "timeout": TimeoutError(f"timed out: {url} X-Goog-Api-Key={KEY}"),
        "bad_json": None,  # answered 200 with a body that is not JSON
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["401", "connector", "timeout", "bad_json"])
async def test_google_failures_never_leak_the_key(how, caplog, tmp_path):
    from flats import alerts
    db.use_path_for_tests(tmp_path / "suggest.db")
    err = _google_errors()[how]

    class R:
        def __init__(self, photon): self.photon = photon
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def raise_for_status(self):
            if self.photon:
                raise TimeoutError("photon timed out")
            if err is not None:
                raise err
        async def text(self): return f"<html>X-Goog-Api-Key: {KEY} oops</html>"

    class S:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def get(self, url, headers=None): return R(True)
        def post(self, url, json=None, headers=None): return R(False)

    with caplog.at_level("DEBUG"):
        assert await suggest.lookup("Baner", "Pune", "area", session=S()) == []
    assert caplog.records and not suggest.cache
    for rec in caplog.records:
        text = rec.getMessage()
        assert KEY not in text and "X-Goog-Api-Key" not in text and rec.exc_info is None
        assert not any(isinstance(a, BaseException) for a in (rec.args or ()))
        if err is not None:
            assert str(err) not in text
    assert all(KEY not in a["message"] for a in alerts.recent())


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
    config._data["google_routes_api_key"] = ""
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
