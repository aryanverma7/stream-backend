"""Type-ahead for the flat finder's area and office boxes: Photon (photon.komoot.io, OpenStreetMap, built for
search-as-you-type; Nominatim's policy forbids that), India only. Answers are cached a day in memory; any
failure is an empty list, so the box stays a plain text box. When Photon fails (the Mac Mini cannot reach it),
Nominatim answers instead, through the geocoder's 1 request/s limiter, and Photon is skipped for 10 minutes."""
from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import urlencode

import aiohttp

from core.logger import get_logger
from flats import search

log = get_logger("flats")
URL = "https://photon.komoot.io/api/"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_SKIP_SECONDS = 600
NOMINATIM_MAX_WAIT = 2.0  # seconds; a later Nominatim slot is not claimed, the box just shows nothing
photon_skip_until = 0.0  # after a Photon failure, go straight to Nominatim until then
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


def pick_nominatim(results: list, kind: str) -> list[dict]:
    """Nominatim jsonv2 results -> the same [{value, label}] as pick; the label is display_name's first 3 parts."""
    out, seen = [], set()
    for r in results:
        if kind == "area" and r.get("type") not in AREA_KINDS and r.get("addresstype") not in AREA_KINDS:
            continue
        parts = [x.strip() for x in (r.get("display_name") or "").split(",") if x.strip()]
        label = ", ".join(dict.fromkeys(parts[:3]))
        value = label if kind == "place" else (r.get("name") or (parts[0] if parts else ""))
        if not value or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append({"value": value, "label": label})
    return out[:6]


async def _get_json(s, url: str):
    async with s.get(url, headers=search.NOMINATIM_HEADERS) as r:
        r.raise_for_status()
        return json.loads(await r.text())


async def lookup(q: str, city: str, kind: str, session: aiohttp.ClientSession | None = None, now: float | None = None) -> list[dict]:
    global photon_skip_until
    q, city = q.strip()[:80], city.strip()[:60]
    if len(q) < 2 or kind not in ("area", "place"):
        return []
    key = (kind, city.lower(), q.lower())
    now = time.time() if now is None else now
    if (hit := cache.get(key)) and now - hit[0] < TTL:
        return hit[1]
    text = f"{q}, {city}" if city and kind == "area" else q
    try:
        async with (session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4))) as s:
            found = None
            if now >= photon_skip_until:
                url = URL + "?" + urlencode({"q": text, "limit": 12, "lang": "en", "bbox": INDIA_BBOX})
                try:
                    found = pick((await _get_json(s, url)).get("features", []), kind)
                except Exception as e:
                    log.info("flats: suggest Photon failed (%s), using Nominatim for %d min", type(e).__name__, PHOTON_SKIP_SECONDS // 60)
                    photon_skip_until = now + PHOTON_SKIP_SECONDS
            if found is None:
                if (wait := search.nominatim_wait(max_wait=NOMINATIM_MAX_WAIT)) is None:
                    return []  # busy: a hint is not worth queueing behind geocoding; not cached
                await asyncio.sleep(wait)
                url = NOMINATIM_URL + "?" + urlencode({"format": "jsonv2", "addressdetails": 1, "countrycodes": "in", "limit": 8, "q": text})
                found = pick_nominatim(await _get_json(s, url), kind)
    except Exception as e:  # never let a hint box break the form
        log.info("flats: suggest failed: %s", type(e).__name__)
        return []
    if len(cache) >= MAX_CACHE:
        cache.clear()
    cache[key] = (now, found)
    return found
