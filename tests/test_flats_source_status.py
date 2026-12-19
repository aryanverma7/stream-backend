"""Per-site progress for the search page: search.run's source_status callback and the job's 'sources'."""
from types import SimpleNamespace

import pytest

from core import db
from core.config import config
from flats import blocks, search, store
from flats.models import Listing
from flats.sources import Blocked, PageLimit

AREAS = ["Baner", "Aundh"]


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "status.db")
    monkeypatch.setattr(config, "_data", {})
    for a in AREAS:
        store.geocode_put(f"{a.lower()}, pune", (18.56, 73.78))

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(search.nearby, "annotate", nothing)


async def _run(monkeypatch, fetch):
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    seen, sources = [], {}

    def status(name, **f):
        seen.append(dict(f))
        sources.setdefault(name, {}).update(f)
    q = search.Query(mode="rent", city="Pune", areas=AREAS, sources=["nobroker"], society="any")
    await search.run(q, user="aryan", source_status=status)
    return seen, sources["nobroker"]


def _flat(area):
    return Listing(source="nobroker", id=area, url="https://x", mode="rent", price=30000, bhk=2)


@pytest.mark.asyncio
async def test_done_counts_areas_and_listings(monkeypatch):
    async def fetch(q, area, center, http):
        return [_flat(area)]
    seen, st = await _run(monkeypatch, fetch)
    assert seen[0]["state"] == "waiting" and seen[0]["areas_total"] == 2
    assert {"state": "fetching", "area": "Aundh"} in seen
    assert st == {"state": "done", "area": None, "areas_done": 2, "areas_total": 2, "listings": 2, "error": None}


@pytest.mark.asyncio
async def test_blocked_is_failed_without_a_url(monkeypatch):
    async def fetch(q, area, center, http):
        raise Blocked("403 https://www.nobroker.in/secret-path")
    _, st = await _run(monkeypatch, fetch)
    assert st["state"] == "failed" and st["error"] == "blocked by the site"


@pytest.mark.asyncio
async def test_every_area_erroring_is_failed(monkeypatch):
    async def fetch(q, area, center, http):
        raise ValueError("bad page")
    _, st = await _run(monkeypatch, fetch)
    assert st["state"] == "failed" and st["areas_done"] == 2 and st["error"] == "every area failed to load"


@pytest.mark.asyncio
async def test_cooldown_is_skipped_with_the_message(monkeypatch):
    blocks.refused("source:nobroker")

    async def fetch(q, area, center, http):
        raise AssertionError("not fetched during a cooldown")
    _, st = await _run(monkeypatch, fetch)
    assert st["state"] == "skipped" and st["error"].startswith("blocked earlier, skipped")


@pytest.mark.asyncio
async def test_page_limit_is_skipped_with_the_message(monkeypatch):
    async def fetch(q, area, center, http):
        if area == "Aundh":
            raise PageLimit("Hourly page limit for Housing.com reached")
        return [_flat(area)]
    _, st = await _run(monkeypatch, fetch)
    assert st["state"] == "skipped" and st["areas_done"] == 1 and st["listings"] == 1
    assert st["error"] == "Hourly page limit for Housing.com reached"


@pytest.mark.asyncio
async def test_pages_with_no_listings_are_done_with_a_message(monkeypatch):
    async def fetch(q, area, center, http):
        return []
    _, st = await _run(monkeypatch, fetch)
    assert st["state"] == "done" and st["error"] == (
        "0 listings found for these areas and filters")


@pytest.mark.asyncio
async def test_no_area_page_is_named_per_area_not_a_silent_zero(monkeypatch):
    from flats.sources import NoAreaPage

    async def fetch(q, area, center, http):
        if area == "Baner":
            raise NoAreaPage(f"Housing has no page for {area}; add its link")
        return [_flat(area)]
    _, st = await _run(monkeypatch, fetch)
    assert st["state"] == "done" and st["listings"] == 1 and st["error"] == "Housing has no page for Baner; add its link"

    async def none(q, area, center, http):
        raise NoAreaPage(f"no page for {area}")
    _, st = await _run(monkeypatch, none)
    assert st["state"] == "done" and st["error"] == "no page for Baner; no page for Aundh"


@pytest.mark.asyncio
async def test_every_area_without_a_page_is_done_and_clears_the_backoff(monkeypatch):
    from flats.sources import NoAreaPage
    oks = []
    real_ok = blocks.ok
    monkeypatch.setattr(blocks, "ok", lambda key: (oks.append(key), real_ok(key)))

    async def none(q, area, center, http):
        raise NoAreaPage(f"Housing found nothing for {area}")
    _, st = await _run(monkeypatch, none)
    assert st["state"] == "done" and st["areas_done"] == 2
    assert st["error"] == "Housing found nothing for Baner; Housing found nothing for Aundh"
    assert oks == ["source:nobroker"]  # the pages did load
