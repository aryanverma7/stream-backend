"""Flat finder: Housing.com and 99acres through the browser fetcher (fake backend, saved samples)."""
import html
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import db
from core.config import config
from flats import browser, imports, search, store
from flats.browser import BrowserFetcher, BrowserUnavailable
from flats.models import Listing, Query
from flats.sources import Http, acres99, housing

FX = Path(__file__).parent / "fixtures" / "flats"
LONG = "<html><body>" + "x " * 2000 + "</body></html>"
pytestmark = pytest.mark.asyncio  # the sync tests only warn


@pytest.fixture(autouse=True)
def _db(tmp_path):
    db.use_path_for_tests(tmp_path / "flats.db")


async def _nosleep(_):
    pass


def housing_page():
    return browser.with_xhr(LONG, [(FX / "housing_bulk.json").read_text()])


# --- URLs ------------------------------------------------------------------------------

def test_urls():
    q = Query(mode="buy", city="Bangalore", areas=["K R Puram"], bhk=[3, 2], price_min=5_000_000, price_max=20_000_000)
    assert housing.search_url(q, "K R Puram", 1) == "https://housing.com/in/buy/bengaluru/k-r-puram-gid/"
    assert housing.search_url(q, "K R Puram", 2).endswith("k-r-puram-gid/?page=2")
    assert acres99.search_url(q, "KR Puram", 3) == (
        "https://www.99acres.com/search/property/buy/kr-puram-bangalore?preference=S&res_com=R"
        "&bedroom_num=2%2C3&budget_min=5000000&budget_max=20000000&page=3&city=22")
    r = Query(mode="rent", city="Pune", areas=["Baner"])
    assert housing.search_url(r, "Baner", 1) is None  # no rent guess: /in/rent/...-gid/ is a 404
    assert acres99.search_url(r, "Baner", 1).endswith("/rent/baner-pune?preference=R&res_com=R")


def test_acres99_guess_says_bangalore_with_its_city_id():
    q = Query(mode="rent", city="Bengaluru", areas=["Horamavu"], bhk=[2])
    assert acres99.search_url(q, "Horamavu", 1) == (
        "https://www.99acres.com/search/property/rent/horamavu-bangalore?preference=R&res_com=R&bedroom_num=2&city=22")


ACRES_HA = ("https://www.99acres.com/search/property/rent/horamavu-agara-bangalore"
            "?city=22&locality=11330&preference=R&res_com=R")
HOUSING_HA = "https://housing.com/rent/flats-for-rent-in-horamavu-agara-horamavu-bengaluru-P1vspalx3c9cl7b81"


def test_owner_area_urls_win_over_the_guess(monkeypatch):
    monkeypatch.setitem(config._data, "flats_area_urls", {
        "bengaluru|Horamavu Agara": {"acres99": ACRES_HA, "housing": HOUSING_HA}})
    q = Query(mode="rent", city="Bangalore", areas=["Horamavu Agara"], bhk=[2], price_max=40000)
    assert acres99.search_url(q, "horamavu agara", 1) == ACRES_HA + "&bedroom_num=2&budget_max=40000"
    # a rent link is never used for a buy search: the guess, labelled buy, is used instead
    b = Query(mode="buy", city="Bengaluru", areas=["Horamavu Agara"])
    assert "preference=S" in acres99.search_url(b, "Horamavu Agara", 2)
    assert "locality=" not in acres99.search_url(b, "Horamavu Agara", 2)
    assert housing.search_url(b, "Horamavu Agara", 1) == "https://housing.com/in/buy/bengaluru/horamavu-agara-gid/"
    assert housing.search_url(q, "Horamavu Agara", 1) == HOUSING_HA
    assert housing.search_url(q, "Horamavu Agara", 3) == HOUSING_HA + "?page=3"
    # another area, or another city, keeps the guess (Housing has none for rent)
    assert housing.search_url(q, "Baner", 1) is None
    assert "pune" in acres99.search_url(Query(mode="rent", city="Pune", areas=["x"]), "Horamavu Agara", 1)


@pytest.mark.parametrize("bad", [
    "http://www.99acres.com/x", "https://99acres.com/x", "https://www.99acres.com.evil.in/x",
    "https://user:pw@www.99acres.com/x", "https://www.99acres.com:8443/x", "https://housing.com/x", 5])
def test_area_url_off_host_refused_at_use_and_on_save(monkeypatch, bad):
    from core.config_schema import validate_update
    from flats.sources import check_area_urls
    monkeypatch.setitem(config._data, "flats_area_urls", {"bangalore|horamavu-agara": {"acres99": bad}})
    q = Query(mode="rent", city="Bangalore", areas=["Horamavu Agara"])
    assert "horamavu-agara-bangalore?preference=R&res_com=R" in acres99.search_url(q, "Horamavu Agara", 1)
    assert check_area_urls({"bangalore|horamavu-agara": {"acres99": bad}})
    assert validate_update({"flats_area_urls": {"bangalore|horamavu-agara": {"acres99": bad}}}, {})


def test_area_url_table_shape_on_save():
    from flats.sources import check_area_urls
    assert check_area_urls({"bangalore|horamavu-agara": {"acres99": ACRES_HA, "housing": HOUSING_HA}}) is None
    for bad in ([], {"horamavu": {"housing": HOUSING_HA}}, {"a|b": {}}, {"a|b": {"nobroker": HOUSING_HA}},
                {"a|b": HOUSING_HA}):
        assert check_area_urls(bad)


async def test_empty_plain_page_not_cached_and_logged(caplog):
    from flats.sources import cached_page

    class Plain:
        async def get(self, url, delay, headers=None):
            return "<html><title>We'll be back soon</title></html>"
    with caplog.at_level("INFO"):
        assert await cached_page(Plain(), "https://www.magicbricks.com/p?secret=1", lambda b: [], (0, 0)) == []
    assert store.page_get("https://www.magicbricks.com/p?secret=1") is None
    line = next(r.getMessage() for r in caplog.records if "0 listings" in r.getMessage())
    assert "https://www.magicbricks.com/p (" in line and "secret" not in line and "bytes" in line
    store.page_put("https://old", [])  # an empty row left by an older build is a miss
    assert await cached_page(Plain(), "https://old", lambda b: [], (0, 0)) == []


def test_housing_unreadable_page_is_empty_not_an_error():
    odd = '<script type="application/ld+json">[{"@type": {"x": 1}, "offers": {"price": 5}}]</script>'
    assert housing._parse_page(HOUSING_HA, "rent")(odd) == []


# --- parsers ---------------------------------------------------------------------------

def test_housing_project_is_one_listing_per_bhk():
    ls = housing.parse(housing_page(), "buy")
    assert [(l.id, l.bhk, l.builtup_sqft) for l in ls] == [("329603-3", 3, 1541), ("329603-4", 4, 2856)]
    a, b = ls
    assert a.price == 20099263 and b.price == round(13090 * 2856)
    assert (a.lat, a.lon, a.locality, a.society_name, a.posted_by) == (13.020823, 77.71138, "K R Puram", "Pride Euphora", "builder")
    assert a.url == "https://housing.com/in/buy/projects/page/329603-pride-euphora-by-pride-group-in-k-r-puram"
    assert all("housingcdn.com" in u for u in a.images) and len(a.images) == 2  # no video, no youtube, cover once
    assert "Pride Group" in a.description and "Sep, 2027" in a.description and "RERA" in a.description
    assert "estimated" in b.description and "estimated" not in a.description
    assert a.site_ref == {"listing_id": "329603", "type": "project"}


def _bulk(edit):
    d = json.loads((FX / "housing_bulk.json").read_text())
    edit(d["data"]["bulkPropertyDetails"][0])
    return browser.with_xhr(LONG, [json.dumps(d)])


def test_housing_odd_names_half_bhk_and_missing_rate():
    def edit(x):
        x["brands"] = [{"name": None}, {"name": 7}, {}, "x"]
        x["sellers"] = [{"name": None, "type": "Seller"}, {"name": "Ok Ltd"}]
        x["title"] = "A &amp; B"
        x["meta"]["paymentPlanBreakup"]["data"][0]["apartment_group_name"] = "2.5 BHK"
        x["features"] = [f for f in x["features"] if f.get("label") != "Avg. Price"]
        x.pop("builtUpArea")
    a, b = housing.parse(_bulk(edit), "buy")
    assert (a.bhk, b.bhk) == (2, 4) and a.price == 20099263 and b.price is None
    assert "By 7." in a.description and "Sellers: Ok Ltd." in a.description and "estimated" not in b.description
    assert a.title == "A &amp; B"  # the JSON is read as it is, never html-unescaped


def test_housing_page_without_xhr_falls_back_to_ld_json():
    ld = {"@type": "Apartment", "name": "Flat", "numberOfRooms": 2, "url": "https://housing.com/rent/1",
          "offers": {"price": 30000}}
    page = f'<html><script type="application/ld+json">{json.dumps(ld)}</script>{LONG}</html>'
    url = "https://housing.com/in/rent/pune/baner-gid/"
    assert [(l.id, l.price) for l in housing._parse_page(url, "rent")(page)] == [("https://housing.com/rent/1", 30000)]
    assert housing._parse_page(url, "rent")(LONG) == []


def housing_ld_page(blocks=None):
    blocks = json.loads((FX / "housing_ld.json").read_text()) if blocks is None else blocks
    return f'<html><script type="application/ld+json">{json.dumps(blocks)}</script>{LONG}</html>'


def test_housing_real_ld_json_is_one_listing_per_project():
    url = "https://housing.com/in/buy/bengaluru/k-r-puram-gid/"
    ls = housing._parse_page(url, "buy")(housing_ld_page())
    assert [(l.id, l.price, l.bhk, l.builtup_sqft, l.carpet_sqft) for l in ls] == [
        ("327771", 15_400_000, None, None, None), ("281945", 9_800_000, None, None, None)]
    a = ls[0]
    assert (a.source, a.society_name, a.project_id, a.locality, a.lat, a.posted_by, a.site_ref) == (
        "housing", "Sobha Neopolis", "327771", "Panathur", None, "builder", {})
    assert a.url.endswith("/page/327771-sobha-neopolis-by-sobha-ltd-in-panathur")
    assert a.images == ["https://is1-3.housingcdn.com/4f2250e8/abc/v0/fs/sobha_neopolis.jpg"]
    for part in ("Prices up to ₹41,200,000.", "By Sobha Ltd.", "Possession Dec, 2027.", "2, 3, 4 BHK"):
        assert part in a.description
    assert "Prices up to" not in ls[1].description  # one price, no range
    # @type as a plain string, and a page of only the ItemList, read the same way
    one = json.loads((FX / "housing_ld.json").read_text())[1] | {"@type": "ApartmentComplex"}
    assert [l.id for l in housing._parse_page(url, "buy")(housing_ld_page(one))] == ["327771"]
    assert housing._parse_page(url, "buy")(housing_ld_page(json.loads((FX / "housing_ld.json").read_text())[:1])) == []


def test_area_url_kind_must_match_the_search(monkeypatch):
    from flats.sources import link_mode
    assert [link_mode(u) for u in (ACRES_HA, HOUSING_HA, "https://www.99acres.com/search/property/buy/x?preference=S",
                                   "https://www.99acres.com/search/property/rent/x?preference=S",
                                   "https://housing.com/in/buy/bengaluru/x-gid/", "https://housing.com/page/1")] == [
        "rent", "rent", "buy", "buy", "buy", None]
    buy_link = "https://housing.com/in/buy/bengaluru/horamavu-gid/"
    monkeypatch.setitem(config._data, "flats_area_urls", {"bangalore|horamavu": {"housing": buy_link}})
    assert housing.search_url(Query(mode="buy", city="Bangalore", areas=["Horamavu"]), "Horamavu", 1) == buy_link
    assert housing.search_url(Query(mode="rent", city="Bangalore", areas=["Horamavu"]), "Horamavu", 1) is None


def test_area_url_own_page_is_replaced_by_the_hubs(monkeypatch):
    acres = "https://www.99acres.com/search/property/rent/horamavu-bangalore?preference=R&page=2"
    hous = "https://housing.com/rent/flats-for-rent-in-horamavu-bengaluru-P1?page=2"
    monkeypatch.setitem(config._data, "flats_area_urls", {"bangalore|horamavu": {"acres99": acres, "housing": hous}})
    q = Query(mode="rent", city="Bangalore", areas=["Horamavu"])
    assert housing.search_url(q, "Horamavu", 1) == "https://housing.com/rent/flats-for-rent-in-horamavu-bengaluru-P1"
    assert housing.search_url(q, "Horamavu", 3) == "https://housing.com/rent/flats-for-rent-in-horamavu-bengaluru-P1?page=3"
    u1, u3 = acres99.search_url(q, "Horamavu", 1), acres99.search_url(q, "Horamavu", 3)
    assert "page=" not in u1 and "preference=R" in u1
    assert u3.count("page=") == 1 and "page=3" in u3


def test_housing_rent_card_urls_must_be_housing_https_and_odd_blocks_are_skipped():
    blocks = json.loads((FX / "housing_rent_ld.json").read_text())
    card = blocks[1]
    bad_url = card | {"url": "javascript:alert(1)//housing.com/rent/1-500-sqft-1-bhk-x"}
    http_url = card | {"url": "http://housing.com/rent/2-500-sqft-1-bhk-x"}
    off_seller = card | {"url": "https://housing.com/rent/3-x", "offers": card["offers"] | {
        "seller": [{"@type": "RealEstateAgent", "name": "X", "url": "//evil.example/a"}]}}
    js_seller = card | {"url": "https://housing.com/rent/4-x", "offers": card["offers"] | {
        "seller": [{"@type": "RealEstateAgent", "url": "javascript:alert(1)"}]}}
    odd = card | {"@type": {"weird": 1}, "url": "https://housing.com/rent/5-x"}
    ls = housing._parse_page(HOUSING_HA, "rent")(housing_ld_page([bad_url, http_url, off_seller, odd, js_seller, card]))
    assert [l.id for l in ls] == ["3", "4", "21635204"]
    assert "seller_url" not in ls[0].site_ref and "seller_url" not in ls[1].site_ref
    assert ls[2].site_ref["seller_url"].startswith("https://housing.com/")


def test_housing_real_rent_page_reads_every_card():
    # the owner's page (2026-12-19, window mode, no listings XHR): 30 cards in ld+json, seller names scrubbed
    ls = housing._parse_page(HOUSING_HA, "rent")(housing_ld_page(json.loads((FX / "housing_rent_page.json").read_text())))
    # every card has price, coords and a photo; only the 1 RK has no BHK
    assert len(ls) == 30 and [l.id for l in ls if not (l.price and l.bhk and l.lat and l.images)] == ["21675518"]
    by_id = {l.id: l for l in ls}
    assert by_id["21690466"].bhk == 3 and by_id["21690466"].builtup_sqft == 2400  # an independent floor
    assert by_id["20721133"].bhk == 3  # a villa (SingleFamilyResidence)
    # every card's locality is the title's place, even where containedInPlace is a project or block
    blocks = json.loads((FX / "housing_rent_page.json").read_text())
    cards = [b for b in blocks if "/rent/" in str(b.get("url", ""))]
    assert [l.locality for l in ls] == [b["name"].split(" for rent in ")[1] for b in cards]
    assert ls[0].locality == "Jyotipuram"
    project = next(b for b in cards if (b.get("containedInPlace") or {}).get("name") == "Nitesh Forest Hills")
    assert by_id[housing._RENT_URL.match(project["url"]).group(1)].locality == "K R Puram"
    parse = lambda **kw: housing._parse_page(HOUSING_HA, "rent")(housing_ld_page([{**cards[0], **kw}]))[0].locality
    # no title: the url slug after -on-rent-in- minus the city
    assert parse(name="") == "Jyotipuram"
    assert parse(name="", url="https://housing.com/rent/9-500-sqft-1-bhk-apartment-on-rent-in-hsr-layout-bengaluru") \
        == "Hsr Layout"
    # no title nor slug: the address, cut at a price or size (any case), not any number
    bare = "https://housing.com/rent/9-500-sqft-1-bhk-x"
    got = [parse(name="", url=bare, address=a) for a in (
        "12th Main Road, HSR Layout", "Sector 5", "Mahindra Eden Kanakpura Road 48k Include maintenance",
        "Sunny Homes 2 Bhk near park", "Green Acres 1203 Sqft corner")]
    assert got == ["12th Main Road", "Sector 5", "Mahindra Eden Kanakpura Road", "Sunny Homes", "Green Acres"]
    # the 40-character cap cuts at the last space, never mid-word
    long = "Whitefield Hoskote Road Kannamangala Village Extension"
    assert parse(name=f"2 BHK Flat for rent in {long}") == "Whitefield Hoskote Road Kannamangala"
    assert housing._cap("x" * 50) == "x" * 40


def test_housing_rent_page_is_one_listing_per_card():
    blocks = json.loads((FX / "housing_rent_ld.json").read_text())
    a, b = housing._parse_page(HOUSING_HA, "rent")(housing_ld_page(blocks))
    assert (a.id, a.mode, a.price, a.bhk, a.builtup_sqft, a.locality, a.lat, a.lon, a.posted_by) == (
        "21635204", "rent", 27000, 2, 1180, "Horamavu", 13.040811, 77.654256, "agent")
    assert a.title == "2 BHK Flat for rent in Horamavu" and a.description == "Posted by Ali."
    assert a.images == ["https://is1-2.housingcdn.com/01c16c28/a1b2/v0/medium/2_bhk_apartment-for-rent-hennur.jpg"]
    assert a.site_ref == {"listing_id": "21635204", "url": blocks[1]["url"],
                          "seller_url": "https://housing.com/buy-property-by-ali-aid-51263400-in-bengaluru"}
    # string @type, string price, bad geo, http photo dropped, a Person seller is not guessed to be an owner
    assert (b.id, b.price, b.bhk, b.lat, b.lon, b.images, b.posted_by) == ("21700311", 14000, 1, None, None, [], None)
    assert b.site_ref == {"listing_id": "21700311", "url": blocks[2]["url"]}
    # only the ItemList, breadcrumbs and FAQ: nothing, so paging stops there
    assert housing._parse_page(HOUSING_HA, "rent")(housing_ld_page([blocks[0], blocks[3], blocks[4]])) == []


async def test_housing_ld_json_pages_until_an_empty_page():
    second = json.loads((FX / "housing_ld.json").read_text())
    for x in second[1:]:
        x["url"] = x["url"].replace("/page/", "/page/9")
    fake = Fake([(200, housing_ld_page()), (200, housing_ld_page(second)), (200, LONG)])
    q = Query(mode="buy", city="Bangalore", areas=["K R Puram"], max_pages=5)
    async with BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=[]) as b:
        got = await housing.fetch(q, "K R Puram", None, b)
    assert len(got) == 4 and len(fake.headers) == 3  # stopped at the empty page 3, never asked for 4 or 5
    assert store.page_get(housing.search_url(q, "K R Puram", 1)) is not None
    assert store.page_get(housing.search_url(q, "K R Puram", 3)) is None  # an empty browser page is never cached


def test_99acres_cards_escaped_like_the_real_page():
    card = (FX / "acres99_card.html").read_text()
    info = card.split("data-custominfo='")[1].split("'")[0]
    escaped = card.replace(f"data-custominfo='{info}'", f'data-custominfo="{html.escape(info)}"')
    for page in (card, escaped):
        ls = acres99.parse_page(page, "buy")
        assert [(l.id, l.bhk, l.price) for l in ls] == [("430996-3", 3, 20_100_000), ("430996-4", 4, 37_300_000)]
    l = ls[0]
    assert l.url == "https://www.99acres.com/pride-euphora-kr-puram-bangalore-east-npxid-r430996"
    assert (l.society_name, l.locality, l.posted_by, l.building_type) == ("Pride Euphora", "KR Puram", "builder", "apartment")
    assert l.images == ["https://newprojects.99acres.com/projects/pride_housing/pride_euphora/images/tbz3s4r_1723289372_510431669_med.jpg"]
    assert "Pride Group" in l.description and "Sep, 2027" in l.description and "RERA" in l.description
    assert l.site_ref == {"prop_id": "430996", "project": True}


def test_rupees():
    assert acres99.rupees("₹25,000 / month") == 25000
    assert acres99.rupees("₹45 Lac") == 4_500_000
    assert acres99.rupees("₹3.73 - 3.89 Cr") == 37_300_000
    assert acres99.rupees("no price") is None


def test_imports_unchanged_and_never_keep_site_ref():
    page = "<script>window.__initialData__=" + json.dumps(
        {"srp": {"pageData": {"properties": [{"PROP_ID": "7", "MIN_PRICE": "30000", "BEDROOM_NUM": "2"}]}}}) + "</script>"
    site, ls = imports.import_page(page, "https://www.99acres.com/rent", None)
    assert site == "acres99" and ls[0].id == "7" and ls[0].site_ref == {}
    assert acres99.parse_page(page, "rent")[0].site_ref == {"prop_id": "7", "project": False}


# --- XHR capture -----------------------------------------------------------------------

def test_with_xhr_keeps_json_and_drops_the_rest():
    out = browser.with_xhr("<p>", ['{"a": "</script>"}', "", None, "Checksum Missing", "{}", "nope", b'{"b": 1}'])
    blocks = out.split('<script type="application/json" id="hub-xhr">')
    assert len(blocks) == 3 and "</script>\"" not in out
    assert json.loads(blocks[1].split("</script>")[0]) == {"a": "</script>"}
    assert browser.wanted_xhr("https://housing.com/api/gql?bulkPropertyDetails=1") and not browser.wanted_xhr("https://x/a")


class Fake:
    def __init__(self, answers):
        self.answers, self.launched, self.headers = list(answers), [], []

    async def launch(self, proxy):
        self.launched.append(proxy)
        return self

    async def fetch(self, url, headers):
        self.headers.append(headers)
        return self.answers.pop(0) if self.answers else (200, LONG)

    async def close(self):
        pass


async def test_fetcher_appends_captures_and_checks_the_dom_only():
    bulk = (FX / "housing_bulk.json").read_text()
    fake = Fake([(200, LONG, [bulk, "Checksum Missing", ""]), (200, LONG, [])])
    async with BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=[]) as b:
        page = await b.get("https://housing.com/x", (0, 0))
        assert page.count('id="hub-xhr"') == 1 and len(housing.parse(page, "buy")) == 2
        assert await b.get("https://housing.com/y", (0, 0)) == LONG  # a page with no wall and no XHR: empty, no error


async def test_retry_rotation_is_a_fresh_launch_and_the_user_agent_never_changes_mid_session():
    from flats.sources import Blocked  # noqa: F401
    fake = Fake([(403, LONG), (200, LONG), (200, LONG)])
    async with BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=["http://a:1", "http://b:2"],
                              proxy_mode="retry") as b:
        await b.get("https://x/1", (0, 0), headers={"User-Agent": "other", "Referer": "r"})
        await b.get("https://x/2", (0, 0))
    assert len(fake.launched) == 2 and fake.launched[0] != fake.launched[1]  # a new identity after the block only
    assert all("User-Agent" not in h for h in fake.headers) and fake.headers[0] == {"Referer": "r"}


# --- source fetch, TTL, search errors ---------------------------------------------------

async def test_fetch_stops_at_an_empty_page_and_uses_the_cache():
    fake = Fake([(200, housing_page()), (200, LONG)])
    q = Query(mode="buy", city="Bangalore", areas=["K R Puram"], max_pages=3)
    async with BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=[]) as b:
        got = await housing.fetch(q, "K R Puram", None, b)
        assert len(got) == 2 and len(fake.headers) == 2
        # page 1 cached; the empty page 2 is not (it may have missed its XHR), so only it is fetched again
        assert len(await housing.fetch(q, "K R Puram", None, b)) == 2 and len(fake.headers) == 3


async def test_sources_refuse_plain_http():
    q = Query(mode="buy", city="Pune", areas=["Baner"])
    for mod in (housing, acres99):
        with pytest.raises(BrowserUnavailable):
            await mod.fetch(q, "Baner", None, Http())


def test_page_ttl_hours(monkeypatch):
    store.page_put("u", [], now=1000)
    monkeypatch.setitem(config._data, "flats_page_ttl_hours", 1)
    assert store.page_get("u", now=1000 + 3500) == [] and store.page_get("u", now=1000 + 3700) is None
    monkeypatch.setitem(config._data, "flats_page_ttl_hours", 48)
    store.page_put("v", [], now=1000 + 30 * 3600)  # the 24 h prune keeps pages the TTL still wants
    assert store.page_get("u", now=1000 + 30 * 3600) == []
    monkeypatch.setitem(config._data, "flats_page_ttl_hours", "junk")
    assert store.page_max_age() == 6 * 3600


async def test_browser_unavailable_is_one_sources_error(monkeypatch):
    async def geocode(http, a, city):
        return (12.9, 77.6)

    async def fine(q, a, c, http):
        return [Listing(source="nobroker", id="1", url="https://x", mode="rent", price=1, bhk=2, locality=a)]

    async def nope(q, a, c, http):
        raise BrowserUnavailable("99acres needs flats_browser")
    monkeypatch.setattr(search, "geocode", geocode)
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fine),
                                            "acres99": SimpleNamespace(fetch=nope, BROWSER=True)})
    monkeypatch.setattr(search.nearby, "annotate", lambda *a: _nosleep(None))
    monkeypatch.setattr(search.photos, "dedupe", lambda *a: _nosleep(None))
    q = Query(mode="rent", city="Bangalore", areas=["Baner"], sources=["nobroker", "acres99"], society="any")
    res = await search.run(q)
    assert res["errors"]["acres99"] == "99acres needs flats_browser" and res["counts"]["found"] == 1
    assert search.blocks.wait("source:acres99") is None  # not a refusal: no backoff


# --- failed background answers ----------------------------------------------------------

FAIL = '{"status":"fail","error":{"errorMsg":"Checksum Missing"},"responseStatus":"OK"}'


async def test_99acres_cards_survive_failed_and_empty_background_answers():
    card = (FX / "acres99_card.html").read_text()
    junk = [FAIL, "", None, b'{"status":"fa']  # the last: an aborted call's partial body
    fake = Fake([(200, card, junk), (200, LONG, junk)])
    q = Query(mode="buy", city="Bangalore", areas=["K R Puram"], max_pages=3)
    async with BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=[]) as b:
        got = await acres99.fetch(q, "K R Puram", None, b)
    assert [(l.id, l.bhk) for l in got] == [("430996-3", 3), ("430996-4", 4)]


async def test_99acres_page_of_only_a_failed_answer_is_empty_not_an_error():
    fake = Fake([(200, FAIL, [FAIL, "", None])])
    q = Query(mode="buy", city="Bangalore", areas=["K R Puram"], max_pages=2)
    async with BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=[]) as b:
        assert await acres99.fetch(q, "K R Puram", None, b) == []
    assert len(fake.headers) == 1


def test_housing_failed_answer_dropped_good_one_kept():
    page = browser.with_xhr(LONG, [FAIL, (FX / "housing_bulk.json").read_text()])
    assert page.count('id="hub-xhr"') == 1 and "Checksum" not in page
    assert len(housing.parse(page, "buy")) == 2


def test_magicbricks_asks_for_bangalore_not_bengaluru():
    from flats.sources import magicbricks
    q = Query(city="Bengaluru", areas=["Whitefield"], mode="rent")
    assert "cityName=Bangalore" in magicbricks.search_url(q, "Whitefield", 1)
    assert magicbricks.city_name("pune") == "Pune"
