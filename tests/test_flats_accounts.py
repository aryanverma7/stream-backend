"""Task 068: the flats role, per-site photos without repeats, and a price per site."""
import asyncio
import io
import json
import math

import pytest
import pytest_asyncio
from aioresponses import aioresponses
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from PIL import Image

from core import auth, db, oauth_state, server
from core.config import config
from flats import flats_api, photos, search, store
from flats.models import Listing
from flats.search import merge_duplicates


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "acc.db")
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    for name in ("index.html", "flats.html", "admin.html", "editor.html"):
        (out / name).write_text("<!doctype html><p>hi</p>")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "editor_github_username": "cutguy",
                                          "site_out_dir": str(out), "flats_open_login": True})
    flats_api.jobs.clear()
    flats_api.started.clear()
    flats_api.imported.clear()


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, auth.role_for_username(user))}"}


async def passthrough(request):
    return web.Response(text="handler ran")


# --- roles -------------------------------------------------------------------------------------

def test_role_mapping_off_and_on(monkeypatch):
    assert auth.role_for_username("Stranger") == "flats"
    assert auth.role_for_username("ARYAN") == "admin" and auth.role_for_username("CutGuy") == "editor"
    assert auth.role_for_username("") is None
    monkeypatch.setitem(config._data, "flats_open_login", False)
    assert auth.role_for_username("Stranger") is None
    monkeypatch.setitem(config._data, "flats_open_login", "true")  # only a real true opens it
    assert auth.role_for_username("Stranger") is None


def test_turning_it_off_ends_flats_sessions(monkeypatch):
    token = auth.create_session("stranger", "flats")
    req = make_mocked_request("GET", "/x", headers={"Cookie": f"{auth.SESSION_COOKIE_NAME}={token}"})
    assert auth.session_for(req)["role"] == "flats"
    monkeypatch.setitem(config._data, "flats_open_login", False)
    assert auth.session_for(req) is None


def test_old_sessions_table_is_migrated_without_logging_anyone_out():
    db.get().execute("""CREATE TABLE sessions (token TEXT PRIMARY KEY, username TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('admin','editor')), created_at REAL NOT NULL, expires_at REAL NOT NULL)""")
    db.get().execute("INSERT INTO sessions VALUES (?, 'aryan', 'admin', 0, 9e12)", ("a" * 64,))
    auth.create_session("stranger", "flats")  # would fail the old CHECK
    assert db.get().execute("SELECT count(*) FROM sessions").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_a_flats_user_reaches_only_the_flat_finder(client, monkeypatch):
    monkeypatch.setattr(search, "run", lambda *a, **k: asyncio.sleep(0, {"listings": []}))
    h = H("stranger")
    assert (await client.get("/flats", headers=h)).status == 200
    r = await client.post("/api/flats/search", json={"mode": "rent", "city": "Pune", "areas": ["Baner"]}, headers=h)
    assert r.status == 202
    assert await (await client.get("/api/flats/me", headers=h)).json() == {"username": "stranger", "role": "flats"}
    for path in ("/api/config", "/api/editor/home"):
        r = await client.get(path, headers=h)
        assert r.status == 403 and (await r.json())["error"] == "This account can only use the flat finder."
    for path in ("/admin", "/editor"):
        r = await client.get(path, headers=h, allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == "/flats"


@pytest.mark.asyncio
async def test_open_login_leaves_admin_and_editor_closed(client):
    h = H("stranger")
    assert (await client.put("/api/config", json={}, headers=h)).status == 403
    assert (await client.post("/api/editor/notifications/seen", json={}, headers=h)).status == 403
    for path in ("/api/flatsx", "/flatsx", "/admin/flats"):  # whole segments only
        r = await client.get(path, headers=h, allow_redirects=False)
        assert r.status in (302, 403) and r.headers.get("Location", "/flats") == "/flats"
    # nobody signed in: opening the flat finder opens nothing else
    assert (await client.get("/api/config")).status == 401
    assert (await client.get("/api/editor/home")).status == 401
    for path in ("/editor", "/admin"):
        r = await client.get(path, allow_redirects=False)
        assert r.status == 302 and r.headers["Location"].startswith("/auth/login")


@pytest.mark.asyncio
async def test_the_editor_gains_flats_only_while_open(client, monkeypatch):
    h = H("cutguy")
    assert (await client.get("/api/flats/me", headers=h)).status == 200
    monkeypatch.setitem(config._data, "flats_open_login", False)
    assert (await client.get("/api/flats/me", headers=h)).status == 403


@pytest.mark.asyncio
async def test_page_and_options_open_without_a_session_only_while_open(client, monkeypatch):
    assert (await client.get("/flats")).status == 200
    assert "amenities" in await (await client.get("/api/flats/options")).json()
    for path in ("/api/flats/me", "/api/flats/search/x"):
        assert (await client.get(path)).status == 401
    assert (await client.post("/api/flats/search", json={})).status == 401
    assert (await client.post("/api/flats/import", json={})).status == 401
    assert (await client.get("/admin", allow_redirects=False)).status == 302
    monkeypatch.setitem(config._data, "flats_open_login", False)
    r = await client.get("/flats", allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "/auth/login?next=/flats"
    assert (await client.get("/api/flats/options")).status == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("next_path,location", [("/flats", "/flats"), ("/flats#x", "/flats#x"),
                                                ("/admin", "/flats"), ("/editor", "/flats"), ("/api/config", "/flats")])
async def test_callback_clamps_a_flats_users_next(next_path, location):
    req = make_mocked_request("GET", "/auth/callback?code=c&state=st", headers={
        "Cookie": f"{oauth_state.cookie_name('login')}={oauth_state.seal('login', 'st', next_path)}"})
    with aioresponses() as m:
        m.post(auth.GITHUB_TOKEN_URL, payload={"access_token": "t"})
        m.get(auth.GITHUB_USER_URL, payload={"login": "Stranger"})
        with pytest.raises(web.HTTPFound) as caught:
            await auth.handle_callback(req)
    assert caught.value.location == location


# --- per-user limit, job and import ownership ---------------------------------------------------

@pytest.mark.asyncio
async def test_per_user_limit_with_admin_exempt(client, monkeypatch):
    monkeypatch.setattr(search, "run", lambda *a, **k: asyncio.sleep(0, {"listings": []}))
    monkeypatch.setitem(config._data, "flats_searches_per_hour", 2)
    t = [1000.0]
    monkeypatch.setattr(flats_api, "clock", lambda: t[0])
    body = {"mode": "rent", "city": "Pune", "areas": ["Baner"]}

    async def go(h):
        r = await client.post("/api/flats/search", json=body, headers=h)
        for j in flats_api.jobs.values():
            await j["task"]
        return r

    h = H("stranger")
    assert (await go(h)).status == 202
    t[0] += 600
    assert (await go(h)).status == 202
    r = await go(h)
    assert r.status == 429 and (await r.json())["retry_after"] == 3000
    assert (await go(H("other"))).status == 202  # per user
    for _ in range(4):
        assert (await go(H("aryan"))).status == 202  # admin exempt
    t[0] += 3000
    assert (await go(h)).status == 202


@pytest.mark.asyncio
async def test_a_job_is_seen_only_by_its_owner_and_searches_its_imports(client, monkeypatch):
    seen = []

    async def fake_run(q, progress, user, route_limit=None, spent=None, shared=True, **_):
        seen.append((user, shared))
        return {"listings": []}

    monkeypatch.setattr(search, "run", fake_run)
    r = await client.post("/api/flats/search", json={"mode": "rent", "city": "Pune", "areas": ["Baner"]},
                          headers=H("Stranger"))
    jid = (await r.json())["job"]
    await flats_api.jobs[jid]["task"]
    assert seen == [("stranger", False)]
    assert (await client.get(f"/api/flats/search/{jid}", headers=H("stranger"))).status == 200
    assert (await client.get(f"/api/flats/search/{jid}", headers=H("aryan"))).status == 404
    body = await (await client.get(f"/api/flats/search/{jid}", headers=H("stranger"))).json()
    assert "user" not in body


@pytest.mark.asyncio
async def test_an_import_records_its_importer(client):
    page = ('<script type="application/ld+json">{"@type":"Apartment","name":"x","url":"https://housing.com/1",'
            '"numberOfRooms":2,"offers":{"price":30000}}</script>')
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/rent/x", "html": page},
                          headers=H("stranger"))
    assert r.status == 200
    assert len(store.imported_since("rent", "stranger")) == 1 and store.imported_since("rent", "aryan") == []


def _housing(name, price):
    return ('<script type="application/ld+json">{"@type":"Apartment","name":"%s","url":"https://housing.com/1",'
            '"numberOfRooms":2,"offers":{"price":%d}}</script>' % (name, price))


@pytest.mark.asyncio
async def test_a_strangers_import_never_touches_the_admins_copy(client):
    url = "https://housing.com/rent/x"
    assert (await client.post("/api/flats/import", json={"url": url, "html": _housing("Mine", 30000)},
                              headers=H("aryan"))).status == 200
    for mode_url in (url, "https://housing.com/buy/x"):  # same id, faked data, and the other mode
        assert (await client.post("/api/flats/import", json={"url": mode_url, "html": _housing("Fake", 1)},
                                  headers=H("stranger"))).status == 200
    mine = store.imported_since("rent", "aryan")
    assert [(l.title or "", l.price) for l in mine] == [(mine[0].title or "", 30000)] and "Fake" not in (mine[0].title or "")
    assert store.imported_since("buy", "aryan") == []


@pytest.mark.asyncio
async def test_a_strangers_search_keeps_its_imports_out_of_the_shared_first_seen(monkeypatch):
    from types import SimpleNamespace

    def mk(id_, price):
        return Listing(source="nobroker", id=id_, url=f"https://www.nobroker.in/{id_}", mode="rent",
                       lat=18.56, lon=73.78, price=price, bhk=2)

    async def fetch(q, area, center, http):
        return [mk("real", 30000)]

    async def nothing(*a, **k):
        return None

    store.geocode_put("baner, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    store.save_import([mk("real", 1), mk("unseen", 1)], "rent", "stranger")  # faked copies of real ids
    q = search.Query(mode="rent", city="Pune", areas=["Baner"], sources=["nobroker"], society="any")
    out = await search.run(q, user="stranger", shared=False)
    got = {l["id"]: l for l in out["listings"]}
    assert got["real"]["price"] == 30000 and got["unseen"]["first_seen"] is None  # scraped copy wins
    assert got["real"]["first_seen"] is None
    assert db.get().execute("SELECT COUNT(*) FROM flat_listings").fetchone()[0] == 0  # nothing written
    db.get().execute("INSERT INTO flat_listings VALUES ('nobroker','real','rent','{}','2026-01-01','2026-01-01',NULL)")
    out = await search.run(q, user="stranger", shared=False)
    assert {l["id"]: l for l in out["listings"]}["real"]["first_seen"] == "2026-01-01"  # read, not moved
    assert db.get().execute("SELECT last_seen FROM flat_listings").fetchone()[0] == "2026-01-01"
    store.save_import([mk("unseen", 1)], "rent", "aryan")
    await search.run(q, user="aryan")  # the admin's search and own import are shared as before
    assert {r["id"] for r in db.get().execute("SELECT id FROM flat_listings")} == {"real", "unseen"}


@pytest.mark.asyncio
async def test_the_admins_import_never_replaces_the_scraped_copy_or_its_site_ref(monkeypatch):
    from types import SimpleNamespace

    def mk(price, **kw):
        return Listing(source="nobroker", id="real", url="https://www.nobroker.in/real", mode="rent",
                       lat=18.56, lon=73.78, price=price, bhk=2, **kw)

    async def fetch(q, area, center, http):
        return [mk(30000, site_ref={"propertyId": "real"})]

    async def nothing(*a, **k):
        return None

    store.geocode_put("baner, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    store.save_import([mk(1)], "rent", "aryan")
    q = search.Query(mode="rent", city="Pune", areas=["Baner"], sources=["nobroker"], society="any")
    out = await search.run(q, user="aryan")
    assert out["listings"][0]["price"] == 30000
    row = json.loads(db.get().execute("SELECT data FROM flat_listings").fetchone()[0])
    assert row["price"] == 30000 and row["site_ref"] == {"propertyId": "real"}
    store.save([mk(5)], "rent")  # a copy without ids never wipes the stored ones
    row = json.loads(db.get().execute("SELECT data FROM flat_listings").fetchone()[0])
    assert row["price"] == 5 and row["site_ref"] == {"propertyId": "real"}


@pytest.mark.asyncio
async def test_imports_limited_per_hour_admin_exempt(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(flats_api, "clock", lambda: t[0])
    body = {"url": "https://housing.com/rent/x", "html": _housing("A", 100)}
    for _ in range(flats_api.IMPORTS_PER_HOUR):
        assert (await client.post("/api/flats/import", json=body, headers=H("stranger"))).status == 200
    r = await client.post("/api/flats/import", json=body, headers=H("stranger"))
    assert r.status == 429 and (await r.json())["retry_after"] == 3600
    for _ in range(flats_api.IMPORTS_PER_HOUR + 2):
        assert (await client.post("/api/flats/import", json=body, headers=H("aryan"))).status == 200
    t[0] += 3600
    assert (await client.post("/api/flats/import", json=body, headers=H("stranger"))).status == 200


def test_stored_imports_keep_only_the_newest_per_user(monkeypatch):
    monkeypatch.setattr(store, "IMPORTS_PER_USER", 3)
    for i in range(5):
        store.save_import([Listing(source="housing", id=str(i), url="https://housing.com/1", mode="rent", price=1, bhk=2)], "rent", "stranger")
    store.save_import([Listing(source="housing", id="x", url="https://housing.com/1", mode="rent", price=1, bhk=2)], "rent", "aryan")
    assert sorted(l.id for l in store.imported_since("rent", "stranger")) == ["2", "3", "4"]
    assert [l.id for l in store.imported_since("rent", "aryan")] == ["x"]


@pytest.mark.asyncio
async def test_strangers_never_block_the_admins_search_slot(client, monkeypatch):
    gate = asyncio.Event()

    async def slow(*a, **k):
        await gate.wait()
        return {"listings": []}

    monkeypatch.setattr(search, "run", slow)
    body = {"mode": "rent", "city": "Pune", "areas": ["Baner"]}
    assert (await client.post("/api/flats/search", json=body, headers=H("stranger"))).status == 202
    assert (await client.post("/api/flats/search", json=body, headers=H("other"))).status == 409  # shared slot
    assert (await client.post("/api/flats/search", json=body, headers=H("aryan"))).status == 202  # own slot
    assert (await client.post("/api/flats/search", json=body, headers=H("aryan"))).status == 409
    gate.set()
    for j in flats_api.jobs.values():
        await j["task"]


@pytest.mark.asyncio
async def test_only_the_admin_may_pick_the_browser_sources(client, monkeypatch):
    async def done(*a, **k):
        return {"listings": []}

    monkeypatch.setattr(search, "run", done)
    body = {"mode": "rent", "city": "Pune", "areas": ["Baner"], "sources": ["nobroker", "housing", "acres99"]}
    for user in ("stranger", "cutguy"):
        r = await client.post("/api/flats/search", json=body, headers=H(user))
        assert r.status == 400 and "acres99, housing" in (await r.json())["error"]
    assert (await client.post("/api/flats/search", json=body, headers=H("aryan"))).status == 202
    for j in flats_api.jobs.values():
        await j["task"]


@pytest.mark.asyncio
async def test_commute_for_others_needs_a_daily_allowance_and_spends_it(client, monkeypatch):
    monkeypatch.setitem(config._data, "google_routes_api_key", "k")
    calls, geo = [], []

    async def fake_run(q, progress, user, route_limit=None, spent=None, shared=True, geocode_limit=None,
                       geocode_spent=None, source_status=None):
        calls.append(route_limit)
        geo.append(geocode_limit)
        if spent is not None:
            spent[0] += 7
        if geocode_spent is not None:
            geocode_spent[0] += 25
        return {"listings": []}

    monkeypatch.setattr(search, "run", fake_run)
    body = {"mode": "rent", "city": "Bangalore", "areas": [], "commute": {"offices": [
        {"label": "A", "address": "Koramangala"}, {"label": "B", "address": "Whitefield"}]}}

    async def go(h):
        r = await client.post("/api/flats/search", json=body, headers=h)
        for j in flats_api.jobs.values():
            await j["task"]
        return r

    assert (await go(H("stranger"))).status == 403  # allowance 0: the streamer only
    assert (await go(H("aryan"))).status == 202 and calls == [None]
    assert flats_api.routes_left_today() == 0  # the admin's own searches never use the others' allowance
    monkeypatch.setitem(config._data, "flats_others_routes_per_day", 10)
    assert (await go(H("stranger"))).status == 202 and calls[-1] == 10
    assert flats_api.routes_left_today() == 3
    assert (await go(H("other"))).status == 202 and calls[-1] == 3
    assert (await go(H("third"))).status == 403  # used up today, shared
    # locality lookups: the admin is exempt; others share flats_others_geocode_per_day (default 40)
    assert geo == [None, 40, 15] and flats_api.geocodes_left_today() == -10
    monkeypatch.setitem(config._data, "flats_others_routes_per_day", 100)
    assert (await go(H("fourth"))).status == 202 and geo[-1] == 0  # lookups used up: typed areas only
    monkeypatch.setitem(config._data, "flats_others_geocode_per_day", 0)
    assert (await go(H("fifth"))).status == 202 and geo[-1] == 0


# --- photos ---------------------------------------------------------------------------------------

def _img(w, h, flip=False):
    """A smooth picture (so resizing keeps it); flip draws a different one."""
    f = (lambda u, v: math.sin(u * 7) * math.cos(v * 3)) if not flip else (lambda u, v: math.cos(u * 4 + v * 5))
    img = Image.new("L", (w, h))
    img.putdata([int(128 + 120 * f(x / w, y / h)) for y in range(h) for x in range(w)])
    return img


def _png(img):
    b = io.BytesIO()
    img.save(b, "PNG")
    return b.getvalue()


def test_dhash_near_for_a_resize_far_for_another_picture():
    a, big, other = photos.dhash(_img(64, 48)), photos.dhash(_img(256, 192)), photos.dhash(_img(64, 48, flip=True))
    assert (a ^ big).bit_count() <= photos.NEAR
    assert (a ^ other).bit_count() > photos.NEAR
    assert photos.hash_bytes(b"not an image") is None


def test_hash_bytes_refuses_an_image_over_max_pixels(monkeypatch):
    data = _png(_img(64, 48))
    assert photos.hash_bytes(data) is not None
    monkeypatch.setattr(photos, "MAX_PIXELS", 64 * 48 - 1)
    assert photos.hash_bytes(data) is None


@pytest.mark.asyncio
async def test_download_guards(monkeypatch):
    import aiohttp
    monkeypatch.setattr(photos, "MAX_BYTES", 100)
    u = "https://images.nobroker.in/x.jpg"
    with aioresponses() as m:
        async with aiohttp.ClientSession() as s:
            m.get(u, status=200, body=b"a" * 100)
            assert await photos.download(s, u) == b"a" * 100  # at the limit: kept
            m.get(u, status=302, headers={"Location": "https://evil.example/x.jpg"})
            m.get("https://evil.example/x.jpg", status=200, body=b"a")
            assert await photos.download(s, u) is None  # redirect refused, never followed
            assert not any(k[1].host == "evil.example" for k in m.requests)
            m.get(u, status=404, body=b"a")
            assert await photos.download(s, u) is None
            m.get(u, status=200, body=b"a", headers={"Content-Length": "101"})
            assert await photos.download(s, u) is None  # declared too big: body never read
            m.get(u, status=200, body=b"a" * 101, headers={"Content-Length": "1"})
            assert await photos.download(s, u) is None  # streamed past the limit despite the header


def L(**kw):
    return Listing(**{"source": "x", "id": "1", "url": "https://x", "mode": "rent", "price": 30000, "bhk": 2, **kw})


def test_images_https_only_capped_and_cover_first():
    l = L(image="https://img.staticmb.com/c.jpg",
          images=["http://bad", "https://img.staticmb.com/c.jpg", 5] + [f"https://img.staticmb.com/{i}.jpg" for i in range(30)])
    assert l.images[0] == l.image == "https://img.staticmb.com/c.jpg"
    assert len(l.images) == 20 and len(set(l.images)) == 20
    assert L(images=["https://a.squareyards.com/1.jpg"]).image == "https://a.squareyards.com/1.jpg"


def test_merge_unions_photos_and_lists_every_offer_cheapest_first():
    a = L(source="nobroker", id="1", society_name="Welworth Paradise", price=35500, floor=4, posted_by="owner",
          posted_at="2026-12-01", images=["https://assets.nobroker.in/a.jpg", "https://assets.nobroker.in/s.jpg"])
    b = L(source="acres99", id="2", society_name="Welworth Paradise", price=35000, floor=4, posted_by="agent",
          images=["https://imagecdn.99acres.com/b.jpg", "https://assets.nobroker.in/s.jpg"])
    c = L(source="magicbricks", id="3", society_name="Welworth Paradise", price=None, floor=4)
    (k,) = merge_duplicates([a, b])
    assert k.images[:2] == ["https://assets.nobroker.in/a.jpg", "https://assets.nobroker.in/s.jpg"]
    assert "https://imagecdn.99acres.com/b.jpg" in k.images
    assert [(o["source"], o["price"], o["posted_by"]) for o in k.offers] == [("acres99", 35000, "agent"),
                                                                            ("nobroker", 35500, "owner")]
    assert (k.price_low, k.price_high) == (35000, 35500) and len(k.also_on) == 1
    (lone,) = merge_duplicates([c])
    assert lone.offers == [search.offer(c)] and lone.price_low is None
    got = search.sort_offers([search.offer(c), search.offer(a), search.offer(b)])
    assert [o["price"] for o in got] == [35000, 35500, None]


@pytest.mark.asyncio
async def test_dedupe_by_url_then_picture_with_cache_cap_and_failures(monkeypatch):
    pics = {"https://img.staticmb.com/a.jpg": _png(_img(64, 48)),
            "https://img.staticmb.com/a_big.jpg": _png(_img(256, 192)),
            "https://img.staticmb.com/b.jpg": _png(_img(64, 48, flip=True))}
    calls = []

    async def fetch(u):
        calls.append(u)
        if u.endswith("broken.jpg"):
            raise OSError("down")
        return pics.get(u)

    l = L(images=["https://img.staticmb.com/a.jpg", "https://img.staticmb.com/a_big.jpg",
                  "https://img.staticmb.com/broken.jpg", "https://img.staticmb.com/b.jpg",
                  "https://elsewhere.example/x.jpg"])
    l.images.append("https://img.staticmb.com/a.jpg")  # an exact repeat
    await photos.dedupe([l], fetch, now=1000.0)
    assert l.images == ["https://img.staticmb.com/a.jpg", "https://img.staticmb.com/broken.jpg",
                        "https://img.staticmb.com/b.jpg", "https://elsewhere.example/x.jpg"]
    assert "https://elsewhere.example/x.jpg" not in calls  # not a source's host: never downloaded
    assert len(calls) == 4
    # cached: nothing is downloaded again, the failure is retried after a day
    calls.clear()
    l2 = L(images=list(pics))
    await photos.dedupe([l2], fetch, now=2000.0)
    assert calls == [] and len(l2.images) == 2
    l3 = L(images=["https://img.staticmb.com/broken.jpg"])
    await photos.dedupe([l3], fetch, now=1000.0 + 86401)
    assert calls == ["https://img.staticmb.com/broken.jpg"] and l3.images == ["https://img.staticmb.com/broken.jpg"]
    # cap: past it, photos are kept by URL only
    monkeypatch.setattr(photos, "MAX_DOWNLOADS", 1)
    calls.clear()
    l4 = L(images=[f"https://img.staticmb.com/n{i}.jpg" for i in range(3)])
    await photos.dedupe([l4], fetch, now=5000.0)
    assert len(calls) == 1 and len(l4.images) == 3
    assert db.get().execute("SELECT count(*) FROM flat_image_hash WHERE url LIKE '%/n_.jpg'").fetchone()[0] == 1


def test_allowed_hosts():
    assert photos.allowed("https://img.squareyards.com/x.jpg") and photos.allowed("https://assets.nobroker.in/x")
    assert not photos.allowed("http://img.staticmb.com/x") and not photos.allowed("https://evilstaticmb.com/x")


# --- the society geocode cap counts real lookups only -------------------------------------------

@pytest.mark.asyncio
async def test_society_cap_does_not_skip_cached_positions(monkeypatch):
    from flats.models import Query
    monkeypatch.setattr(search, "SOCIETY_LOOKUPS", 0)
    store.geocode_put("tower one, baner, pune", (18.56, 73.78))
    l = L(society_name="Tower One", locality="Baner", area="Baner")
    q = Query(mode="rent", city="Pune", areas=["Baner"])
    await search.locate(None, [l], {"Baner": (18.559, 73.787)}, q)
    assert l.geo == "society"


@pytest.mark.asyncio
async def test_merged_galleries_are_capped(monkeypatch):
    from flats.models import MAX_IMAGES
    l = Listing(source="nobroker", id="1", url="https://www.nobroker.in/1", mode="rent", price=1, bhk=2)
    l.images = [f"https://example.com/{i}.jpg" for i in range(3 * MAX_IMAGES)]
    await photos.dedupe([l], fetch=lambda u: asyncio.sleep(0, None))
    assert len(l.images) == MAX_IMAGES and l.image == l.images[0]


def test_limit_dicts_forget_quiet_users(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(flats_api, "clock", lambda: t[0])
    for i in range(50):
        flats_api.retry_after(f"u{i}")
        flats_api.started[f"u{i}"].append(t[0])
    t[0] += 3600
    flats_api.retry_after("late")
    assert list(flats_api.started) == ["late"]


@pytest.mark.asyncio
async def test_import_parses_off_the_event_loop(client, monkeypatch):
    import threading
    where = []
    real = flats_api.imports.import_page

    def spy(*a):
        where.append(threading.current_thread() is threading.main_thread())
        return real(*a)

    monkeypatch.setattr(flats_api.imports, "import_page", spy)
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/rent/x", "html": _housing("A", 1)},
                          headers=H("stranger"))
    assert r.status == 200 and where == [False]
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/rent/x", "html": "<p>nothing</p>"},
                          headers=H("stranger"))
    assert r.status == 400


@pytest.mark.asyncio
async def test_a_running_search_is_never_evicted(client, monkeypatch):
    gate = asyncio.Event()

    async def slow(*a, **k):
        await gate.wait()
        return {"listings": []}

    monkeypatch.setattr(search, "run", slow)
    body = {"mode": "rent", "city": "Pune", "areas": ["Baner"]}
    r = await client.post("/api/flats/search", json=body, headers=H("aryan"))
    admin_job = (await r.json())["job"]
    for i in range(flats_api.MAX_JOBS + 3):  # others' quick searches fill the job list
        flats_api.jobs[f"done{i}"] = {"status": "done", "admin": False, "user": "x", "task": None}
    monkeypatch.setattr(search, "run", lambda *a, **k: asyncio.sleep(0, {"listings": []}))
    assert (await client.post("/api/flats/search", json=body, headers=H("stranger"))).status == 202
    assert admin_job in flats_api.jobs
    assert (await client.post("/api/flats/search", json=body, headers=H("aryan"))).status == 409
    gate.set()
    await flats_api.jobs[admin_job]["task"]


@pytest.mark.asyncio
async def test_a_job_list_with_nothing_finished_to_forget_refuses_instead_of_failing(client, monkeypatch):
    monkeypatch.setattr(flats_api, "MAX_JOBS", 1)
    flats_api.jobs["other"] = {"status": "running", "admin": False, "user": "x", "task": None}
    r = await client.post("/api/flats/search", json={"mode": "rent", "city": "Pune", "areas": ["Baner"]},
                          headers=H("aryan"))
    assert r.status == 409 and list(flats_api.jobs) == ["other"]
    flats_api.jobs.clear()


def test_old_image_hashes_are_pruned():
    store.image_hash_put({"https://a/1.jpg": 5}, now=0)
    store.image_hash_put({"https://a/2.jpg": 6}, now=store.IMAGE_HASH_DAYS * 86400 + 1)
    assert store.image_hash_get("https://a/1.jpg", now=store.IMAGE_HASH_DAYS * 86400 + 1)[0] is False
