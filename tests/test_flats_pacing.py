"""Task 122: browser sources are paced like one person browsing, with an hourly page budget and a long backoff."""
from types import SimpleNamespace

import pytest

from core import db
from core.config import config
from flats import alerts, blocks, browser, search, store
from flats.browser import BrowserFetcher
from flats.models import Listing
from flats.sources import Blocked, PageLimit, cached_page

PAGE = "<html><body>" + "listing " * 50 + "</body></html>"
HOUSING = "https://housing.com/in/rent/pune/{}-gid/"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "pacing.db")
    monkeypatch.setattr(config, "_data", {"flats_browser_pages_per_hour": 2})


class Session:
    def __init__(self):
        self.urls = []

    async def fetch(self, url, headers):
        self.urls.append(url)
        return 200, PAGE

    async def close(self):
        pass


def fetcher(sleeps=None):
    s = Session()

    async def launch(proxy):
        return s

    async def sleep(t):
        if sleeps is not None:
            sleeps.append(t)
    return BrowserFetcher(launch=launch, sleep=sleep, proxies=[]), s


def one(html):
    return [Listing(source="housing", id="1", url="https://x", mode="rent", price=30000, bhk=2)]


def test_budget_counts_per_source_and_frees_after_an_hour():
    browser.take_page("housing", now=1000)
    browser.take_page("housing", now=1001)
    with pytest.raises(PageLimit, match=r"^Hourly page limit for Housing.com reached; try again later "
                                        r"\(pages already fetched are still used\)$"):
        browser.take_page("housing", now=1002)
    browser.take_page("acres99", now=1002)  # its own budget
    browser.take_page("housing", now=4601)  # the first load is an hour old now


def test_zero_turns_browser_sources_off():
    config._data["flats_browser_pages_per_hour"] = 0
    with pytest.raises(PageLimit, match="99acres is off"):
        browser.take_page("acres99")


@pytest.mark.asyncio
async def test_cache_hit_is_not_counted_and_a_miss_is():
    hit, miss = HOUSING.format("a"), HOUSING.format("b")
    store.page_put(hit, [l.to_dict() for l in one("")])
    f, s = fetcher()
    async with f:
        for _ in range(5):
            await cached_page(f, hit, one, (0, 0))
        await cached_page(f, miss, one, (0, 0))
    assert s.urls == [miss]
    assert db.get().execute("SELECT COUNT(*) FROM flat_browser_loads").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_spent_budget_loads_nothing_and_waits_for_nothing():
    browser.take_page("housing")
    browser.take_page("housing")
    sleeps = []
    f, s = fetcher(sleeps)
    async with f:
        with pytest.raises(PageLimit):
            await f.get(HOUSING.format("a"), delay=(10, 25))
    assert s.urls == [] and sleeps == []


@pytest.mark.asyncio
async def test_new_area_waits_the_area_gap_once():
    sleeps = []
    f, _ = fetcher(sleeps)
    config._data["flats_browser_pages_per_hour"] = 10
    async with f:
        await f.get(HOUSING.format("a"), delay=(10, 25))
        f.new_area("housing")
        await f.get(HOUSING.format("b"), delay=(10, 25))
        await f.get(HOUSING.format("c"), delay=(10, 25))
    assert len(sleeps) == 4 and 10 <= sleeps[2] <= 20
    assert all(10 <= t <= 25 for t in (sleeps[0], sleeps[1], sleeps[3]))


async def _nothing(*a, **k):
    return None


@pytest.mark.asyncio
async def test_search_stops_the_source_with_the_message_and_no_backoff(monkeypatch):
    f, s = fetcher()

    async def fetch(q, area, center, http):
        return await cached_page(http, HOUSING.format(area.lower()), one, (0, 0))

    for a in ("baner", "aundh", "wakad"):
        store.geocode_put(f"{a}, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"housing": SimpleNamespace(fetch=fetch, BROWSER=True)})
    monkeypatch.setattr(search, "browser_fetcher", lambda: f)
    monkeypatch.setattr(search.nearby, "annotate", _nothing)
    q = search.Query(mode="rent", city="Pune", areas=["Baner", "Aundh", "Wakad"], sources=["housing"], society="any")
    res = await search.run(q, user="aryan")
    assert len(s.urls) == 2
    assert res["errors"]["housing"].startswith("Hourly page limit for Housing.com reached")
    assert blocks.wait("source:housing") is None and alerts.recent() == []


@pytest.mark.asyncio
async def test_browser_source_refusal_backs_off_six_hours(monkeypatch):
    async def blocked(q, area, center, http):
        raise Blocked("403")

    store.geocode_put("baner, pune", (18.56, 73.78))
    monkeypatch.setattr(search, "SOURCES", {"housing": SimpleNamespace(fetch=blocked, BROWSER=True),
                                            "nobroker": SimpleNamespace(fetch=blocked)})
    monkeypatch.setattr(search.nearby, "annotate", _nothing)
    q = search.Query(mode="rent", city="Pune", areas=["Baner"], sources=["housing", "nobroker"], society="any")
    await search.run(q, user="aryan")
    assert blocks.wait("source:housing") == pytest.approx(6 * 3600, abs=5)
    assert blocks.wait("source:nobroker") == pytest.approx(1800, abs=5)


def test_browser_backoff_doubles_to_48_hours():
    kw = {"first": blocks.BROWSER_FIRST, "cap": blocks.BROWSER_MAX}
    assert [blocks.refused("k", now=0, **kw) for _ in range(5)] == [6 * 3600, 12 * 3600, 24 * 3600, 48 * 3600,
                                                                     48 * 3600]
