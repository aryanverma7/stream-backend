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
