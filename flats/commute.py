"""Two-office commute search: driving times from Google Routes with typical Wednesday traffic.

TTT (time to travel) per person = average of login (to the office, departing 09:30) and
logout (back, departing 16:30): 2 route calls per person per flat, each cached 7 days in
flat_routes under rounded coordinates, so flats in one society share them. The areas to search are
found by routing a grid of points to both offices (candidate_areas)."""
from __future__ import annotations

import re
import asyncio
import math
from datetime import date, datetime, timedelta, timezone
from time import monotonic

from core.config import config
from core.logger import get_logger
from flats import store, usage
from flats.models import Listing, _is_num, km

log = get_logger("flats")
GOOGLE_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
GOOGLE_MODES = {"car": "DRIVE", "motorcycle": "TWO_WHEELER"}
NAMES = {"google": "Google"}  # by_provider keys; the page reads by_provider as an object
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
SLOTS = {"wed0930": (9, 30), "wed1630": (16, 30)}
LOGIN, LOGOUT = ("wed0930",), ("wed1630",)
ROUND_DEG = 0.002
CONCURRENCY = 4
MIN_INTERVAL = 0.1  # at most 10 a second
RETRY_429_SECONDS = 2
ROUTE_MAX_AGE = 7 * 86400  # traffic changes: an older route is a miss and is fetched again
REACH_KMH = 40  # max travel minutes x this = the straight-line reach around each office
COARSE_KM, FINE_KM = 3, 1  # grid steps: the first pass, then around the best points
COARSE_MAX = 30  # named points routed in the first pass, most balanced by straight line first
REFINE = 4  # best coarse points refined with the fine grid
CANDIDATES = 12
LOCALITY_KM = 1.5  # a grid point needs a known locality this close
GEOCODE_MAX = 40  # reverse lookups per search
AREA_ROUTE_CAP = 40  # routes per search for finding localities (config flats_area_route_cap)
GEOCODE_URL = "https://geocode.googleapis.com/v4/geocode/location/"
LOCALITY_TYPES = {"sublocality", "sublocality_level_1", "sublocality_level_2", "neighborhood", "locality"}


def next_wednesday(now: datetime) -> date:
    """The Wednesday whose every slot is still ahead (Google predicts a future departure from history)."""
    now = now.astimezone(IST)
    days = (2 - now.weekday()) % 7
    if days == 0 and (now.hour, now.minute) >= SLOTS["wed0930"]:
        days = 7
    return (now + timedelta(days=days)).date()


def depart_at(day: date, slot: str) -> str:
    return datetime(day.year, day.month, day.day, *SLOTS[slot], tzinfo=IST).isoformat()


def point(p) -> str:
    return f"{round(p[0] / ROUND_DEG) * ROUND_DEG:.3f},{round(p[1] / ROUND_DEG) * ROUND_DEG:.3f}"


def route_keys() -> dict[str, str]:
    """{provider: key} for every provider with a key in Settings."""
    keys = {"google": config.get("google_routes_api_key")}
    return {p: str(k).strip() for p, k in keys.items() if str(k or "").strip()}


def google_seconds(data) -> float | None:
    """Google's `routes[0].duration` is a string like "1234s"."""
    try:
        d = data["routes"][0]["duration"]
        return float(d[:-1]) if isinstance(d, str) and d.endswith("s") else None
    except (KeyError, IndexError, TypeError, ValueError):
        return None


class Router:
    """Route calls to one provider ("google") for one search: cache first, at most `budget` real
    calls (`spent` is shared between the providers of a search), 4 at a time, paced 10/s;
    a second 429 in a row or a refused key stops it for the rest of the search."""

    def __init__(self, http, key: str, mode: str, budget: int, day: date, provider: str = "google",
                 spent: list[int] | None = None):
        self.http, self.key, self.mode, self.budget, self.day = http, key, mode, budget, day
        self.provider, self.spent = provider, spent if spent is not None else [0]
        self.sem = asyncio.Semaphore(CONCURRENCY)
        self.memo: dict[str, asyncio.Task] = {}
        self.next_at = 0.0  # monotonic time the next request may start
        self.stopped: str | None = None  # "budget" | "daily" | "monthly" | "stopped" | "429" | "key"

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
        wait, self.next_at = self.next_at - now, max(now, self.next_at) + MIN_INTERVAL
        if wait > 0:
            await self.http.sleep(wait)

    def _request(self, a: str, b: str, slot: str):
        """(url, aiohttp request context); the key goes in a header, never the URL."""
        loc = [{"location": {"latLng": {"latitude": float(p.split(",")[0]), "longitude": float(p.split(",")[1])}}}
               for p in (a, b)]
        body = {"origin": loc[0], "destination": loc[1], "travelMode": GOOGLE_MODES[self.mode],
                "routingPreference": "TRAFFIC_AWARE_OPTIMAL", "departureTime": depart_at(self.day, slot)}
        return GOOGLE_URL, self.http.session.post(GOOGLE_URL, json=body, headers={
            "X-Goog-Api-Key": self.key, "X-Goog-FieldMask": "routes.duration"})

    async def _fetch(self, k: str, a: str, b: str, slot: str) -> float | None:
        if (hit := store.cache_get("flat_routes", k, max_age=ROUTE_MAX_AGE)) is not None:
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
                    # stop switch, monthly spend limit or daily cap, over every search; checked after the wait and
                    # with no await before usage.add, so nothing can fill the cap in between
                    if why := usage.refused("routes"):
                        self.stopped = why
                        if not attempt:
                            self.spent[0] -= 1  # nothing was sent, so no budget spent
                        return None
                    usage.add("routes")  # every billed request, a retry after 429 included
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
                secs = google_seconds(data)
            except Exception as e:  # never log str(e) or a request: the headers carry the key
                log.warning("flats: %s route failed: %s from %s", NAMES[self.provider], type(e).__name__, url)
                return None
        if isinstance(secs, bool) or not isinstance(secs, (int, float)) or not secs >= 0:
            return None
        store.cache_put("flat_routes", {k: secs})
        return secs


async def person(router: Router, flat, office) -> tuple[float, float] | None:
    """(login, logout) minutes, or None when either route is missing."""
    t = await asyncio.gather(router.seconds(flat, office, LOGIN[0]), router.seconds(office, flat, LOGOUT[0]))
    if None in t:
        return None
    return t[0] / 60, t[1] / 60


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
    why = list(dict.fromkeys(why_stopped(r) for r in routers if r.stopped))  # one line per reason, in provider order
    if skipped:
        errors["commute"] = f"{'; '.join(why) or 'routes could not be found'}: {skipped} flats left out"
    return [l for l, ok in zip(listings, routed) if ok
            and all(p["ttt_min"] <= c["max_ttt_min"] for p in l.commute["people"])
            and l.commute["gap_min"] <= c["max_gap_min"]]


def why_stopped(r: Router) -> str:
    return (f"route limit of {r.budget} requests reached" if r.stopped == "budget"
            else "daily route limit reached (Flat finder settings)" if r.stopped == "daily"
            else "monthly Google spend limit reached (Flat finder settings)" if r.stopped == "monthly"
            else "Google requests are switched off (Flat finder settings)" if r.stopped == "stopped"
            else f"{NAMES[r.provider]} refused more requests (daily limit?)" if r.stopped == "429"
            else f"{NAMES[r.provider]} refused the key; check it in Settings")


def score(t1: float, t2: float) -> float:
    """Lower is better: the longer commute, plus half the gap, so 30/32 beats 15/55."""
    return max(t1, t2) + 0.5 * abs(t1 - t2)


def grid(center, half_km: float, step_km: float) -> list[tuple[float, float]]:
    n = int(half_km // step_km)
    dlat, dlon = step_km / 111.0, step_km / (111.0 * math.cos(math.radians(center[0])))
    return [(round(center[0] + i * dlat, 5), round(center[1] + j * dlon, 5))
            for i in range(-n, n + 1) for j in range(-n, n + 1)]


_GENERIC = re.compile(r"^\d+(st|nd|rd|th)?\s+(stage|phase|block|sector|main|cross)$", re.I)


def name_ok(n: str) -> bool:
    """A name the sites can know: Latin letters only (no Kannada script) and not a bare "2nd Stage"."""
    return bool(n) and n.isascii() and not _GENERIC.match(n.strip())


class Namer:
    """name(p): a known locality within LOCALITY_KM of p, else None (cached 30 days in flat_places, "" = none).
    Google's reverse geocode, counted as "geocode" in flat_google_usage under its own cap. At most GEOCODE_MAX
    requests per search; a point that cannot be named (cap, error, non-200) is None (dropped) and not cached.
    A 401/403 sets `denied` and stops every later lookup. limit lowers GEOCODE_MAX (a non-admin's allowance)."""

    def __init__(self, http, key: str, limit: int = GEOCODE_MAX):
        self.http, self.key, self.n, self.denied = http, key, 0, False
        self.limit = max(0, min(limit, GEOCODE_MAX))

    async def __call__(self, p) -> str | None:
        k = "rev|" + point(p)
        if (hit := store.cache_get("flat_places", k)) is not None:
            return hit if name_ok(hit) else None
        if not self.key or self.denied or self.n >= self.limit or usage.refused("geocode"):
            return None
        self.n += 1
        usage.add("geocode")
        try:  # the key goes in a header, never the URL; never log str(e)
            async with self.http.session.get(f"{GEOCODE_URL}{p[0]:.6f},{p[1]:.6f}", params={"languageCode": "en"}, headers={
                    "X-Goog-Api-Key": self.key,
                    "X-Goog-FieldMask": "results.types,results.location,results.addressComponents"}) as r:
                if r.status in (401, 403):
                    self.denied = True
                if r.status != 200:
                    log.warning("flats: Google geocode answered %s", r.status)
                    return None
                data = await r.json(content_type=None)
        except Exception as e:
            log.warning("flats: Google geocode failed: %s", type(e).__name__)
            return None
        name = ""
        for res in (data.get("results") if isinstance(data, dict) else None) or []:
            loc = res.get("location") if isinstance(res, dict) else None
            if not (isinstance(loc, dict) and _is_num(loc.get("latitude")) and _is_num(loc.get("longitude"))
                    and LOCALITY_TYPES & set(res.get("types") or [])
                    and km(p, (loc["latitude"], loc["longitude"])) <= LOCALITY_KM):
                continue
            name = next((c["longText"] for c in res.get("addressComponents") or [] if isinstance(c, dict)
                         and isinstance(c.get("longText"), str) and name_ok(c["longText"])
                         and LOCALITY_TYPES & set(c.get("types") or [])), "")
            if name:
                break
        if not name_ok(name):
            name = ""
        store.cache_put("flat_places", {k: name})
        return name or None


async def candidate_areas(o1, o2, max_min: float, router: Router, name_of) -> list[list]:
    """[[name, lat, lon, t1, t2], ...]: up to CANDIDATES localities with the best score() of login-slot drive
    minutes to each office. A 3 km grid over what both offices reach (max_min x 40 km/h, straight line), points
    with no locality (name_of(p) -> str | None) dropped, then a 1 km grid around the best REFINE."""
    reach = max_min * REACH_KMH / 60
    named: dict[tuple, str] = {}
    timed: dict[tuple, tuple[float, float]] = {}

    async def route(points) -> None:
        async def one(p):
            t = await asyncio.gather(*(router.seconds(p, o, LOGIN[0]) for o in (o1, o2)))
            if None not in t:
                timed[p] = (t[0] / 60, t[1] / 60)
        await asyncio.gather(*(one(p) for p in points if p not in timed))

    async def keep(points, limit: int) -> list:
        out = []
        for p in points:  # in order, one at a time: each lookup may be a billed Google request
            if len(out) >= limit or router.stopped:  # no routes left: naming more points only costs lookups
                break
            if p not in named:
                named[p] = await name_of(p)
            if named[p]:
                out.append(p)
        return out

    mid = ((o1[0] + o2[0]) / 2, (o1[1] + o2[1]) / 2)
    coarse = [p for p in grid(mid, reach, COARSE_KM) if km(p, o1) <= reach and km(p, o2) <= reach]
    coarse.sort(key=lambda p: score(km(p, o1), km(p, o2)))
    await route(await keep(coarse, COARSE_MAX))
    best = sorted(timed, key=lambda p: score(*timed[p]))[:REFINE]
    for c in best:
        if router.stopped:
            break
        await route(await keep(grid(c, FINE_KM, FINE_KM), 9))
    seen, out = set(), []
    for p in sorted(timed, key=lambda p: score(*timed[p])):
        if named[p].casefold() not in seen and len(out) < CANDIDATES:
            seen.add(named[p].casefold())
            out.append([named[p], p[0], p[1], round(timed[p][0]), round(timed[p][1])])
    return out
