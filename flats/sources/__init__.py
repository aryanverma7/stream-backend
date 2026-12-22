"""One module per site. Each has a pure `parse(...) -> list[Listing]` that the tests run
against saved pages. The scraped ones (magicbricks, nobroker, squareyards) also have
`async fetch(query, area, center, http)`; acres99 and housing (BROWSER = True) fetch only through
flats/browser.py's BrowserFetcher, and are otherwise read from a page the owner sent (flats/imports.py)."""
from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

from core.config import config
from core.logger import get_logger
from flats import store
from flats.models import Listing, to_int  # noqa: F401  (parsers import it from here)

log = get_logger("flats")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BLOCK_RETRY_SECONDS = 75  # one wait-and-retry after a rate-limit page, then give up for the run


class Blocked(Exception):
    """The site refused us (rate limit / bot wall). Stop this source for the run, never hammer."""


class PageLimit(Exception):
    """This browser source's hourly page budget is spent (flats_browser_pages_per_hour). Stops it for this search,
    with no alert and no backoff: the site refused nothing."""


class NoAreaPage(Exception):
    """The hub's guessed area URL came back as a readable page with no listings (no wall): the site has no page
    there, so the owner must add its link. search.run records it under errors[source], never as a silent 0."""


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
    if hit:  # an empty page is never cached (a missed XHR, a soft block, a wrong URL); an old empty row is a miss
        return [Listing(**d) for d in hit]
    body = await http.get(url, delay=delay)
    listings = parse(body)
    if listings:
        store.page_put(url, [l.to_dict() for l in listings])
    else:  # the fetch loops stop at the first empty page, so this is once per source and area
        from flats.browser import _wall  # browser imports this module
        log.info("flats: 0 listings from %s (%d bytes, wall marker: %s)", url.split("?")[0], len(body), _wall(body))
    return listings


# ---------- owner's area URL table (flats_area_urls) ----------
AREA_URL_HOSTS = {"acres99": "www.99acres.com", "housing": "housing.com"}
_CITY_SAME = {"bengaluru": "bangalore"}


def _city(c: str) -> str:
    s = slug(c)
    return _CITY_SAME.get(s, s)


def area_url_ok(url, source: str) -> bool:
    """Only https on the source's own host: no other host, port or credentials."""
    if not isinstance(url, str) or source not in AREA_URL_HOSTS:
        return False
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return False
    return p.scheme == "https" and p.netloc == AREA_URL_HOSTS[source]  # netloc: no user, password or port


def check_area_urls(value) -> str | None:
    """flats_area_urls' save check: {"<city>|<area>": {"acres99": url, "housing": url}}."""
    if not isinstance(value, dict):
        return 'Must be {"bangalore|horamavu-agara": {"acres99": "https://www.99acres.com/...", "housing": "https://housing.com/..."}}'
    for key, urls in value.items():
        city, _, area = str(key).partition("|")
        if not slug(city) or not slug(area):
            return f'"{key}" must be "<city>|<area>", like "bangalore|horamavu-agara"'
        if not isinstance(urls, dict) or not urls:
            return f'"{key}" must map to {{"acres99": url, "housing": url}}'
        for source, url in urls.items():
            if source not in AREA_URL_HOSTS:
                return f'"{key}": unknown site "{source}" (acres99 or housing)'
            if not area_url_ok(url, source):
                return f'"{key}" {source}: must be an https://{AREA_URL_HOSTS[source]}/ link'
    return None


def link_mode(url: str) -> str | None:
    """rent / buy as a site link says it: 99acres preference=R|S first, else a /rent/ or /buy/ path segment
    (99acres /search/property/rent/..., Housing /rent/... and /in/buy/...), else -for-rent- / -for-sale- in the
    path. None when the link does not say."""
    p = urlsplit(url.strip())
    pref = dict(parse_qsl(p.query)).get("preference", "").upper()
    if pref in ("R", "S"):
        return "rent" if pref == "R" else "buy"
    segs = set(p.path.lower().split("/"))
    if "rent" in segs or "buy" in segs:
        return "rent" if "rent" in segs else "buy"
    path = p.path.lower()  # 99acres' own /property-for-rent-in-horamavu-bangalore-ffid form
    return "rent" if "-for-rent-" in path else "buy" if "-for-sale-" in path else None


def _resolved_key(source: str, city: str, area: str, mode: str) -> str:
    return f"{source}|{mode}|{_city(city)}|{slug(area)}"


def _stored_area_url(source: str, city: str, area: str, mode: str | None) -> str | None:
    """The owner's table entry, else the URL the site's own search box gave (ensure_area_url)."""
    table = config.get("flats_area_urls") or {}
    if isinstance(table, dict):
        for key, urls in table.items():
            c, _, a = str(key).partition("|")
            if _city(c) == _city(city) and slug(a) == slug(area) and isinstance(urls, dict) and urls.get(source):
                return urls[source]  # the owner's word, even a bad one: area_url refuses it, no auto lookup then
    hit = store.cache_get("flat_area_urls", _resolved_key(source, city, area, mode)) if mode else None
    return hit if mode_url_ok(hit, source, mode) else None  # an older build's bad find is looked up again


def mode_url_ok(url, source: str, mode: str | None) -> bool:
    """Housing's rent search pages are /rent/flats-for-rent-in-<area>-<place>-<city>-<id>; its /in/rent/...-gid/
    form is a 404 (seen 2026-12-19) and /in/buy/ is a buy page, so a Housing rent link must be the first form."""
    if source != "housing" or mode != "rent":
        return True
    return isinstance(url, str) and urlsplit(url.strip()).path.startswith("/rent/flats-for-rent-in-")


def area_url(source: str, city: str, area: str, params: dict, mode: str | None = None) -> str | None:
    """The owner's URL for this city and area, else the one found by the site's own search box, with `params` added
    where it lacks them (its own values win, except page, which always comes from `params`).
    None when there is none, it fails area_url_ok, or it is a rent link for a buy search (or the reverse):
    the hub's guess is used then, so a page is never labelled with the wrong mode."""
    url = _stored_area_url(source, city, area, mode)
    if not area_url_ok(url, source) or (mode and link_mode(url) not in (None, mode)) or not mode_url_ok(url, source, mode):
        return None
    p = urlsplit(url.strip())
    # the link's own page= is dropped: the hub pages it (page 1 passes no page, as its own URLs do)
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != "page"]
    have = {k for k, _ in query}
    query += [(k, str(v)) for k, v in params.items() if k not in have]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(query), ""))


_resolve_failed: dict[str, float] = {}
RESOLVE_RETRY_SECONDS = 3600
LOOKUP_FAILS_MAX = 2  # per search and source (the fetcher's lookup_failures): then guess or owner URL only
NAME_PARTS = ("suburb", "neighbourhood", "quarter", "residential")  # Nominatim address parts, then layouts (never the road: a road runs through other localities)
_last_nominatim = 0.0


def nominatim_wait() -> float:
    """Seconds to wait before the next Nominatim request, the slot taken now (its rule: at most 1 request per
    second, shared by every caller)."""
    global _last_nominatim
    wait = max(0.0, 1.0 - (time.monotonic() - _last_nominatim))
    _last_nominatim = time.monotonic() + wait
    return wait


async def area_names(area: str, city: str) -> list[str]:
    """Other names of the place, for a site that does not know the typed one: its suburb, neighbourhood and layout
    as OpenStreetMap Nominatim gives them (one request, 1 s apart, cached 30 days in flat_places as
    names|<city>|<area>). A failed lookup is [] and not cached."""
    key = f"names|{_city(city)}|{slug(area)}"
    if (hit := store.cache_get("flat_places", key)) is not None:
        return hit
    url = "https://nominatim.openstreetmap.org/search?" + urlencode(
        {"q": f"{area}, {city}, India", "format": "json", "limit": 1, "countrycodes": "in", "addressdetails": 1})
    try:
        await asyncio.sleep(nominatim_wait())
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10),
                                         headers={"User-Agent": "flat-finder (personal)"}) as s:
            async with s.get(url) as r:
                r.raise_for_status()
                res = await r.json(content_type=None)
        first = res[0] if isinstance(res, list) and res and isinstance(res[0], dict) else {}
        addr = first.get("address") if isinstance(first.get("address"), dict) else {}
        layouts = [p.strip() for p in str(first.get("display_name") or "").split(",") if "layout" in p.lower()]
        names = list(dict.fromkeys([str(addr[k]) for k in NAME_PARTS if addr.get(k)] + layouts))
    except Exception as e:
        log.info("flats: other names for %r not found (%s)", area, type(e).__name__)
        return []
    store.cache_put("flat_places", {key: names})
    return names


async def ensure_area_url(http, source: str, city: str, area: str, mode: str) -> None:
    """Find and keep the site's own URL for this area when neither the owner's table nor an earlier search has
    one, trying the area's other names (area_names) when the site does not know it; the URL is kept under the typed
area. Failure only logs (a wrong or missing URL falls back to the hub's guess) and is not retried for an hour;
    Blocked goes to the caller as for any page (a browser that cannot do the lookup, like camoufox, just fails it)."""
    if _stored_area_url(source, city, area, mode):
        return
    key = _resolved_key(source, city, area, mode)
    now = time.monotonic()
    if now - _resolve_failed.get(key, -RESOLVE_RETRY_SECONDS) < RESOLVE_RETRY_SECONDS:
        return
    fails = getattr(http, "lookup_failures", None)  # one per search: a lookup can take RESOLVE_TIMEOUT per area
    if fails is not None and fails.get(source, 0) >= LOOKUP_FAILS_MAX:
        return
    from flats.browser import ScreenLocked
    try:
        from flats.resolve import url_names
        # other names only for a fetcher that can look up (a camoufox one cannot: no request for nothing)
        names = await area_names(area, city) if getattr(http, "can_resolve", False) else []
        url = await http.resolve(source, area, mode, city, names)
        why = ("area_url_ok" if not area_url_ok(url, source) else
               f"link_mode {link_mode(url)} != {mode}" if link_mode(url) != mode else
               "mode_url_ok" if not mode_url_ok(url, source, mode) else
               "url_names" if not any(url_names(url, p) for p in (area, *names)) else None)
        if why:
            path = urlsplit(url).path if isinstance(url, str) else repr(url)[:40]
            raise LookupError(f"the site led somewhere that is not this area ({why} failed on {path})")
    except (Blocked, PageLimit, ScreenLocked):  # not this area's failure: never counted against it
        raise
    except Exception as e:
        _resolve_failed[key] = now
        if fails is not None:
            fails[source] = fails.get(source, 0) + 1
        log.info("flats: %s area URL for %r not found (%s: %s)", source, area, type(e).__name__, str(e)[:120])
        return
    store.cache_put("flat_area_urls", {key: url})
    log.info("flats: %s area URL for %r found: %s", source, area, url.split("?")[0])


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
