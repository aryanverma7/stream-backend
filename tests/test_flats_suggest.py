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
