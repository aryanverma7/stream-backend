"""What is within 500 m of each listing, from OpenStreetMap's Overpass API.

One query per ~14 km block of results, never per listing; the answer is cached per 0.01 degree
cell for 30 days (flat_pois), so a cell asked once is not asked again. Distances are computed here."""
from __future__ import annotations

import asyncio
import math

import aiohttp

from core.logger import get_logger
from flats import store
from flats.models import NEARBY, Listing, _is_num, km

log = get_logger("flats")
OVERPASS = "https://overpass-api.de/api/interpreter"
UA = {"User-Agent": "flat-finder (personal)"}  # Overpass, like Nominatim, wants a descriptive one
RADIUS_M = 500
PAD_KM = 0.6          # cells fetched around a listing: a bit more than RADIUS_M
MAX_CELLS = 16        # a listing in India needs at most 3x3 cells
BLOCK = 13            # cells per query side: 0.13 degrees, about 14 km
MAX_QUERIES = 6       # per search
GAP_SECONDS = 2       # between two queries

_FILTERS = """
nwr["leisure"~"^(fitness_centre|park)$"];
nwr["amenity"~"^(gym|atm|bank|school|hospital|clinic|doctors|pharmacy|restaurant|cafe|fast_food|fuel)$"];
nwr["shop"~"^(hairdresser|barber|beauty|supermarket|convenience|greengrocer|general)$"];
nwr["station"~"^(subway|light_rail)$"];
nwr["railway"="station"]["subway"="yes"];
nwr["railway"="station"]["light_rail"="yes"];
nwr["highway"="bus_stop"];
"""
_TAGS = {
    "leisure": {"fitness_centre": "gym", "park": "park"},
    "amenity": {"gym": "gym", "atm": "atm", "bank": "atm", "school": "school", "hospital": "hospital",
                "clinic": "hospital", "doctors": "hospital", "pharmacy": "pharmacy", "restaurant": "restaurant",
                "cafe": "restaurant", "fast_food": "restaurant", "fuel": "petrol"},
    "shop": {"hairdresser": "salon", "barber": "salon", "beauty": "salon", "supermarket": "grocery",
             "convenience": "grocery", "greengrocer": "grocery", "general": "grocery"},
    "highway": {"bus_stop": "bus_stop"},
}


class OverpassError(Exception):
    pass


class QueryFailed(OverpassError):
    """The server ran the query and gave up (too heavy): a mirror would give up too, so no fallback."""


MIRRORS = ("https://overpass.private.coffee/api/interpreter", "https://overpass.kumi.systems/api/interpreter")  # tried when the main one fails


async def overpass(http, ql: str) -> dict:
    last: Exception = OverpassError("no endpoint")
    for url in (OVERPASS, *MIRRORS):
        try:
            return await _overpass_once(http, url, ql, 150 if url == OVERPASS else 45)
        except QueryFailed:
            raise
        except (OverpassError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:  # ValueError: an HTML error page
            last = e
            log.info("flats: Overpass %s failed: %s", url.split("/")[2], type(e).__name__)
    raise last


async def _overpass_once(http, url: str, ql: str, timeout: int) -> dict:
    async with http.session.post(url, data={"data": ql}, headers=UA,
                                 timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        if r.status != 200:
            raise OverpassError(f"answered {r.status}")
        data = await r.json(content_type=None)
    # a query that ran out of time still answers 200, with partial elements and an error remark
    if not isinstance(data, dict) or "error" in str(data.get("remark", "")).lower():
        raise QueryFailed("query failed on the server")
    return data


def categories(tags: dict) -> set[str]:
    cats = {m[tags[k]] for k, m in _TAGS.items() if tags.get(k) in m}
    if tags.get("station") in ("subway", "light_rail") or (
            tags.get("railway") == "station" and "yes" in (tags.get("subway"), tags.get("light_rail"))):
        cats.add("metro")
    return cats


def parse(data: dict) -> list[list]:
    """Overpass JSON ('out center') -> [[category, name, lat, lon], ...]; ways and relations by their centre."""
    out = []
    for e in data.get("elements") or []:
        if not isinstance(e, dict):
            continue
        pos = e.get("center") if isinstance(e.get("center"), dict) else e
        tags = e.get("tags") if isinstance(e.get("tags"), dict) else {}
        if not (_is_num(pos.get("lat")) and _is_num(pos.get("lon"))):
            continue
        name = tags.get("name") if isinstance(tags.get("name"), str) else None
        out += [[c, name, pos["lat"], pos["lon"]] for c in sorted(categories(tags))]
    return out


def cell(lat: float, lon: float) -> tuple[int, int]:
    return math.floor(lat * 100), math.floor(lon * 100)


def cells_around(lat: float, lon: float) -> list[tuple[int, int]]:
    dlat, dlon = PAD_KM / 111.0, PAD_KM / (111.0 * math.cos(math.radians(lat)))
    (i0, j0), (i1, j1) = cell(lat - dlat, lon - dlon), cell(lat + dlat, lon + dlon)
    if (i1 - i0 + 1) * (j1 - j0 + 1) > MAX_CELLS:  # near a pole: nothing sane to fetch
        return []
    return [(i, j) for i in range(i0, i1 + 1) for j in range(j0, j1 + 1)]


def blocks(cells: set) -> list[list]:
    """Group cells into squares of at most BLOCK cells a side, each anchored at the lowest remaining
    cell, so a compact cluster is one query wherever it sits on the grid."""
    left, out = set(cells), []
    while left:
        i0 = min(c[0] for c in left)
        j0 = min(c[1] for c in left if c[0] < i0 + BLOCK)
        group = [c for c in left if i0 <= c[0] < i0 + BLOCK and j0 <= c[1] < j0 + BLOCK]
        left -= set(group)
        out.append(group)
    return out


def summarize(lat: float, lon: float, pois: list[list]) -> dict:
    out = {c: {"count": 0, "nearest": None} for c in NEARBY}
    for cat, name, plat, plon in pois:
        m = km((lat, lon), (plat, plon)) * 1000
        if m <= RADIUS_M and cat in out:
            o = out[cat]
            o["count"] += 1
            if o["nearest"] is None or m < o["nearest"]["m"]:
                o["nearest"] = {"name": name, "m": round(m)}
    return out


async def annotate(http, listings: list[Listing], errors: dict) -> None:
    """Set nearby/nearby_score on every listing with a position; Overpass failing leaves them None."""
    located = [l for l in listings if l.lat is not None and l.lon is not None]
    wanted = {c for l in located for c in cells_around(l.lat, l.lon)}
    have = {}
    for c in wanted:
        if (hit := store.cache_get("flat_pois", f"{c[0]},{c[1]}")) is not None:
            have[c] = hit
    order = sorted(blocks(wanted - have.keys()), key=len, reverse=True)
    for n, cs in enumerate(order[:MAX_QUERIES]):
        i0, i1 = min(c[0] for c in cs), max(c[0] for c in cs)
        j0, j1 = min(c[1] for c in cs), max(c[1] for c in cs)
        if n:
            await http.sleep(GAP_SECONDS)
        try:
            pois = parse(await overpass(http, f"[out:json][timeout:120][bbox:{i0 / 100},{j0 / 100},"
                                              f"{(i1 + 1) / 100},{(j1 + 1) / 100}];({_FILTERS});out center;"))
        except Exception as e:  # down or refusing: nearby stays unknown, nothing else fails
            log.warning("flats: Overpass failed: %s %s", type(e).__name__, e)
            errors["nearby"] = "OpenStreetMap (Overpass) did not answer; nearby places are unknown for this search"
            break
        got = {(i, j): [] for i in range(i0, i1 + 1) for j in range(j0, j1 + 1)}
        for p in pois:
            if (c := cell(p[2], p[3])) in got:
                got[c].append(p)
        store.cache_put("flat_pois", {f"{c[0]},{c[1]}": v for c, v in got.items()})
        have.update(got)
    else:
        if len(order) > MAX_QUERIES:
            errors["nearby"] = "results spread too wide; nearby places are unknown for some flats"
    for l in located:
        cs = cells_around(l.lat, l.lon)
        if cs and all(c in have for c in cs):
            l.nearby = summarize(l.lat, l.lon, [p for c in cs for p in have[c]])
            l.nearby_score = sum(v["count"] > 0 for v in l.nearby.values())
