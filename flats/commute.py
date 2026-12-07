"""Two-office commute search: driving times from TomTom with typical Wednesday traffic.

TTT (time to travel) per person = average of login (to the office, departing 09:00 and 10:00) and
logout (back, departing 16:30 and 17:30): 4 route calls per person per flat, each cached 30 days in
flat_routes under rounded coordinates, so flats in one society share them."""
from __future__ import annotations

import asyncio
import math
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlencode

from core.logger import get_logger
from flats import nearby, store
from flats.models import Listing, _is_num, km

log = get_logger("flats")
ROUTE_URL = "https://api.tomtom.com/routing/1/calculateRoute/{a}:{b}/json"
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
SLOTS = {"wed0900": (9, 0), "wed1000": (10, 0), "wed1630": (16, 30), "wed1730": (17, 30)}
LOGIN, LOGOUT = ("wed0900", "wed1000"), ("wed1630", "wed1730")
ROUND_DEG = 0.002
CONCURRENCY = 4
MIN_INTERVAL = 0.25  # at most 4 requests a second: free TomTom keys refuse bursts over ~5 QPS
RETRY_429_SECONDS = 2
ELLIPSE_SLACK_KM = 8
CANDIDATES = 12


def next_wednesday(now: datetime) -> date:
    """The Wednesday whose every slot is still ahead (TomTom predicts a future departure from history)."""
    now = now.astimezone(IST)
    days = (2 - now.weekday()) % 7
    if days == 0 and (now.hour, now.minute) >= SLOTS["wed0900"]:
        days = 7
    return (now + timedelta(days=days)).date()


def depart_at(day: date, slot: str) -> str:
    return datetime(day.year, day.month, day.day, *SLOTS[slot], tzinfo=IST).isoformat()


def point(p) -> str:
    return f"{round(p[0] / ROUND_DEG) * ROUND_DEG:.3f},{round(p[1] / ROUND_DEG) * ROUND_DEG:.3f}"


class Router:
    """Route calls for one search: cache first, at most `budget` real calls, 4 at a time;
    paced to 4 a second; a second 429 in a row or a refused key stops it for the rest of the search."""

    def __init__(self, http, key: str, mode: str, budget: int, day: date):
        self.http, self.key, self.mode, self.budget, self.day = http, key, mode, budget, day
        self.sem = asyncio.Semaphore(CONCURRENCY)
        self.memo: dict[str, asyncio.Task] = {}
        self.calls = 0
        self.next_at = 0.0  # monotonic time the next request may start
        self.stopped: str | None = None  # "budget" | "429" | "key"

    async def seconds(self, a, b, slot: str) -> float | None:
        a, b = point(a), point(b)
        k = f"{a}|{b}|{slot}|{self.mode}"
        if k not in self.memo:
            self.memo[k] = asyncio.create_task(self._fetch(k, a, b, slot))
        return await self.memo[k]

    async def _pace(self) -> None:
        now = monotonic()
        wait, self.next_at = self.next_at - now, max(now, self.next_at) + MIN_INTERVAL
        if wait > 0:
            await self.http.sleep(wait)

    async def _fetch(self, k: str, a: str, b: str, slot: str) -> float | None:
        if (hit := store.cache_get("flat_routes", k)) is not None:
            return hit
        async with self.sem:
            if self.stopped:
                return None
            if self.calls >= self.budget:
                self.stopped = "budget"
                return None
            self.calls += 1
            url = ROUTE_URL.format(a=a, b=b) + "?" + urlencode(
                {"key": self.key, "departAt": depart_at(self.day, slot), "traffic": "true",
                 "travelMode": self.mode, "routeType": "fastest"})
            try:
                for attempt in (0, 1):
                    await self._pace()
                    async with self.http.session.get(url) as r:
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
                    log.warning("flats: TomTom answered %s", status)
                    return None
                secs = data["routes"][0]["summary"]["travelTimeInSeconds"]
            except Exception as e:  # never log str(e): it can carry the URL, and the URL carries the key
                log.warning("flats: TomTom route failed: %s from %s", type(e).__name__, url.split("?")[0])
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


def summary(labels: list[str], times: list[tuple[float, float]]) -> dict:
    people = [{"label": lb, "login_min": round(li), "logout_min": round(lo), "ttt_min": round((li + lo) / 2)}
              for lb, (li, lo) in zip(labels, times)]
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


async def route_all(router: Router, listings: list[Listing], offices: list[dict], c: dict,
                    errors: dict) -> list[Listing]:
    """Set .commute on every listing that could be routed; return those within the limits."""
    pts = [(o["lat"], o["lon"]) for o in offices]
    labels = [o["label"] for o in offices]

    async def one(l: Listing) -> bool:
        times = await asyncio.gather(*(person(router, (l.lat, l.lon), o) for o in pts))
        if None in times:
            return False
        l.commute = summary(labels, times)
        return True

    routed = await asyncio.gather(*(one(l) for l in listings))
    skipped = routed.count(False)
    if skipped:
        why = {"budget": f"route limit of {router.budget} requests reached",
               "429": "TomTom refused more requests (daily limit?)",
               "key": "TomTom refused the key; check it in Settings"}.get(router.stopped, "routes could not be found")
        errors["commute"] = f"{why}: {skipped} flats left out"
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
