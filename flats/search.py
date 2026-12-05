"""Scrape -> place in an area -> classify society -> filter -> merge duplicates across sites."""
from __future__ import annotations

import asyncio
import json
import math
import time
from urllib.parse import urlencode

from core.logger import get_logger
from flats import society, store
from flats.models import Listing, Query
from flats.sources import Blocked, Http, magicbricks, nobroker, squareyards

log = get_logger("flats")
SOURCES = {"magicbricks": magicbricks, "nobroker": nobroker, "squareyards": squareyards}
_last_geocode = 0.0  # Nominatim's rule is at most 1 request per second


async def geocode(http: Http, area: str, city: str) -> tuple[float, float] | None:
    global _last_geocode
    key = f"{area}, {city}".lower()
    if (hit := store.geocode_get(key)) is not None:
        return tuple(hit) if hit else None
    # OpenStreetMap Nominatim: free, 1 request/s, wants a descriptive User-Agent.
    url = "https://nominatim.openstreetmap.org/search?" + urlencode(
        {"q": f"{area}, {city}, India", "format": "json", "limit": 1, "countrycodes": "in"})
    wait = 1.0 - (time.monotonic() - _last_geocode)
    _last_geocode = time.monotonic() + max(wait, 0)
    body = await http.get(url, delay=(max(wait, 0), max(wait, 0)),
                          headers={"User-Agent": "flat-finder (personal)"})
    res = json.loads(body)
    center = (float(res[0]["lat"]), float(res[0]["lon"])) if res else None
    store.geocode_put(key, center)
    return center


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def place(l: Listing, centers: dict[str, tuple | None], radius: float) -> bool:
    """Assign the listing to the nearest wanted area within the radius, else by locality name.
    Sites pad thin results with listings from across the city; this drops them."""
    if l.lat and l.lon:
        best = min(((km((l.lat, l.lon), c), a) for a, c in centers.items() if c), default=None)
        if best and best[0] <= radius:
            l.area, l.distance_km = best[1], round(best[0], 2)
            return True
    loc = (l.locality or "").lower()
    for a in centers:
        if a.lower() in loc:
            l.area = a
            return True
    return False


def matches(l: Listing, q: Query) -> bool:
    """Hard filters. Missing data never fails a filter; it lands in l.unverified instead,
    so a listing that might fit is shown with a warning rather than silently lost."""
    unv = []

    def rng(v, lo, hi, label) -> bool:
        if v is None:
            if lo or hi:
                unv.append(label)
            return True
        return (lo is None or v >= lo) and (hi is None or v <= hi)

    if q.bhk and l.bhk is not None and l.bhk not in q.bhk and not (l.bhk >= 5 and max(q.bhk) >= 5):
        return False
    if not rng(l.price, q.price_min, q.price_max, "price"):
        return False
    carpet = l.carpet_sqft
    if carpet is None and l.builtup_sqft and (q.carpet_min or q.carpet_max):
        carpet = round(l.builtup_sqft * 0.8)  # rough carpet from built-up; flagged below
        unv.append("carpet area (estimated from built-up)")
    if not rng(carpet, q.carpet_min, q.carpet_max, "carpet area"):
        return False
    if q.furnishing:
        if l.furnishing is None:
            unv.append("furnishing")
        elif l.furnishing not in q.furnishing:
            return False
    for need in q.must_have:
        if need in l.amenities:
            continue
        if l.amenities_known and need not in ("pets", "parking", "car_parking"):
            return False  # the site lists its amenities and this one isn't there
        unv.append(need)
    if q.tenant and q.mode == "rent":
        if not l.tenants:
            unv.append("tenant preference")
        elif q.tenant not in l.tenants:
            return False
    if q.posted_by and l.posted_by and l.posted_by != q.posted_by and not (
            q.posted_by == "owner" and l.posted_by == "builder"):
        return False
    l.unverified = unv
    return society.passes(l, q.society)


def merge_duplicates(listings: list[Listing]) -> list[Listing]:
    """The same flat is often posted on several sites. Same society + BHK + floor, price
    within 3%: keep the most detailed copy and list the others under also_on."""
    def detail(l: Listing) -> int:
        return sum(v not in (None, "", []) for v in vars(l).values())

    kept: list[Listing] = []
    for l in sorted(listings, key=detail, reverse=True):
        name = society.norm_name(l.society_name)
        twin = next((k for k in kept if name and k.source != l.source
                     and society.same_society(society.norm_name(k.society_name), name) and k.bhk == l.bhk
                     and (k.floor is None or l.floor is None or k.floor == l.floor)
                     and k.price and l.price and abs(k.price - l.price) <= 0.03 * k.price), None)
        if twin:
            twin.also_on.append({"source": l.source, "url": l.url, "price": l.price})
        else:
            kept.append(l)
    return kept


async def run(q: Query, progress=lambda msg: None) -> dict:
    errors: dict[str, str] = {}
    async with Http() as http:
        centers = {}
        for a in q.areas:
            try:
                centers[a] = await geocode(http, a, q.city)
            except Exception as e:  # the map being down still leaves matching by locality name
                log.warning("flats: geocode %s failed: %s", a, e)
                centers[a] = None
            if centers[a] is None:
                errors[f"geocode:{a}"] = "area not found on the map; matched by name only"

        async def one_source(name: str) -> list[Listing]:
            got = []
            for a in q.areas:
                try:
                    progress(f"{name}: {a}")
                    got += await SOURCES[name].fetch(q, a, centers[a], http)
                except Blocked as e:
                    errors[name] = f"blocked, stopped for this search: {e}"
                    break
                except Exception as e:  # one site breaking must not sink the others
                    log.exception("flats: %s failed on %s", name, a)
                    errors[f"{name}:{a}"] = f"{type(e).__name__}: {e}"
            return got

        batches = await asyncio.gather(*(one_source(s) for s in q.sources))

    if q.include_imported:
        batches.append(store.imported_since(q.mode))
    raw = {(l.source, l.id): l for b in batches for l in b}  # pages overlap; same id once
    for l in raw.values():
        l.also_on, l.unverified = [], []  # imported rows carry what a previous search set
    placed = [l for l in raw.values() if place(l, centers, q.radius_km)]
    corr = society.corroboration(placed)
    for l in placed:
        society.classify(l, corr)
    first_seen = store.save(placed, q.mode)
    for l in placed:
        l.first_seen = first_seen.get((l.source, l.id))
    kept = merge_duplicates([l for l in placed if matches(l, q)])
    kept.sort(key=lambda l: (-l.society_score, l.price or 0))
    return {
        "query": vars(q),
        "counts": {"found": len(raw), "in_areas": len(placed), "shown": len(kept),
                   "by_source": {s: sum(l.source == s for l in raw.values()) for s in {l.source for l in raw.values()}}},
        "errors": errors,
        "listings": [l.to_dict() for l in kept],
    }
