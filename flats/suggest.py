"""Type-ahead for the flat finder's area and office boxes. Google Places Autocomplete (New) first, with config
google_routes_api_key (needs Places API (New) on that key's project), at most flats_google_suggest_per_day requests a
day over every user (usage "places", also the monthly limit and the flats_google_enabled stop switch); each Google item
carries its place_id, which the office box sends back so search.google_office can ask Place Details for its location.
When Google is off (no key, capped, stopped) or fails, Photon (photon.komoot.io, OpenStreetMap, built for
search-as-you-type; Nominatim's policy forbids that) answers instead, India only, without place ids; after a Photon
failure it is skipped for 10 minutes so each keystroke is not held up by its timeout. Answers are
cached a day in memory; any failure is an empty list, so the box stays a plain text box. The key travels only in the
X-Goog-Api-Key header, never in a URL; failures log only the exception type, never a body, header or message."""
from __future__ import annotations

import json
import time
from urllib.parse import urlencode

import aiohttp

from core.config import config
from core.logger import get_logger
from flats import usage

log = get_logger("flats")
URL = "https://photon.komoot.io/api/"
GOOGLE_URL = "https://places.googleapis.com/v1/places:autocomplete"
GOOGLE_FIELD_MASK = "suggestions.placePrediction.text.text,suggestions.placePrediction.placeId"
GOOGLE_AREA_TYPES = ["sublocality", "neighborhood", "locality"]
PHOTON_HEADERS = {"User-Agent": "flat-finder (personal)"}
google_cap_logged = ""  # the day the cap was last logged
PHOTON_SKIP_SECONDS = 600  # after a Photon failure (from the Mac Mini it times out on IPv4), skip it this long
photon_skip_until = 0.0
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


def pick_google(suggestions: list, kind: str) -> list[dict]:
    """Places Autocomplete suggestions -> [{value, label, place_id}]: label = text's first 3 comma parts; an area's
    value is the first part, a place's the label. Google already narrowed areas by type."""
    out, seen = [], set()
    for sg in suggestions:
        pp = sg.get("placePrediction") or {}
        text = (pp.get("text") or {}).get("text") or ""
        parts = [x.strip() for x in text.split(",") if x.strip()]
        label = ", ".join(parts[:3])
        if not label or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append({"value": parts[0] if kind == "area" else label, "label": label,
                    "place_id": pp.get("placeId") if isinstance(pp.get("placeId"), str) else ""})
    return out[:6]


async def _get_json(s, url: str, headers: dict | None = None):
    async with s.get(url, headers=headers) as r:
        r.raise_for_status()
        return json.loads(await r.text())


async def _google(s, text: str, kind: str, api_key: str) -> list[dict]:
    body = {"input": text, "includedRegionCodes": ["in"], "languageCode": "en"}
    if kind == "area":
        body["includedPrimaryTypes"] = GOOGLE_AREA_TYPES
    headers = {"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": GOOGLE_FIELD_MASK}
    async with s.post(GOOGLE_URL, json=body, headers=headers) as r:
        r.raise_for_status()
        return pick_google(json.loads(await r.text()).get("suggestions") or [], kind)


def _google_allowed(now: float) -> bool:
    """Count one billed Google request against flats_google_suggest_per_day (local day, every user, kept in app.db).
    False (no request) once the cap is reached, when it is 0, past the monthly spend limit or with Google stopped."""
    global google_cap_logged
    if why := usage.refused("places", now):
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if (why != "daily" or usage.cap("places") > 0) and google_cap_logged != day:
            google_cap_logged = day
            if why == "daily":
                log.info("flats: suggest Google daily cap (%d) reached, Photon only until tomorrow", usage.cap("places"))
            else:
                log.info("flats: suggest Google refused (%s), Photon only", why)
        return False
    usage.add("places", now=now)
    return True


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
            if (api_key := (config.get("google_routes_api_key") or "").strip()) and _google_allowed(now):
                try:
                    found = await _google(s, text, kind, api_key)
                except Exception as e:  # the type only (never a body, header or message)
                    log.info("flats: suggest Google failed (%s), using Photon", type(e).__name__)
            if found is None:
                if now < photon_skip_until:  # Photon just failed: answer at once rather than wait out its timeout
                    return []
                url = URL + "?" + urlencode({"q": text, "limit": 12, "lang": "en", "bbox": INDIA_BBOX})
                try:
                    found = pick((await _get_json(s, url, PHOTON_HEADERS)).get("features", []), kind)
                except Exception:
                    photon_skip_until = now + PHOTON_SKIP_SECONDS
                    raise
    except Exception as e:  # never let a hint box break the form
        log.info("flats: suggest failed: %s", type(e).__name__)
        return []
    if len(cache) >= MAX_CACHE:
        cache.clear()
    cache[key] = (now, found)
    return found
