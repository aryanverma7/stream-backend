"""Type-ahead for the flat finder's area and office boxes: Photon (photon.komoot.io, OpenStreetMap, built for
search-as-you-type; Nominatim's policy forbids that), India only. Answers are cached a day in memory; any
failure is an empty list, so the box stays a plain text box."""
from __future__ import annotations

import json
import time
from urllib.parse import urlencode

import aiohttp

from core.logger import get_logger

log = get_logger("flats")
URL = "https://photon.komoot.io/api/"
INDIA_BBOX = "68,6,98,36"
AREA_KINDS = {"suburb", "neighbourhood", "quarter", "city_district", "locality", "village", "town", "city", "hamlet"}
TTL = 86400
MAX_CACHE = 2000
cache: dict[tuple, tuple[float, list[dict]]] = {}  # ponytail: in memory, lost on restart; fine for a day of hints


def _label(p: dict, kind: str) -> str:
    name = p.get("name") or p.get("street") or ""
    rest = [x for x in (p.get("district") if kind == "place" else None, p.get("city") or p.get("county"), p.get("state")) if x]
    return ", ".join(dict.fromkeys([name, *rest])) if name else ""


def pick(features: list, kind: str) -> list[dict]:
    """Photon features -> [{value, label}]. An area is a named locality; a place (an office) is anything."""
    out, seen = [], set()
    for f in features:
        p = f.get("properties") or {}
        if p.get("countrycode") not in (None, "IN"):
            continue
        if kind == "area" and p.get("osm_value") not in AREA_KINDS and p.get("type") not in AREA_KINDS:
            continue
        label = _label(p, kind)
        value = label if kind == "place" else (p.get("name") or "")
        if not value or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append({"value": value, "label": label})
    return out[:6]


async def lookup(q: str, city: str, kind: str, session: aiohttp.ClientSession | None = None, now: float | None = None) -> list[dict]:
    q, city = q.strip()[:80], city.strip()[:60]
    if len(q) < 2 or kind not in ("area", "place"):
        return []
    key = (kind, city.lower(), q.lower())
    now = time.time() if now is None else now
    if (hit := cache.get(key)) and now - hit[0] < TTL:
        return hit[1]
    text = f"{q}, {city}" if city and kind == "area" else q
    url = URL + "?" + urlencode({"q": text, "limit": 12, "lang": "en", "bbox": INDIA_BBOX})
    try:
        async with (session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6))) as s:
            async with s.get(url, headers={"User-Agent": "flat-finder (personal)"}) as r:
                r.raise_for_status()
                found = pick(json.loads(await r.text()).get("features", []), kind)
    except Exception as e:  # never let a hint box break the form
        log.info("flats: suggest failed: %s", type(e).__name__)
        return []
    if len(cache) >= MAX_CACHE:
        cache.clear()
    cache[key] = (now, found)
    return found
