"""Task 079: scraper alerts, their admin routes, and where search raises them."""
import json
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from core import auth, db, server
from core.config import config
from flats import alerts, blocks, browser, search, store
from flats.sources import Blocked

PROXY = "http://bob:hunter2pass@proxy.example:8000"


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "alerts.db")
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    (out / "index.html").write_text("<p>hi</p>")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "editor_github_username": "cutguy",
                                          "site_out_dir": str(out), "flats_open_login": True,
                                          "flats_proxies": [PROXY]})


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, auth.role_for_username(user))}"}


def test_messages_are_redacted_and_capped():
    alerts.add("housing", "blocked", f"failed via {PROXY} with password=abc123 and bob:hunter2pass@x " + "y" * 500)
    msg = alerts.recent()[0]["message"]
    assert "hunter2pass" not in msg and "bob:" not in msg and "abc123" not in msg
    assert len(msg) == alerts.MAX_CHARS


def test_malformed_proxy_does_not_raise_and_is_masked(monkeypatch):
    bad = "http://bob:hun[ter2@proxy.example:8000"
    monkeypatch.setitem(config._data, "flats_proxies", [bad])
    assert alerts.add("housing", "blocked", f"failed via {bad} and again hun[ter2 alone") is not None
    msg = alerts.recent()[0]["message"]
    assert "hun[ter2" not in msg and "bob" not in msg


def test_add_never_raises_on_db_failure(monkeypatch):
    def boom():
        raise RuntimeError("db gone")
    monkeypatch.setattr(alerts, "_c", boom)
    assert alerts.add("housing", "blocked", "x") is None


@pytest.mark.asyncio
async def test_search_survives_a_failing_alert_store(monkeypatch):
    async def blocked(q, area, center, http):
        raise Blocked("403")

    async def nothing(*a, **k):
        return None

    def boom():
        raise RuntimeError("db gone")

    store.geocode_put("baner, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=blocked)})
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    monkeypatch.setattr(alerts, "_c", boom)
    q = search.Query(mode="rent", city="Pune", areas=["Baner"], sources=["nobroker"], society="any")
    res = await search.run(q, user="aryan")
    assert res is not None and blocks.wait("source:nobroker") is not None


def test_mem_refusal_recorded_even_when_alerts_fail(monkeypatch):
    from flats import mem_api

    def boom(*a, **k):
        raise RuntimeError("alerts down")
    monkeypatch.setattr(mem_api.alerts, "add", boom)
    with pytest.raises(RuntimeError):
        mem_api._paused(999, "nobroker", "403 /login", user="aryan")
    assert blocks.wait(mem_api._ukey("aryan", "nobroker")) is not None


@pytest.mark.asyncio
async def test_blocked_source_stops_alerts_and_dms_once_a_day(monkeypatch):
    """Task 103: a block page stops that source's remaining areas, the alert names the source and the backoff end
    (no URL), and the streamer gets one DM per source per day."""
    asked = []

    async def blocked(q, area, center, http):
        asked.append(area)
        raise Blocked("page from /in/rent/bangalore/horamavu-P123")

    async def nothing(*a, **k):
        return None

    lt = time.localtime()
    noon = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 12, 0, 0, 0, 0, -1))  # never crosses local midnight
    monkeypatch.setattr(time, "time", lambda: noon)
    for a in ("baner", "aundh"):
        store.geocode_put(f"{a}, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"housing": SimpleNamespace(fetch=blocked)})
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    q = search.Query(mode="rent", city="Pune", areas=["Baner", "Aundh"], sources=["housing"], society="any")
    await search.run(q, user="aryan")
    assert asked == ["Baner"]
    msg = alerts.last_for("housing")["message"]
    assert msg.startswith("housing blocked by the site, backing off until ") and "/" not in msg and "P123" not in msg
    alerts.notify_blocked("housing", "again", now=noon + 700)  # same day: deduped
    rows = [tuple(r) for r in db.get().execute("SELECT recipient_role, dedupe_key, content FROM dm_outbox")]
    day = time.strftime("%Y-%m-%d", time.localtime(noon))
    assert rows == [("streamer", f"flats_blocked:housing:{day}", "Flat finder: " + msg)]


def test_blocked_dm_failure_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("outbox down")
    monkeypatch.setattr(alerts.notify_outbox, "enqueue", boom)
    alerts.notify_blocked("housing", "x")


def test_mem_sign_in_refusal_alerts_but_never_dms():
    from editor import notify_outbox
    from flats import mem_api
    notify_outbox.ensure_schema()
    mem_api._paused(999, "nobroker", "403 /login?phone=9999999999", user="aryan")
    assert alerts.last_for("nobroker")["kind"] == "blocked"
    assert db.get().execute("SELECT COUNT(*) FROM dm_outbox").fetchone()[0] == 0


def test_same_source_and_kind_is_deduped_for_ten_minutes():
    assert alerts.add("nobroker", "blocked", "a", now=1000) is not None
    assert alerts.add("nobroker", "blocked", "b", now=1000 + 599) is None
    assert alerts.add("nobroker", "cooldown", "c", now=1100) is not None  # another kind
    assert alerts.add("housing", "blocked", "d", now=1100) is not None  # another source
    assert alerts.add("nobroker", "blocked", "e", now=1000 + 601) is not None
    assert len(alerts.recent()) == 4


def test_prune_keeps_newest_500_and_30_days():
    now = 10_000_000.0
    alerts.add("old", "blocked", "x", now=now - 31 * 86400)
    for i in range(alerts.KEEP + 5):
        alerts.add(f"s{i}", "blocked", "x", now=now + i)
    rows = alerts.recent(1000)
    assert len(rows) == alerts.KEEP and rows[-1]["source"] == "s5"
    assert all(r["source"] != "old" for r in rows)


@pytest.mark.asyncio
async def test_search_raises_blocked_cooldown_empty_and_failed(monkeypatch):
    async def blocked(q, area, center, http):
        raise Blocked(f"403 via {PROXY}")

    async def empty(q, area, center, http):
        return []

    async def broken(q, area, center, http):
        raise ValueError("bad page")

    async def nothing(*a, **k):
        return None

    store.geocode_put("baner, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=blocked),
                                            "magicbricks": SimpleNamespace(fetch=empty),
                                            "squareyards": SimpleNamespace(fetch=broken)})
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    q = search.Query(mode="rent", city="Pune", areas=["Baner"], sources=["nobroker", "magicbricks", "squareyards"],
                     society="any")
    await search.run(q, user="aryan")
    got = {(a["source"], a["kind"]) for a in alerts.recent()}
    assert got == {("nobroker", "blocked"), ("magicbricks", "empty_result"), ("squareyards", "fetch_failed")}
    assert alerts.last_ok("magicbricks") and alerts.last_ok("nobroker") is None
    assert all("hunter2pass" not in a["message"] for a in alerts.recent())
    await search.run(q, user="aryan")
    assert ("nobroker", "cooldown") in {(a["source"], a["kind"]) for a in alerts.recent()}


@pytest.mark.asyncio
async def test_browser_unavailable_and_proxy_exhausted(monkeypatch):
    async def unavailable(q, area, center, http):
        raise browser.BrowserUnavailable("camoufox is not installed")

    async def blocked(q, area, center, http):
        raise Blocked("403")

    async def nothing(*a, **k):
        return None

    class Fetcher:
        proxies, mode = [PROXY], "retry"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    store.geocode_put("baner, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"housing": SimpleNamespace(fetch=blocked, BROWSER=True),
                                            "acres99": SimpleNamespace(fetch=unavailable)})
    monkeypatch.setattr(search, "browser_fetcher", Fetcher)
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    q = search.Query(mode="rent", city="Pune", areas=["Baner"], sources=["housing", "acres99"], society="any")
    await search.run(q, user="aryan")
    got = {(a["source"], a["kind"]) for a in alerts.recent()}
    assert got == {("housing", "proxy_exhausted"), ("acres99", "browser_unavailable")}
    keys = [r[0] for r in db.get().execute("SELECT dedupe_key FROM dm_outbox")]
    assert len(keys) == 1 and keys[0].startswith("flats_blocked:housing:")


@pytest.mark.asyncio
async def test_admin_routes_are_admin_only(client):
    for user in ("cutguy", "stranger"):
        h = H(user)
        assert (await client.get("/api/flats/admin/health", headers=h)).status == 403
        assert (await client.post("/api/flats/admin/alerts/ack", json={"all": True}, headers=h)).status == 403
        assert (await client.delete("/api/flats/admin/alerts", headers=h)).status == 403
        assert (await client.post("/api/flats/admin/sources/nobroker/clear-wait", headers=h)).status == 403
    assert (await client.get("/api/flats/admin/health")).status in (401, 302)


@pytest.mark.asyncio
async def test_health_ack_clear_and_clear_wait(client):
    h = H("aryan")
    blocks.refused("source:nobroker", "403")
    a1 = alerts.add("nobroker", "blocked", f"403 via {PROXY}")
    alerts.add("housing", "cooldown", "wait")
    r = await client.get("/api/flats/admin/health", headers=h)
    text = await r.text()
    assert r.status == 200 and "hunter2pass" not in text and "bob" not in text
    body = json.loads(text)
    nb = next(s for s in body["sources"] if s["name"] == "nobroker")
    assert nb["wait_seconds"] > 0 and nb["blocked_n"] == 1 and nb["last_alert"]["id"] == a1
    assert {s["name"] for s in body["sources"]} == set(search.SOURCES)
    assert body["unacked"] == 2 and len(body["alerts"]) == 2

    assert (await client.post("/api/flats/admin/alerts/ack", json={"ids": "x"}, headers=h)).status == 400
    r = await client.post("/api/flats/admin/alerts/ack", json={"ids": [a1]}, headers=h)
    assert (await r.json())["unacked"] == 1
    r = await client.post("/api/flats/admin/alerts/ack", json={"all": True}, headers=h)
    assert (await r.json())["unacked"] == 0

    assert (await client.post("/api/flats/admin/sources/nope/clear-wait", headers=h)).status == 404
    r = await client.post("/api/flats/admin/sources/nobroker/clear-wait", headers=h)
    assert (await r.json())["wait_seconds"] is None and blocks.wait("source:nobroker") is None

    assert (await client.delete("/api/flats/admin/alerts", headers=h)).status == 200
    assert alerts.recent() == []


@pytest.mark.asyncio
async def test_health_reports_browser_and_options_list_its_sources(client, monkeypatch):
    import importlib.util
    monkeypatch.setitem(config._data, "flats_browser", "camoufox")
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: None)
    h = (await (await client.get("/api/flats/admin/health", headers=H("aryan"))).json())
    assert h["browser"] == {"mode": "camoufox", "installed": False}
    assert (await (await client.get("/api/flats/options", headers=H("aryan"))).json())["browser"] == []
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: object())
    assert (await (await client.get("/api/flats/options", headers=H("aryan"))).json())["browser"] == ["acres99", "housing"]


@pytest.mark.asyncio
async def test_a_404_for_one_area_is_quiet_but_every_area_missing_is_empty_result(monkeypatch):
    import aiohttp

    async def page_missing(q, area, center, http):
        if area == "Baner":
            raise aiohttp.ClientResponseError(None, (), status=404, message="Not Found")
        return []

    async def nothing(*a, **k):
        return None

    store.geocode_put("baner, pune", (18.56, 73.78))
    store.geocode_put("kothrud, pune", (18.5, 73.8))
    monkeypatch.setattr(search, "SOURCES", {"squareyards": SimpleNamespace(fetch=page_missing)})
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    q = search.Query(mode="rent", city="Pune", areas=["Baner", "Kothrud"], sources=["squareyards"], society="any")
    r = await search.run(q, user="aryan")
    # the 404 itself is quiet; only the every-area-empty message is shown
    assert {k: v for k, v in r["errors"].items() if k.startswith("squareyards")} == {
        "squareyards": "0 listings found; the site may have changed or the area name is unknown there"}
    assert {(a["source"], a["kind"]) for a in alerts.recent()} == {("squareyards", "empty_result")}


@pytest.mark.asyncio
async def test_overpass_falls_back_to_a_mirror():
    from flats import nearby
    urls = []

    class R:
        def __init__(self, status): self.status = status
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self, content_type=None): return {"elements": []}

    class Sess:
        def post(self, url, **k):
            urls.append(url)
            return R(504 if len(urls) == 1 else 200)

    got = await nearby.overpass(SimpleNamespace(session=Sess()), "x")
    assert got == {"elements": []} and urls == [nearby.OVERPASS, nearby.MIRRORS[0]]
