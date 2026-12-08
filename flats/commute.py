"""Two-office commute search: driving times from TomTom and/or Google Routes with typical
Wednesday traffic (each provider whose key is set; the longer time is the one filtered and sorted on).

TTT (time to travel) per person = average of login (to the office, departing 09:00 and 10:00) and
logout (back, departing 16:30 and 17:30): 4 route calls per person per flat per provider, each cached 30 days in
flat_routes under rounded coordinates, so flats in one society share them."""
from __future__ import annotations

import asyncio
import math
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlencode

from core.config import config
from core.logger import get_logger
from flats import nearby, store
from flats.models import Listing, _is_num, km

log = get_logger("flats")
ROUTE_URL = "https://api.tomtom.com/routing/1/calculateRoute/{a}:{b}/json"
GOOGLE_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
GOOGLE_MODES = {"car": "DRIVE", "motorcycle": "TWO_WHEELER"}
NAMES = {"tomtom": "TomTom", "google": "Google"}
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
SLOTS = {"wed0900": (9, 0), "wed1000": (10, 0), "wed1630": (16, 30), "wed1730": (17, 30)}
LOGIN, LOGOUT = ("wed0900", "wed1000"), ("wed1630", "wed1730")
ROUND_DEG = 0.002
CONCURRENCY = 4
MIN_INTERVAL = 0.25  # at most 4 requests a second: free TomTom keys refuse bursts over ~5 QPS
GOOGLE_MIN_INTERVAL = 0.1  # at most 10 a second
RETRY_429_SECONDS = 2
ELLIPSE_SLACK_KM = 8
CANDIDATES = 12


def next_wednesday(now: datetime) -> date:
    """The Wednesday whose every slot is still ahead (TomTom and Google predict a future departure from history)."""
    now = now.astimezone(IST)
    days = (2 - now.weekday()) % 7
    if days == 0 and (now.hour, now.minute) >= SLOTS["wed0900"]:
        days = 7
    return (now + timedelta(days=days)).date()


def depart_at(day: date, slot: str) -> str:
    return datetime(day.year, day.month, day.day, *SLOTS[slot], tzinfo=IST).isoformat()


def point(p) -> str:
    return f"{round(p[0] / ROUND_DEG) * ROUND_DEG:.3f},{round(p[1] / ROUND_DEG) * ROUND_DEG:.3f}"


def route_keys() -> dict[str, str]:
    """{provider: key} for every provider with a key in Settings."""
    keys = {"tomtom": config.get("tomtom_api_key"), "google": config.get("google_routes_api_key")}
    return {p: str(k).strip() for p, k in keys.items() if str(k or "").strip()}


def google_seconds(data) -> float | None:
    """Google's `routes[0].duration` is a string like "1234s"."""
    try:
        d = data["routes"][0]["duration"]
        return float(d[:-1]) if isinstance(d, str) and d.endswith("s") else None
    except (KeyError, IndexError, TypeError, ValueError):
        return None


class Router:
    """Route calls to one provider ("tomtom" | "google") for one search: cache first, at most `budget` real
    calls (`spent` is shared between the providers of a search), 4 at a time; paced (TomTom 4/s, Google 10/s);
    a second 429 in a row or a refused key stops it for the rest of the search."""

    def __init__(self, http, key: str, mode: str, budget: int, day: date, provider: str = "tomtom",
                 spent: list[int] | None = None):
        self.http, self.key, self.mode, self.budget, self.day = http, key, mode, budget, day
        self.provider, self.spent = provider, spent if spent is not None else [0]
        self.interval = GOOGLE_MIN_INTERVAL if provider == "google" else MIN_INTERVAL
        self.sem = asyncio.Semaphore(CONCURRENCY)
        self.memo: dict[str, asyncio.Task] = {}
        self.next_at = 0.0  # monotonic time the next request may start
        self.stopped: str | None = None  # "budget" | "429" | "key"

    @property
    def calls(self) -> int:
        return self.spent[0]

    async def seconds(self, a, b, slot: str) -> float | None:
        a, b = point(a), point(b)
        k = f"{self.provider}|{a}|{b}|{slot}|{self.mode}"
        if k not in self.memo:
            self.memo[k] = asyncio.create_task(self._fetch(k, a, b, slot))
        return await self.memo[k]

    async def _pace(self) -> None:
        now = monotonic()
        wait, self.next_at = self.next_at - now, max(now, self.next_at) + self.interval
        if wait > 0:
            await self.http.sleep(wait)

    def _request(self, a: str, b: str, slot: str):
        """(url, aiohttp request context). Google's key goes in a header, TomTom's in the URL."""
        if self.provider == "google":
            loc = [{"location": {"latLng": {"latitude": float(p.split(",")[0]), "longitude": float(p.split(",")[1])}}}
                   for p in (a, b)]
            body = {"origin": loc[0], "destination": loc[1], "travelMode": GOOGLE_MODES[self.mode],
                    "routingPreference": "TRAFFIC_AWARE_OPTIMAL", "departureTime": depart_at(self.day, slot)}
            return GOOGLE_URL, self.http.session.post(GOOGLE_URL, json=body, headers={
                "X-Goog-Api-Key": self.key, "X-Goog-FieldMask": "routes.duration"})
        # ponytail: accepted risk, owner sign-off 2026-12-08. TomTom's Routing API takes the key only as the `key`
        # query parameter (no header form), so it rides in the URL, over HTTPS to TomTom only; failures log only the
        # URL without its query (see _fetch), never the request. Google Routes sends its key in a header.
        url = ROUTE_URL.format(a=a, b=b) + "?" + urlencode(
            {"key": self.key, "departAt": depart_at(self.day, slot), "traffic": "true",
             "travelMode": self.mode, "routeType": "fastest"})
        return url, self.http.session.get(url)

    async def _fetch(self, k: str, a: str, b: str, slot: str) -> float | None:
        if (hit := store.cache_get("flat_routes", k)) is not None:
            return hit
        async with self.sem:
            if self.stopped:
                return None
            if self.spent[0] >= self.budget:
                self.stopped = "budget"
                return None
            self.spent[0] += 1
            url = ""
            try:
                for attempt in (0, 1):
                    await self._pace()
                    url, req = self._request(a, b, slot)
                    async with req as r:
                        status = r.status
                        data = await r.json(content_type=None) if status == 200 else None
                    if status != 429 or attempt or self.stopped:
                        break
                    await self.http.sleep(RETRY_429_SECONDS)  # one short backoff: a burst, not a quota
                if status == 429:
                    self.stopped = "429"
                    return None
                if status in (401, 403):
                    self.stopped = "key"
                    return None
                if status != 200:
                    log.warning("flats: %s answered %s", NAMES[self.provider], status)
                    return None
                secs = google_seconds(data) if self.provider == "google" else \
                    data["routes"][0]["summary"]["travelTimeInSeconds"]
            except Exception as e:  # never log str(e) or a request: the URL or the headers carry the key
                log.warning("flats: %s route failed: %s from %s", NAMES[self.provider], type(e).__name__,
                            url.split("?")[0])
                return None
        if isinstance(secs, bool) or not isinstance(secs, (int, float)) or not secs >= 0:
            return None
        store.cache_put("flat_routes", {k: secs})
        return secs


async def person(router: Router, flat, office) -> tuple[float, float] | None:
    """(login, logout) minutes, or None when any of the four routes is missing."""
    t = await asyncio.gather(*(router.seconds(flat, office, s) for s in LOGIN),
                             *(router.seconds(office, flat, s) for s in LOGOUT))
    if None in t:
        return None
    return (t[0] + t[1]) / 120, (t[2] + t[3]) / 120


def _minutes(li: float, lo: float) -> dict:
    return {"login_min": round(li), "logout_min": round(lo), "ttt_min": round((li + lo) / 2)}


def summary(labels: list[str], times: list[dict]) -> dict:
    """times: per person {provider: (login, logout) minutes | None}. The top-level minutes are the provider
    with the longer commute (the cautious side); by_provider shows each, null when it had no answer."""
    people = []
    for lb, t in zip(labels, times):
        li, lo = max((v for v in t.values() if v), key=sum)
        people.append({"label": lb, **_minutes(li, lo),
                       "by_provider": {p: _minutes(*t[p]) if t.get(p) else None for p in NAMES}})
    ttt = [p["ttt_min"] for p in people]
    return {"people": people, "gap_min": abs(ttt[0] - ttt[1]), "worst_min": max(ttt)}


def prefilter(listings: list[Listing], o1, o2, max_ttt: float, max_gap: float) -> list[Listing]:
    """Drop flats no drive could fit (straight line over max_ttt * 0.45 km) or clearly lopsided (distance
    gap over half the longer leg and over what max_gap minutes could cover, so close offices keep their flats);
    the rest most balanced first, so a budget running out cuts the least likely ones."""
    keep = []
    for l in listings:
        if l.lat is None or l.lon is None:
            continue
        d1, d2 = km((l.lat, l.lon), o1), km((l.lat, l.lon), o2)
        if max(d1, d2) <= max_ttt * 0.45 and abs(d1 - d2) <= max(max(d1, d2) / 2, max_gap * 0.45):
            keep.append((abs(d1 - d2), l))
    return [l for _, l in sorted(keep, key=lambda t: t[0])]


async def route_all(routers: list[Router], listings: list[Listing], offices: list[dict], c: dict,
                    errors: dict) -> list[Listing]:
    """Set .commute on every listing that could be routed by at least one provider for both people;
    return those within the limits."""
    pts = [(o["lat"], o["lon"]) for o in offices]
    labels = [o["label"] for o in offices]

    async def times_for(o, flat) -> dict:
        got = await asyncio.gather(*(person(r, flat, o) for r in routers))
        return {r.provider: t for r, t in zip(routers, got)}

    async def one(l: Listing) -> bool:
        times = await asyncio.gather(*(times_for(o, (l.lat, l.lon)) for o in pts))
        if any(not any(t.values()) for t in times):
            return False
        l.commute = summary(labels, times)
        return True

    routed = await asyncio.gather(*(one(l) for l in listings))
    skipped = routed.count(False)
    why = list(dict.fromkeys(  # one line per reason, in provider order
        f"route limit of {r.budget} requests reached" if r.stopped == "budget"
        else f"{NAMES[r.provider]} refused more requests (daily limit?)" if r.stopped == "429"
        else f"{NAMES[r.provider]} refused the key; check it in Settings" for r in routers if r.stopped))
    if skipped:
        errors["commute"] = f"{'; '.join(why) or 'routes could not be found'}: {skipped} flats left out"
    elif why:
        errors["commute"] = f"{'; '.join(why)}: some times are from one provider only"
    return [l for l, ok in zip(listings, routed) if ok
            and all(p["ttt_min"] <= c["max_ttt_min"] for p in l.commute["people"])
            and l.commute["gap_min"] <= c["max_gap_min"]]


def pick_places(places: list[list], o1, o2, n: int = CANDIDATES) -> list[list]:
    """Localities inside the ellipse d(o1) + d(o2) <= d(o1, o2) + 8 km, the n most balanced."""
    limit = km(o1, o2) + ELLIPSE_SLACK_KM
    seen, out = set(), []
    for name, lat, lon in sorted(places, key=lambda p: abs(km(p[1:], o1) - km(p[1:], o2))):
        if km((lat, lon), o1) + km((lat, lon), o2) <= limit and name.lower() not in seen:
            seen.add(name.lower())
            out.append([name, lat, lon])
    return out[:n]


async def candidate_areas(http, o1, o2) -> list[list]:
    """[[name, lat, lon], ...] of OSM suburbs/neighbourhoods between the offices (place list cached 30 days)."""
    k = f"{o1[0]:.2f},{o1[1]:.2f}|{o2[0]:.2f},{o2[1]:.2f}"
    places = store.cache_get("flat_places", k)
    if places is None:
        half = (km(o1, o2) + ELLIPSE_SLACK_KM) / 2
        mid = ((o1[0] + o2[0]) / 2, (o1[1] + o2[1]) / 2)
        dlat, dlon = half / 111.0, half / (111.0 * math.cos(math.radians(mid[0])))
        data = await nearby.overpass(http, '[out:json][timeout:60];node["place"~"^(suburb|neighbourhood|quarter)$"]'
                                           f"({mid[0] - dlat},{mid[1] - dlon},{mid[0] + dlat},{mid[1] + dlon});out;")
        places = [[e["tags"]["name"], e["lat"], e["lon"]] for e in data.get("elements") or []
                  if isinstance(e, dict) and isinstance(e.get("tags"), dict) and isinstance(e["tags"].get("name"), str)
                  and _is_num(e.get("lat")) and _is_num(e.get("lon"))]
        store.cache_put("flat_places", {k: places})
    return pick_places(places, o1, o2)
