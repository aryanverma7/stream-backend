import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio
from aioresponses import aioresponses
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from core import auth, db, server
from core.config import config
from flats import flats_api, imports, search, society, store
from flats.models import Listing, Query
from flats.search import matches, merge_duplicates, place
from flats.sources import BLOCK_RETRY_SECONDS, Blocked, Http, acres99, magicbricks, nobroker, squareyards

FX = Path(__file__).parent / "fixtures" / "flats"


def load(name):
    return json.loads((FX / name).read_text())


@pytest.fixture(autouse=True)
def _db(tmp_path):
    db.use_path_for_tests(tmp_path / "flats.db")


# --- parsers against real saved pages -------------------------------------------------

@pytest.mark.parametrize("mod,fixture,mode", [
    (magicbricks, "magicbricks_rent.json", "rent"),
    (nobroker, "nobroker_rent.json", "rent"),
    (nobroker, "nobroker_buy.json", "buy"),
    (acres99, "acres99_rent.json", "rent"),
    (acres99, "acres99_buy.json", "buy"),
])
def test_parsers_fill_the_core_fields(mod, fixture, mode):
    ls = mod.parse(load(fixture), mode)
    assert len(ls) >= 5
    for l in ls:
        assert l.id and l.url.startswith("https://") and l.price and l.bhk
        assert l.lat and l.lon, f"{l.source} {l.id} has no coordinates"
    assert any(l.project_id for l in ls), "no listing linked to a project page"
    assert any(l.total_floors for l in ls)
    assert all(l.mode == mode for l in ls)


@pytest.mark.parametrize("mod,fixture,mode", [
    (nobroker, "nobroker_rent.json", "rent"),
    (nobroker, "nobroker_buy.json", "buy"),
    (magicbricks, "magicbricks_rent.json", "rent"),
    (acres99, "acres99_rent.json", "rent"),
    (acres99, "acres99_buy.json", "buy"),
    (squareyards, "squareyards_rent.html", "rent"),
])
def test_parsers_read_a_gallery_https_only_without_repeats(mod, fixture, mode):
    raw = (FX / fixture).read_text()
    ls = mod.parse(raw if fixture.endswith(".html") else json.loads(raw), mode)
    assert any(len(l.images) > 1 for l in ls), "no gallery read"
    for l in ls:
        assert all(u.startswith("https://") for u in l.images)
        assert len(set(l.images)) == len(l.images)
        if mod is squareyards:  # one picture at two sizes (?aio=...) is kept once
            assert len({u.split("?")[0] for u in l.images}) == len(l.images)
        if mod is nobroker:  # /images/<id before the first _>/<file>
            for u in (u for u in l.images if "/images/" in u):  # not the static placeholder cover
                folder, file = u.split("/images/")[1].split("/")
                assert u.startswith("https://assets.nobroker.in/") and file.split("_")[0] == folder


def test_99acres_skips_new_project_cards_and_maps_furnishing():
    raw = load("acres99_buy.json")
    assert any("PROP_ID" not in x for x in raw)
    assert len(acres99.parse(raw, "buy")) == sum("PROP_ID" in x for x in raw)
    rent = acres99.parse(load("acres99_rent.json"), "rent")
    assert rent[0].furnishing == "unfurnished" and rent[2].furnishing == "furnished"
    assert rent[0].carpet_sqft == 800 and rent[0].builtup_sqft == 1010


def test_nobroker_amenities_and_tenants():
    first = nobroker.parse(load("nobroker_rent.json"), "rent")[0]
    assert first.amenities_known and "security" in first.amenities and "lift" not in first.amenities
    assert "parking" in first.amenities and "car_parking" not in first.amenities
    assert first.tenants == ["family"]


def test_magicbricks_reads_project_and_amenities():
    ls = magicbricks.parse(load("magicbricks_rent.json"), "rent")
    que = next(l for l in ls if l.society_name == "Unique Que 914")
    assert que.project_id and que.total_floors and que.carpet_sqft == 750


def test_squareyards_parser():
    page = (FX / "squareyards_rent.html").read_text()
    assert "Office Space" in page and "Shop" in page
    ls = squareyards.parse(page, "rent")
    assert len(ls) == 22 and {l.building_type for l in ls} <= {"apartment", "builder_floor"}
    first = ls[0]
    assert (first.id, first.bhk, first.price, first.carpet_sqft, first.builtup_sqft) == ("10877647", 3, 47000, 1037, None)
    assert (first.floor, first.total_floors) == (6, 12)  # "6th of 12 Floors"
    sup = next(l for l in ls if l.id == "10381856")  # a Super Area card
    assert sup.carpet_sqft is None and sup.builtup_sqft == 1050
    assert all(l.lat is None for l in ls) and all(l.locality for l in ls)


# --- society classifier ------------------------------------------------------------------

def L(**kw):
    base = dict(source="x", id="1", url="https://x", mode="rent", price=30000, bhk=2)
    return Listing(**{**base, **kw})


def test_project_tower_with_amenities_is_a_society():
    l = L(society_name="Kolte Patil Life Republic", project_id="5220695", total_floors=21,
          amenities=["lift", "pool", "gym", "security", "clubhouse"], amenities_known=True)
    society.classify(l)
    assert l.society_verdict == "society"


def test_low_rise_with_no_project_link_is_standalone_even_if_it_claims_society():
    l = L(society_name="Sai Krupa", total_floors=3, amenities=["security"], amenities_known=True,
          description="2 BHK flat in Sinhgad Road, society maintained")
    society.classify(l)
    assert l.society_verdict == "standalone"


def test_standalone_wording_overrides_height():
    l = L(society_name="Om Heights", total_floors=7, description="Standalone building, owner stays on top floor")
    society.classify(l)
    assert l.society_verdict == "standalone"
    assert any("stand" in r.lower() for r in l.society_reasons)


def test_builder_floor_is_not_a_society():
    l = L(society_name="DLF Phase 2", project_id="9", building_type="builder_floor", total_floors=4)
    society.classify(l)
    assert l.society_verdict != "society"


def test_name_seen_on_two_sites_counts_as_evidence():
    a = L(source="nobroker", id="a", society_name="Belvalkar Mitrangan, Baner", total_floors=6)
    b = L(source="acres99", id="b", society_name="belvalkar mitrangan")
    society.classify(a, society.corroboration([a, b]))
    assert any("2 site" in r for r in a.society_reasons)


def test_norm_name_drops_placeholders():
    assert society.norm_name("on request ") == "" and society.norm_name("high end") == ""
    assert society.norm_name("Sadafuli CHS") == society.norm_name("sadafuli")


def test_name_variants_pool_but_single_words_do_not():
    assert society.same_society("kolte patil 24k sereno", "24k sereno")
    assert not society.same_society("green park", "park")
    a = L(source="magicbricks", id="a", society_name="Kolte Patil 24k Sereno")
    b = L(source="nobroker", id="b", society_name="24K Sereno")
    assert society.corroboration([a, b])["24k sereno"] == (2, 2)


# --- filters, placing, merging -----------------------------------------------------------------

def Q(**kw):
    return Query(**{"mode": "rent", "city": "pune", "areas": ["Baner"], "society": "any", **kw})


def test_filters():
    l = L(price=35000, bhk=2, carpet_sqft=700, furnishing="semi", amenities=["lift", "gym"], amenities_known=True)
    assert matches(l, Q(price_max=40000, bhk=[2, 3]))
    assert not matches(l, Q(price_max=30000))
    assert not matches(l, Q(bhk=[3]))
    assert not matches(l, Q(carpet_min=800))
    assert not matches(l, Q(furnishing=["furnished"]))
    assert not matches(l, Q(must_have=["pool"]))
    assert matches(l, Q(must_have=["lift", "gym"]))


def test_unknown_data_passes_with_a_warning():
    l = L(furnishing=None, amenities=[], amenities_known=False, builtup_sqft=1000)
    assert matches(l, Q(furnishing=["semi"], must_have=["pool"], carpet_min=700))
    assert "furnishing" in l.unverified and "pool" in l.unverified
    assert any("estimated" in u for u in l.unverified)


def test_society_filter():
    l = L(society_verdict="likely")
    assert matches(l, Q(society="likely")) and not matches(l, Q(society="strict"))


def test_place_by_distance_then_name():
    centers = {"Baner": (18.559, 73.7868)}
    near, far, named = L(lat=18.567, lon=73.7619), L(lat=18.4575, lon=73.8049), L(locality="Baner Gaon, Pune")
    assert place(near, centers, 3.0) and near.area == "Baner"
    assert not place(far, centers, 3.0)
    assert place(named, centers, 3.0)


def test_same_flat_on_two_sites_is_merged():
    a = L(source="nobroker", id="1", society_name="Welworth Paradise, Baner", price=35500, floor=4, url="https://nb")
    b = L(source="acres99", id="2", society_name="Welworth Paradise", price=35000, floor=4, url="https://99")
    c = L(source="acres99", id="3", society_name="Welworth Paradise", price=52000, floor=4)
    out = merge_duplicates([a, b, c])
    assert len(out) == 2 and sum(len(l.also_on) for l in out) == 1


# --- store ----------------------------------------------------------------------------------

def test_page_cache_hits_within_six_hours_then_misses():
    store.page_put("https://a", [{"x": 1}], now=1000.0)
    assert store.page_get("https://a", now=1000.0 + 6 * 3600 - 1) == [{"x": 1}]
    assert store.page_get("https://a", now=1000.0 + 6 * 3600 + 1) is None
    store.page_put("https://b", [], now=1000.0 + 25 * 3600)  # prunes pages older than a day
    assert store.page_get("https://a", max_age=1e9, now=1000.0) is None


def test_imported_listings_come_back_for_their_mode_only():
    store.save_import([L(source="acres99", id="9")], "rent", "aryan")
    store.save([L(source="acres99", id="9")], "rent")  # a later search keeps the imported copy
    assert [l.id for l in store.imported_since("rent", "Aryan")] == ["9"]
    assert store.imported_since("buy", "aryan") == []


def test_imports_belong_to_their_importer():
    store.save_import([L(source="acres99", id="9")], "rent", "aryan")
    store.save_import([L(source="acres99", id="8")], "rent", "guest")
    store.save_import([L(source="acres99", id="8")], "rent", "aryan")  # both imported it: both see it
    assert sorted(l.id for l in store.imported_since("rent", "aryan")) == ["8", "9"]
    assert [l.id for l in store.imported_since("rent", "guest")] == ["8"]
    assert store.imported_since("rent", "nobody") == []


# --- Http: one wait after a block, then stop ------------------------------------------------

@pytest.mark.asyncio
async def test_http_retries_once_after_a_block_then_raises():
    slept = []

    async def sleep(s):
        slept.append(s)

    with aioresponses() as m:
        m.get("https://mb.example/p", status=200, body="<h1>We'll be back soon!</h1>", repeat=True)
        async with Http(sleep=sleep) as http:
            with pytest.raises(Blocked):
                await http.get("https://mb.example/p", delay=(1, 1))
        assert len(m.requests[("GET", URL("https://mb.example/p"))]) == 2
    assert slept == [1, BLOCK_RETRY_SECONDS]


# --- imports ----------------------------------------------------------------------------------

def test_import_reads_a_99acres_page_by_its_marker():
    page = "<html><script>window.__initialData__=" + json.dumps(
        {"srp": {"pageData": {"properties": load("acres99_rent.json")}}}) + ";</script></html>"
    source, ls = imports.import_page(page, "https://example.org/saved", "rent")
    assert source == "acres99" and len(ls) >= 5 and ls[0].mode == "rent"


LD_PAGE = """<html><head><link rel="canonical" href="https://housing.com/in/rent/flats-for-rent-in-baner-pune">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"ItemList","itemListElement":[
 {"@type":"ListItem","position":1,"item":{"@type":"Apartment","name":"2 BHK in Sky Towers","url":"https://housing.com/rent/1",
  "numberOfRooms":2,"floorSize":{"@type":"QuantitativeValue","value":850},
  "address":{"@type":"PostalAddress","addressLocality":"Baner"},"geo":{"latitude":18.56,"longitude":73.78},
  "offers":{"@type":"Offer","price":"32,000","priceCurrency":"INR"}}},
 {"@type":"ListItem","position":2,"item":{"@type":"Offer","price":45000,
  "itemOffered":{"@type":"Residence","name":"3 BHK","url":"https://housing.com/rent/2","numberOfRooms":3}}}]}</script>
</head><body></body></html>"""


def test_import_reads_ld_json_and_takes_mode_from_the_canonical_url():
    source, ls = imports.import_page(LD_PAGE, "https://housing.com/whatever", None)
    assert source == "housing" and {l.mode for l in ls} == {"rent"}
    one = next(l for l in ls if l.url.endswith("/1"))
    assert (one.price, one.bhk, one.carpet_sqft, one.locality, one.lat) == (32000, 2, 850, "Baner", 18.56)
    assert next(l for l in ls if l.url.endswith("/2")).price == 45000


def test_unclosed_tags_on_a_huge_page_are_read_in_linear_time():
    import time
    junk = "<p>x</p>" * 300_000  # ~2.4 MB of tags
    ld = LD_PAGE.replace("</head>", '<script type="application/ld+json">' + junk + "x" * 2_600_000)  # ~5 MB, unclosed
    t = time.monotonic()
    assert len(imports.read_ld_json(ld, "https://housing.com/x", "rent")) == 2  # the closed blocks before it count
    assert imports._mode("https://housing.com/x", '<link rel="canonical" href="/rent/a">' + "<link " * 800_000) == "rent"
    squareyards._text("<script " * 600_000 + "<style>" + "<b " * 600_000 + "a")
    assert time.monotonic() - t < 1.5
    assert imports._ld_blocks('<script type="application/ld+json">1</script>' * 80) == ["1"] * imports.MAX_LD_BLOCKS
    assert squareyards._text("a<b>b</b><script>x</script> <style>y</style>c &amp; d") == "a b c & d"


def test_import_refuses_an_empty_page_and_an_unknown_mode():
    with pytest.raises(ValueError, match="No listings"):
        imports.import_page("<html><body>nothing</body></html>", "https://housing.com/x", "buy")
    with pytest.raises(ValueError, match="rent or buy"):
        imports.import_page(LD_PAGE.replace("rent", "x"), "https://housing.com/x", None)


def test_query_drops_repeated_entries():
    q = Query(mode="rent", city="pune", areas=["Baner", " Baner ", "Aundh"], bhk=[2, 2, 3],
              furnishing=["semi", "semi"], must_have=["lift", "lift"], sources=["nobroker", "nobroker"])
    assert (q.areas, q.bhk, q.furnishing, q.must_have, q.sources) == (
        ["Baner", "Aundh"], [2, 3], ["semi"], ["lift"], ["nobroker"])


def test_scrub_name_pass_is_skipped_without_names():
    import scrub_flat_fixtures as s
    assert s.name_pattern(set()) is None and s.name_pattern({"abc", s.PLACEHOLDER}) is None
    assert s.name_pattern({"Ravi Kumar"}).sub(s.PLACEHOLDER, "by ravi-kumar here") == f"by {s.PLACEHOLDER} here"


def test_import_mode_matches_whole_words_only():
    m = imports._mode
    assert m("https://housing.com/in/buy/pune/flat-near-parent-current-preleased-tower", "") == "buy"
    assert m("https://x.com/p", '<link rel="canonical" href="https://x.com/flats-for-sale-in-parent-colony">') == "buy"
    assert m("https://x.com/property-for-rent-in-baner", "") == "rent"
    with pytest.raises(imports.BadPage, match="rent or buy"):
        m("https://x.com/rent-or-buy", "")
    with pytest.raises(imports.BadPage, match="rent or buy"):
        m("https://x.com/parent-current", "")
    # the explicit mode argument still wins over the URL
    _, ls = imports.import_page(LD_PAGE, "https://housing.com/buy/x", "rent")
    assert {l.mode for l in ls} == {"rent"}


# --- routes -----------------------------------------------------------------------------------

@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    for name in ("index.html", "flats.html"):
        (out / name).write_text("<!doctype html><p>hi</p>")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"],
                                          "editor_github_username": "cutguy", "site_out_dir": str(out)})
    flats_api.jobs.clear()
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def _cookie(user="aryan", role="admin"):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, role)}"}


@pytest.mark.asyncio
async def test_search_job_lifecycle(client, monkeypatch):
    gate = asyncio.Event()

    async def fake_run(q, progress, user, route_limit=None, spent=None, shared=True, source_status=None, **_):
        progress("magicbricks: Baner")
        source_status("magicbricks", state="fetching", area="Baner")
        source_status("magicbricks", areas_done=1)
        await gate.wait()
        return {"listings": [], "errors": {}}

    monkeypatch.setattr(search, "run", fake_run)
    h = _cookie()
    assert (await client.post("/api/flats/search", json={"mode": "rent"}, headers=h)).status == 400
    assert (await client.post("/api/flats/search", json={"mode": "x", "city": "p", "areas": ["a"]}, headers=h)).status == 400
    good = {"mode": "rent", "city": "Pune", "areas": ["Baner"]}
    r = await client.post("/api/flats/search", json=good, headers=h)
    assert r.status == 202
    jid = (await r.json())["job"]
    assert (await client.post("/api/flats/search", json=good, headers=h)).status == 409
    gate.set()
    for _ in range(50):
        body = await (await client.get(f"/api/flats/search/{jid}", headers=h)).json()
        if body["status"] != "running":
            break
        await asyncio.sleep(0.01)
    assert body["status"] == "done" and body["progress"] == ["magicbricks: Baner"]
    assert body["sources"] == {"magicbricks": {"state": "fetching", "area": "Baner", "areas_done": 1}}
    assert body["result"] == {"listings": [], "errors": {}, "hidden_count": 0}
    opts = await (await client.get("/api/flats/options", headers=h)).json()
    assert "squareyards" in opts["scraped"] and "housing" in opts["imported"]


@pytest.mark.asyncio
async def test_commute_search_without_a_route_key_is_refused_at_submit(client, monkeypatch):
    body = {"mode": "rent", "city": "Bengaluru", "areas": [],
            "commute": {"offices": [{"label": "A", "address": "x"}, {"label": "B", "address": "y"}]}}
    r = await client.post("/api/flats/search", json=body, headers=_cookie())
    assert r.status == 400 and (await r.json())["error"] == "Add a Google Routes key in Settings"
    assert flats_api.jobs == {}


def test_only_the_google_route_key_counts(monkeypatch):
    from core.config import config
    from flats import commute
    monkeypatch.setattr(config, "_data", {"tomtom_api_key": "t", "google_routes_api_key": " "})
    assert commute.route_keys() == {}  # a leftover TomTom key no longer enables a commute search
    monkeypatch.setattr(config, "_data", {"google_routes_api_key": " g "})
    assert commute.route_keys() == {"google": "g"}


@pytest.mark.asyncio
async def test_import_route_saves_and_caps_the_body(client, monkeypatch):
    h = _cookie()
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/x", "html": LD_PAGE}, headers=h)
    assert r.status == 200 and await r.json() == {"source": "housing", "count": 2, "mode": "rent"}
    assert len(store.imported_since("rent", "aryan")) == 2
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/x", "html": "<p></p>", "mode": "rent"},
                          headers=h)
    assert r.status == 400
    monkeypatch.setattr(flats_api, "IMPORT_MAX_BYTES", 1000)
    r = await client.post("/api/flats/import", json={"url": "u", "html": "x" * 2000}, headers=h)
    assert r.status == 413


@pytest.mark.asyncio
async def test_import_accepts_a_body_over_the_default_one_megabyte(client):
    page = LD_PAGE.replace("<body></body>", "<body>" + "x" * 2_000_000 + "</body>")
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/x", "html": page}, headers=_cookie())
    assert r.status == 200


@pytest.mark.asyncio
async def test_editor_is_refused_and_no_session_goes_to_login(client):
    r = await client.get("/api/flats/options", headers=_cookie("cutguy", "editor"))
    assert r.status == 403
    r = await client.get("/flats", allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "/auth/login?next=/flats"


@pytest.mark.asyncio
async def test_flats_page_csp_allows_remote_images(client):
    r = await client.get("/flats", headers=_cookie())
    assert r.status == 200 and r.content_type == "text/html"
    assert "img-src 'self' data: blob: https:;" in r.headers["Content-Security-Policy"]
    assert r.headers["Content-Security-Policy"] == server.PAGE_CSP.replace("blob:;", "blob: https:;", 1)
    assert "img-src 'self' data: blob:;" in server.PAGE_CSP  # other pages unchanged


# --- review fixes: untrusted types, odd pages, imported date, https only, scrubbed fixtures ------

@pytest.mark.parametrize("bad", [
    {"city": 5}, {"areas": "Baner"}, {"areas": [1]}, {"bhk": ["2"]}, {"bhk": [True]},
    {"price_max": "50000"}, {"carpet_min": 1.5}, {"furnishing": "semi"}, {"must_have": [None]},
    {"sources": "nobroker"}, {"include_imported": "yes"}, {"radius_km": "far"}, {"max_pages": "2"},
    {"tenant": 3}, {"posted_by": ["owner"]},
])
def test_query_refuses_wrong_types_with_a_value_error(bad):
    with pytest.raises(ValueError):
        Q(**bad)


def test_to_int_and_dates_survive_absurd_numbers():
    from flats.sources import iso_from_ms, to_int
    assert to_int("1e999") is None and to_int(float("nan")) is None
    assert iso_from_ms("9" * 30) is None


def test_listing_coerces_odd_field_types_and_keeps_only_https_links():
    l = L(title=12, locality={"a": 1}, society_name=["x"], description=None, lat="18.5", lon="x",
          price="32,000", amenities="lift", url="http://x.example/1", image="javascript:alert(1)")
    assert (l.title, l.locality, l.society_name, l.description) == ("12", None, None, "")
    assert (l.lat, l.lon, l.price, l.amenities, l.url, l.image) == (None, None, 32000, [], "", None)  # half a position is none
    assert L(url="https://x.example/1", image="https://i.example/a.jpg").image == "https://i.example/a.jpg"
    item = {"id": "7", "seoURL": "x", "image": "http://img.example/a.jpg"}
    assert magicbricks.parse([item], "rent")[0].image is None
    card = ('<div class="listing-card x"><div class="favorite-btn" data-propertyid="5" data-propertytype="Apartment"'
            ' data-url="http://www.squareyards.com/x" data-image="//img.example/a.jpg"></div></div>')
    sy = squareyards.parse(card, "rent")[0]
    assert (sy.url, sy.image) == ("", None)


def test_ld_json_non_string_fields_do_not_break_import_or_search():
    page = LD_PAGE.replace('"addressLocality":"Baner"', '"addressLocality":{"name":"Baner"}').replace(
        '"name":"2 BHK in Sky Towers"', '"name":2')
    _, ls = imports.import_page(page, "https://housing.com/x", None)
    one = next(l for l in ls if l.url.endswith("/1"))
    assert one.locality is None and one.title == "2"
    assert place(one, {"Baner": (18.56, 73.78)}, 3.0)


def test_a_bad_stored_row_is_coerced_or_skipped_never_fatal():
    store.save_import([L(source="housing", id="a", locality="Baner")], "rent", "aryan")
    store.save_import([L(source="housing", id="b")], "rent", "aryan")
    c = db.get()
    bad = {**L(source="housing", id="a").to_dict(), "locality": {"x": 1}, "title": 5}
    c.execute("UPDATE flat_imports SET data=? WHERE id='a'", (json.dumps(bad),))
    c.execute("UPDATE flat_imports SET data=? WHERE id='b'", (json.dumps({"nope": 1}),))
    got = store.imported_since("rent", "aryan")
    assert [(l.id, l.locality, l.title) for l in got] == [("a", None, "5")]
    assert not place(got[0], {"Baner": None}, 3.0) and matches(got[0], Q())


def test_a_search_seeing_an_imported_listing_does_not_extend_its_14_days():
    store.save_import([L(source="acres99", id="9")], "rent", "aryan")
    db.get().execute("UPDATE flat_imports SET imported_at='2000-01-01'")
    store.save([L(source="acres99", id="9")], "rent")  # a search re-saves it
    assert store.imported_since("rent", "aryan") == []
    store.save_import([L(source="acres99", id="9")], "rent", "aryan")  # importing again does
    assert [l.id for l in store.imported_since("rent", "aryan")] == ["9"]


@pytest.mark.asyncio
async def test_routes_answer_400_for_bad_types_and_unreadable_pages(client, monkeypatch):
    h = _cookie()
    r = await client.post("/api/flats/search", json={"mode": "rent", "city": "pune", "areas": "Baner"}, headers=h)
    assert r.status == 400 and "areas" in (await r.json())["error"]

    def boom(*a):
        raise RecursionError("deep")
    monkeypatch.setattr(imports, "import_page", boom)
    r = await client.post("/api/flats/import", json={"url": "https://housing.com/x", "html": "<p>"}, headers=h)
    assert r.status == 400 and await r.json() == {"error": "Could not read listings from this page"}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/flats/search", "/api/flats/import"])
async def test_deeply_nested_body_is_a_400(client, path):
    r = await client.post(path, data="[" * 100000, headers={**_cookie(), "Content-Type": "application/json"})
    assert r.status == 400 and await r.json() == {"error": "Body is nested too deeply"}


def test_fixtures_hold_no_personal_data():
    import re
    personal = {"CONTACT_NAME", "CONTACT_COMPANY_NAME", "oname", "companyname", "contName", "caCompNameD",
                "ownerName", "ownerId", "oid", "actualOwner", "pEmailuuid", "smouuid", "userPhoto", "imgUrl"}

    def walk(n):
        if isinstance(n, dict):
            for k, v in n.items():
                if k in personal:
                    assert v in (None, "", 0, "0", "Sample Agent"), (k, v)
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    for f in FX.glob("*.json"):
        walk(json.loads(f.read_text()))
    page = (FX / "squareyards_rent.html").read_text()
    assert set(re.findall(r'(?i)(?:username|urlslug)\s*=\s*"([^"]*)"', page)) <= {"Sample Agent", "Sample Agent "}
    assert not re.findall(r'(?i)(?:createdby|data-user|mobilenumber)\s*=\s*"([^"]+)"', page)
    for f in FX.iterdir():
        assert not re.search(r"\+91[- ]?[\dX]{10}|tel:\+?[1-9]|[\w.]+@[\w-]+\.(?:com|in)\b", f.read_text()), f
