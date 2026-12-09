"""Type-ahead for the flat finder's area and office boxes: Photon (photon.komoot.io, OpenStreetMap, built for
search-as-you-type; Nominatim's policy forbids that), India only. Answers are cached a day in memory; any
failure is an empty list, so the box stays a plain text box. When Photon fails (the Mac Mini cannot reach it),
Geoapify autocomplete answers instead (config geoapify_api_key; empty = no fallback) and Photon is skipped for
10 minutes. Geoapify's key travels in the URL, so neither URL nor exception text is ever logged."""
from __future__ import annotations

import json
import time
from urllib.parse import urlencode

import aiohttp

from core.config import config
from core.logger import get_logger

log = get_logger("flats")
URL = "https://photon.komoot.io/api/"
GEOAPIFY_URL = "https://api.geoapify.com/v1/geocode/autocomplete"
GEOAPIFY_AREA_KINDS = {"suburb", "district", "city", "locality", "town", "village", "neighbourhood", "quarter"}
PHOTON_SKIP_SECONDS = 600
PHOTON_HEADERS = {"User-Agent": "flat-finder (personal)"}
photon_skip_until = 0.0  # after a Photon failure, go straight to Geoapify until then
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


def pick_geoapify(features: list, kind: str) -> list[dict]:
    """Geoapify autocomplete features -> the same [{value, label}] as pick; the label is formatted's first 3 parts."""
    out, seen = [], set()
    for f in features:
        p = f.get("properties") or {}
        if kind == "area" and p.get("result_type") not in GEOAPIFY_AREA_KINDS:
            continue
        parts = [x.strip() for x in (p.get("formatted") or "").split(",") if x.strip()]
        label = ", ".join(dict.fromkeys(parts[:3]))
        value = label if kind == "place" else (p.get("name") or (parts[0] if parts else ""))
        if not value or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append({"value": value, "label": label})
    return out[:6]


async def _get_json(s, url: str, headers: dict | None = None):
    async with s.get(url, headers=headers) as r:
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
                    found = pick((await _get_json(s, url, PHOTON_HEADERS)).get("features", []), kind)
                except Exception as e:
                    log.info("flats: suggest Photon failed (%s), using Geoapify for %d min", type(e).__name__, PHOTON_SKIP_SECONDS // 60)
                    photon_skip_until = now + PHOTON_SKIP_SECONDS
            if found is None:
                if not (api_key := (config.get("geoapify_api_key") or "").strip()):
                    return []  # no fallback configured; not cached
                url = GEOAPIFY_URL + "?" + urlencode({"text": f"{q}, {city}" if city else q, "filter": "countrycode:in",
                                                      "limit": 8, "lang": "en", "apiKey": api_key})
                found = pick_geoapify((await _get_json(s, url)).get("features", []), kind)
    except Exception as e:  # never let a hint box break the form; the type only (a URL may carry the key)
        log.info("flats: suggest failed: %s", type(e).__name__)
        return []
    if len(cache) >= MAX_CACHE:
        cache.clear()
    cache[key] = (now, found)
    return found
