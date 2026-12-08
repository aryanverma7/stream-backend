"""One module per site. Each has a pure `parse(...) -> list[Listing]` that the tests run
against saved pages. The scraped ones (magicbricks, nobroker, squareyards) also have
`async fetch(query, area, center, http)`; acres99 and housing (BROWSER = True) fetch only through
flats/browser.py's BrowserFetcher, and are otherwise read from a page the owner sent (flats/imports.py)."""
from __future__ import annotations

import asyncio
import random
import re
from datetime import datetime, timezone

import aiohttp

from core.logger import get_logger
from flats import store
from flats.models import Listing, to_int  # noqa: F401  (parsers import it from here)

log = get_logger("flats")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BLOCK_RETRY_SECONDS = 75  # one wait-and-retry after a rate-limit page, then give up for the run


class Blocked(Exception):
    """The site refused us (rate limit / bot wall). Stop this source for the run, never hammer."""


class Http:
    """One aiohttp session. Every request waits first: these sites rate-limit hard, and
    MagicBricks answers a burst with "We'll be back soon!" for several minutes."""

    def __init__(self, sleep=asyncio.sleep):
        self.sleep = sleep
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"},
            timeout=aiohttp.ClientTimeout(total=40))
        return self

    async def __aexit__(self, *exc):
        await self.session.close()

    async def _once(self, url: str, headers: dict | None) -> str:
        async with self.session.get(url, headers=headers) as r:
            body = await r.text(errors="replace")
            if r.status in (403, 406, 429) or "We'll be back soon" in body[:5000]:
                raise Blocked(f"{r.status} from {url.split('?')[0]}")
            r.raise_for_status()
            return body

    async def get(self, url: str, delay: tuple[float, float] = (2.0, 4.0), headers: dict | None = None) -> str:
        await self.sleep(random.uniform(*delay))
        try:
            return await self._once(url, headers)
        except Blocked:
            log.info("flats: blocked by %s, waiting %ss once", url.split("?")[0], BLOCK_RETRY_SECONDS)
            await self.sleep(BLOCK_RETRY_SECONDS)
            return await self._once(url, headers)


async def cached_page(http: Http, url: str, parse, delay: tuple[float, float]) -> list[Listing]:
    """A search page's listings, from the cache when fetched in the last few hours. Re-running
    a search with a different filter then costs the sites nothing."""
    hit = store.page_get(url)
    if hit is not None:
        return [Listing(**d) for d in hit]
    listings = parse(await http.get(url, delay=delay))
    if listings or not getattr(http, "is_browser", False):  # a browser page may just have missed its XHR
        store.page_put(url, [l.to_dict() for l in listings])
    return listings


# Text -> canonical amenity.
_AMENITY_TEXT = {
    "lift": r"\blifts?\b|elevator",
    "power_backup": r"power ?back ?up|dg back|generator|inverter",
    "security": r"security|gated|cctv|intercom",
    "gym": r"\bgym|gymnasium|fitness cent",
    "pool": r"swimming|\bpool\b",
    "clubhouse": r"club ?house|\bclub\b",
    "play_area": r"play ?(area|ground)|kids|children",
    "parking": r"parking",
    "pets": r"pets? (allowed|friendly)",
}


def amenities_from_text(*texts: str) -> set[str]:
    t = " | ".join(x for x in texts if x).lower()
    return {k for k, p in _AMENITY_TEXT.items() if re.search(p, t)}


def iso_from_ms(ms) -> str | None:
    n = to_int(ms)
    try:
        return datetime.fromtimestamp(n / 1000, timezone.utc).date().isoformat() if n else None
    except (OverflowError, OSError, ValueError):
        return None


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
