"""Scrape -> place in an area -> classify society -> filter -> merge duplicates across sites."""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
from datetime import datetime
from urllib.parse import quote, urlencode

import aiohttp

from core.config import config
from core.logger import get_logger
from flats import alerts, blocks, browser, commute, nearby, photos, society, store, usage
from flats.models import Listing, Query, _is_num, in_india, km
from flats import sources
from flats.sources import Blocked, Http, NoAreaPage, PageLimit, acres99, housing, magicbricks, nobroker, squareyards

log = get_logger("flats")
SOURCES = {"magicbricks": magicbricks, "nobroker": nobroker, "squareyards": squareyards,
           "acres99": acres99, "housing": housing}  # the last two only with flats_browser


async def geocode(http: Http, area: str, city: str) -> tuple[float, float] | None:
    key = f"{area}, {city}".lower()
    if (hit := store.geocode_get(key)) is not None:
        return tuple(hit) if hit else None
    # OpenStreetMap Nominatim: free, 1 request/s, wants a descriptive User-Agent.
    url = "https://nominatim.openstreetmap.org/search?" + urlencode(
        {"q": f"{area}, {city}, India", "format": "json", "limit": 1, "countrycodes": "in"})
    wait = sources.nominatim_wait()  # 1 request/s, shared with sources.area_names
    body = await http.get(url, delay=(wait, wait),
                          headers={"User-Agent": "flat-finder (personal)"})
    res = json.loads(body)
    center = (float(res[0]["lat"]), float(res[0]["lon"])) if res else None
    store.geocode_put(key, center)
    return center


FALLBACK_NEAR_KM = 60  # a fallback hit farther from the city centre than this is a state or country, not a place
FALLBACK_CENTRE_KM = 0.5  # and one this close to the centre is the city itself


async def geocode_office(http: Http, address: str, city: str) -> tuple[tuple[float, float], str, bool] | None:
    """(position, the text that found it, whether that was the address as typed) for an office address, else with
    its leading parts dropped one at a time ("Mahogany, Manayata Tech Park, Nagavara" -> "Manayata Tech Park,
    Nagavara" -> "Nagavara"), else its last part, else that last part with trailing words cut one at a time down to
    two ("Bagmane Constellation Service Road" -> "Bagmane Constellation Service" -> "Bagmane Constellation"):
    OpenStreetMap often lacks the building but has the park or the area, which is close enough for a commute. A fallback hit must lie within FALLBACK_NEAR_KM of the city's own
    position but not within FALLBACK_CENTRE_KM of it: that rules out the city itself and a state or country (far
    away) whatever they are called. A neighbouring name that is a real place ("New Delhi" for Delhi, "Navi
    Mumbai") passes, as it is a usable position; a tiny state or UT that lies within 60 km can too. At most 6 tries, each cached."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    tries = [", ".join(parts[i:]) for i in range(min(len(parts), 3))]
    if len(parts) > 3:
        tries.append(parts[-1])
    words = parts[-1].split() if parts else []
    tries = (tries + [" ".join(words[:k]) for k in range(len(words) - 1, 1, -1)])[:6]
    centre = None
    for n, text in enumerate(tries):
        hit = await geocode(http, text, city)
        if hit is None or not in_india(*hit):
            continue
        if n:
            centre = centre or await geocode(http, city, "India")
            if centre is None or not FALLBACK_CENTRE_KM < km(hit, centre) <= FALLBACK_NEAR_KM:
                continue
        return hit, text, n == 0
    return None


PLACE_URL = "https://places.googleapis.com/v1/places/"
ADDRESS_URL = "https://geocode.googleapis.com/v4/geocode/address/"
COARSE = {"country", "administrative_area_level_1", "administrative_area_level_2", "administrative_area_level_3",
          "locality", "political", "postal_code"}  # Google fell back to the city or state, not the office


def _latlon(loc) -> tuple[float, float] | None:
    if isinstance(loc, dict) and _is_num(loc.get("latitude")) and _is_num(loc.get("longitude")) \
            and in_india(loc["latitude"], loc["longitude"]):
        return loc["latitude"], loc["longitude"]
    return None


async def google_office(http: Http, office: dict, city: str, now: float | None = None) -> tuple[float, float] | None:
    """An office's position from Google: Place Details (field `location` only, usage "places") for the place_id the
    office box's suggestion carried, else the Geocoding API (usage "geocode") for the typed address. Positions are
    cached in flat_places under `pid|<id>` / `addr|<city>|<address>` for at most 30 days (Google's terms; place ids
    themselves may be kept), a miss as []. None when there is no key, Google is capped or stopped, the request fails,
    or nothing finer than a city was found: the caller then falls back to OpenStreetMap (geocode_office). A place_id
    that gives nothing is retried once as the typed address (Geocoding) first. The key goes only in the
    X-Goog-Api-Key header; failures log only the error type."""
    pid = office.get("place_id") or ""
    if pid and (hit := await _google_office(http, office, city, pid, now)) is not None:
        return hit
    return await _google_office(http, office, city, "", now)


async def _google_office(http: Http, office: dict, city: str, pid: str, now: float | None) -> tuple[float, float] | None:
    key = commute.route_keys().get("google")
    ck =f"pid|{pid}" if pid else f"addr|{city.casefold()}|{office['address'].casefold()}"
    if (hit := store.cache_get("flat_places", ck, now)) is not None:
        return tuple(hit) if hit else None
    api = "places" if pid else "geocode"
    if not key or usage.refused(api, now):
        return None
    usage.add(api, now=now)
    if pid:
        url, mask = PLACE_URL + pid, "location"
    else:
        text = office["address"] if city.casefold() in office["address"].casefold() else f"{office['address']}, {city}"
        url, mask = ADDRESS_URL + quote(text, safe="") + "?regionCode=in", "results.location,results.types"
    try:
        async with http.session.get(url, headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": mask}) as r:
            if r.status != 200:
                log.warning("flats: Google office lookup answered %s", r.status)
                return None
            data = await r.json(content_type=None)
    except Exception as e:
        log.warning("flats: Google office lookup failed: %s", type(e).__name__)
        return None
    if not isinstance(data, dict):
        return None
    if pid:
        hit = _latlon(data.get("location"))
    else:
        hit = next((p for res in data.get("results") or [] if isinstance(res, dict)
                    and not set(res.get("types") or []) <= COARSE and (p := _latlon(res.get("location")))), None)
    store.cache_put("flat_places", {ck: list(hit) if hit else []}, now)
    return hit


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


def offer(l: Listing) -> dict:
    # id and site_ref let a twin's contact be revealed; flats_api strips site_ref before a page sees it
    return {"source": l.source, "id": l.id, "url": l.url, "price": l.price, "posted_by": l.posted_by,
            "posted_on": l.posted_at, "site_ref": l.site_ref}


def sort_offers(offers: list[dict]) -> list[dict]:
    """Cheapest first, unknown price last."""
    return sorted(offers, key=lambda o: (o["price"] is None, o["price"] or 0))


def merge_duplicates(listings: list[Listing]) -> list[Listing]:
    """The same flat is often posted on several sites. Same society + BHK + floor, price
    within 3%: keep the most detailed copy, list the others under also_on, give it every copy's
    photos, and every copy's price as an offer (cheapest first, unknown price last)."""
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
            twin.offers.append(offer(l))
            twin.images += l.images
        else:
            kept.append(l)
    for k in kept:
        k.offers = sort_offers([offer(k)] + k.offers)
        prices = [o["price"] for o in k.offers if o["price"] is not None]
        k.price_low, k.price_high = (min(prices), max(prices)) if prices else (None, None)
    return kept


SOCIETY_LOOKUPS = 40  # per search, Nominatim at 1/s


async def locate(http: Http, listings: list[Listing], centers: dict, q: Query) -> None:
    """Fill lat/lon where the site gave none: the society's own spot on the map if Nominatim knows
    it (and it lies in the area), else the area's centre, flagged approx. Runs after store.save,
    so a stand-in position is never stored as if the site had given it."""
    lookups, blocked = 0, False
    for l in listings:
        if l.lat and l.lon:
            l.geo = "listing"
            continue
        center = centers.get(l.area)
        center = center if center and in_india(*center) else None
        where = f"{l.society_name}, {l.locality or l.area}"
        cached = bool(l.society_name) and store.geocode_get(f"{where}, {q.city}".lower()) is not None
        if l.society_name and not blocked and (cached or lookups < SOCIETY_LOOKUPS):  # the cap counts real lookups only
            lookups += not cached
            try:
                hit = await geocode(http, where, q.city)
            except Blocked:  # each blocked lookup costs a long wait: the rest fall back to the area
                log.warning("flats: Nominatim blocked us; society lookups stopped for this search")
                blocked, hit = True, None
            except Exception as e:
                log.warning("flats: society geocode failed: %s", type(e).__name__)
                hit = None
            if hit and in_india(*hit) and (center is None or km(hit, center) <= q.radius_km):
                l.lat, l.lon, l.geo = *hit, "society"
                continue
        if center:
            l.lat, l.lon, l.geo, l.approx = *center, "area", True


def near_enough(l: Listing, need: list[str]) -> bool:
    if l.nearby is None:  # unknown never hides a flat
        l.unverified.append("nearby places")
        return True
    return all(l.nearby[c]["count"] for c in need)


def route_budget() -> int:
    try:
        return max(1, int(config.get("flats_route_budget", 150)))
    except (TypeError, ValueError):
        return 150


def browser_fetcher():
    """One BrowserFetcher per search while flats_browser is on (it launches nothing until a page misses the
    cache), else an empty context. A browser that is not installed means a search without it, not a failed one."""
    if browser.enabled():
        try:
            return browser.BrowserFetcher()
        except browser.BrowserUnavailable as e:
            log.warning("flats: %s; searching without the browser", e)
    return contextlib.nullcontext()


def fetcher_for(source, http, page_browser):
    """A source with BROWSER = True gets the browser when one is configured; everything else gets Http."""
    return page_browser if page_browser is not None and getattr(source, "BROWSER", False) else http


async def run(q: Query, progress=lambda msg: None, user: str = "", route_limit: int | None = None,
              spent: list[int] | None = None, shared: bool = True, geocode_limit: int | None = None,
              geocode_spent: list[int] | None = None, source_status=lambda name, **fields: None) -> dict:
    """source_status(name, **fields): per-site progress for the page (state waiting|fetching|done|failed|skipped,
    area, areas_done, areas_total, listings, error: a short reason, never a URL). user: whose imported pages join the search (each person sees only their own). shared: False for
    anyone but the admin: the search then writes nothing to flat_listings and only reads first_seen. route_limit lowers
    the per-search route budget; spent[0] counts the real route calls made (the caller's daily allowance).
    geocode_limit lowers the per-search reverse lookups the same way; geocode_spent[0] counts the real ones."""
    spent = [0] if spent is None else spent
    geocode_spent = [0] if geocode_spent is None else geocode_spent
    errors: dict[str, str] = {}
    extra: dict = {}
    async with Http() as http, browser_fetcher() as page_browser:
        centers = {}
        for a in q.areas:
            try:
                centers[a] = await geocode(http, a, q.city)
            except Exception as e:  # the map being down still leaves matching by locality name
                log.warning("flats: geocode %s failed: %s", a, e)
                centers[a] = None
            if centers[a] is None:
                errors[f"geocode:{a}"] = "area not found on the map; matched by name only"

        offices = []
        if q.commute:
            for o in q.commute["offices"]:
                try:  # Google first; OpenStreetMap when Google is off, capped, failing or finds only the city
                    g = await google_office(http, o, q.city)
                    got = (g, o["address"], True) if g else await geocode_office(http, o["address"], q.city)
                except Exception as e:
                    log.warning("flats: office geocode failed: %s", type(e).__name__)
                    got = None
                if got is None:
                    errors["commute"] = f"office {o['label']} not found on the map; try the tech park or area name"
                    # no office, no commute: scraping every area would only return nothing
                    return {"query": vars(q), "errors": errors, "listings": [],
                            "counts": {"found": 0, "in_areas": 0, "shown": 0, "by_source": {}}}
                hit, used, exact = got
                if not exact:
                    errors[f"office {o['label']}"] = f"exact address not found; placed at \"{used}\""
                offices.append({"label": o["label"], "lat": hit[0], "lon": hit[1]})
            o1, o2 = [(o["lat"], o["lon"]) for o in offices]
            progress("localities between the offices")
            day = commute.next_wednesday(datetime.now(commute.IST))
            budget = route_budget() if route_limit is None else min(route_budget(), route_limit)
            key = commute.route_keys().get("google")
            cands, area_spent = [], [0]
            if key:
                # no per-search cap for the admin: the daily cap and spend limit (usage.blocked) bound it; a
                # non-admin gets half their allowance here, so at least half is left for routing the flats
                area_cap = math.inf if route_limit is None else route_limit // 2
                area_router = commute.Router(http, key, q.commute["travel_mode"], area_cap, day, "google",
                                             area_spent)
                # no routes to spend: lookups would only cost money for points that are never routed
                namer = commute.Namer(http, key, 0 if area_cap <= 0 else
                                      commute.GEOCODE_MAX if geocode_limit is None else geocode_limit)
                try:
                    cands = await commute.candidate_areas(o1, o2, q.commute["max_ttt_min"], area_router, namer)
                except Exception as e:
                    log.warning("flats: locality search failed: %s", type(e).__name__)
                    errors["commute_areas"] = "locality search failed"
                finally:
                    spent[0] += area_spent[0]  # the caller's daily allowance counts every real call once
                    geocode_spent[0] += namer.n
                if namer.denied:
                    errors["commute_areas"] = ("Google refused the locality lookup: enable the Geocoding API "
                                               "for the Google key in Settings")
                elif area_router.stopped:
                    why = ("half the daily route allowance used on localities (the rest is kept for flats)"
                           if area_router.stopped == "budget"
                           else commute.why_stopped(area_router))
                    errors["commute_areas"] = f"{why}; fewer localities searched"
                if route_limit is not None:
                    budget = max(0, min(budget, route_limit - area_spent[0]))
            mine = {a.casefold() for a in centers}
            for name, lat, lon, *_ in cands:
                if name.casefold() not in mine:  # Google's "Koramangala" is the user's "koramangala"
                    mine.add(name.casefold())
                    centers[name] = (lat, lon)
            if not centers:  # no typed areas and no locality found: there is nowhere to search
                why = errors.pop("commute_areas", None) or ("no localities were found between the offices" if key
                                                            else "no Google key in Settings")
                errors["commute"] = f"{why}; add areas by hand"
            extra = {"commute_areas": [c[0] for c in cands], "offices": offices}
        areas = list(centers)

        async def one_source(name: str) -> list[Listing]:
            got, fetched, failed = [], False, False
            source_status(name, state="waiting", area=None, areas_done=0, areas_total=len(areas), listings=0,
                          error=None)
            if (wait := blocks.wait(f"source:{name}")) is not None:  # refused lately: skipped until retry_after
                errors[name] = f"blocked earlier, skipped; tried again in {wait // 60 + 1} min"
                alerts.add(name, "cooldown", errors[name])
                source_status(name, state="skipped", error=errors[name])
                return got
            fetcher = fetcher_for(SOURCES[name], http, page_browser)
            on_browser = getattr(SOURCES[name], "BROWSER", False)
            for i, a in enumerate(areas):
                if i and hasattr(fetcher, "new_area"):  # a person pauses before the next area (browser.AREA_GAP)
                    fetcher.new_area(name)
                try:
                    progress(f"{name}: {a}")
                    source_status(name, state="fetching", area=a)
                    got += await SOURCES[name].fetch(q, a, centers[a], fetcher)
                    fetched = True
                    source_status(name, areas_done=i + 1, listings=len(got))
                except Blocked as e:
                    errors[name] = f"blocked, stopped for this search: {e}"
                    until = blocks.refused(f"source:{name}", **(
                        {"first": blocks.BROWSER_FIRST, "cap": blocks.BROWSER_MAX} if on_browser else {}))
                    # retry mode already moved to another proxy once before this reached here
                    rotated = getattr(fetcher, "proxies", None) and getattr(fetcher, "mode", "") == "retry"
                    text = (f"{name} blocked by the site, backing off until "  # no URL: paths carry ids
                            f"{datetime.fromtimestamp(until).strftime('%H:%M')}")
                    alerts.add(name, "proxy_exhausted" if rotated else "blocked", text)
                    alerts.notify_blocked(name, text)
                    source_status(name, state="failed", error="blocked by the site")
                    return got
                except PageLimit as e:  # hourly budget spent: no alert, no backoff; what came back is kept
                    errors[name] = str(e)
                    source_status(name, state="skipped", error=errors[name])
                    break
                except NoAreaPage as e:  # the page came back (not blocked) but the guessed URL is no area page
                    if str(e) not in (errors.get(name) or ""):  # one line per message, not one per area
                        errors[name] = "; ".join(filter(None, (errors.get(name), str(e))))
                    fetched = True
                    source_status(name, areas_done=i + 1, error=errors[name])
                except browser.BrowserUnavailable as e:  # no browser here: this source is off, the rest go on
                    errors[name] = str(e)
                    alerts.add(name, "browser_unavailable", str(e))
                    source_status(name, state="failed", error=str(e) if isinstance(e, browser.ScreenLocked)
                                  else "no browser on this machine")
                    return got
                except aiohttp.ClientResponseError as e:
                    if e.status != 404:
                        errors[f"{name}:{a}"] = f"{type(e).__name__}: {e}"
                        log.exception("flats: %s failed on %s", name, a)
                        alerts.add(name, "fetch_failed", f"{a}: {errors[f'{name}:{a}']}")
                        failed = True
                        source_status(name, areas_done=i + 1)
                        continue
                    # The site has no page for this area (small localities from OpenStreetMap often lack one):
                    # that is "nothing there", not a fault. Every area 404ing still ends as empty_result below.
                    log.info("flats: %s has no page for %s", name, a)
                    fetched = True
                    source_status(name, areas_done=i + 1)
                except Exception as e:  # one site breaking must not sink the others
                    log.exception("flats: %s failed on %s", name, a)
                    errors[f"{name}:{a}"] = f"{type(e).__name__}: {e}"
                    alerts.add(name, "fetch_failed", f"{a}: {errors[f'{name}:{a}']}")
                    failed = True
                    source_status(name, areas_done=i + 1)
            else:  # every area tried (a PageLimit break has already said skipped)
                if failed and not fetched:
                    source_status(name, state="failed", area=None, error="every area failed to load")
                elif fetched and not got:
                    errors.setdefault(name, "0 listings found for these areas and filters")
                    source_status(name, state="done", area=None, error=errors[name])
                else:
                    source_status(name, state="done", area=None, error=errors.get(name))
            if fetched:  # only a page that came back proves the site lets the hub in again
                blocks.ok(f"source:{name}")
                alerts.ok(name)
                if not got:
                    alerts.add(name, "empty_result", f"0 listings in {len(areas)} area(s)")
            return got

        batches = await asyncio.gather(*(one_source(s) for s in q.sources))

        own = store.imported_since(q.mode, user) if q.include_imported else []
        raw = {(l.source, l.id): l for b in batches for l in b}  # pages overlap; same id once
        for l in own:  # a scraped copy wins: an import has no site_ref, and a faked one must not stand in for it
            raw.setdefault((l.source, l.id), l)
        for l in raw.values():
            l.also_on, l.offers, l.unverified = [], [], []  # imported rows carry what a previous search set
        placed = [l for l in raw.values() if place(l, centers, q.radius_km)]
        corr = society.corroboration(placed)
        for l in placed:
            society.classify(l, corr)
        # only the admin's searches move the shared first_seen; anyone else's would eat their "new" marks
        first_seen = (store.save(placed, q.mode) if shared
                      else store.first_seen([(l.source, l.id) for l in placed]))
        for l in placed:
            l.first_seen = first_seen.get((l.source, l.id))
        kept = merge_duplicates([l for l in placed if matches(l, q)])
        await locate(http, kept, centers, q)
        if q.commute:  # cheap straight-line cut first: fewer cells to ask Overpass about, fewer routes
            kept = commute.prefilter(kept, *[(o["lat"], o["lon"]) for o in offices],
                                     q.commute["max_ttt_min"], q.commute["max_gap_min"])
        progress("nearby places")
        await nearby.annotate(http, kept, errors)
        if q.nearby_required:
            kept = [l for l in kept if near_enough(l, q.nearby_required)]
        if q.commute and kept:
            progress("commute times")
            flat_spent = [0]  # flats keep their own budget; area finding had its own cap
            routers = [commute.Router(http, key, q.commute["travel_mode"], budget, day, p, flat_spent)
                       for p, key in commute.route_keys().items()]
            try:
                kept = await commute.route_all(routers, kept, offices, q.commute, errors)
            finally:
                spent[0] += flat_spent[0]
        progress("photos")
        await photos.dedupe(kept, lambda u: photos.download(http.session, u))
    if q.commute:
        kept.sort(key=lambda l: (l.commute["worst_min"], -l.society_score, l.price or 0))
    else:
        kept.sort(key=lambda l: (-l.society_score, l.price or 0))
    return {
        **extra,
        "query": vars(q),
        "counts": {"found": len(raw), "in_areas": len(placed), "shown": len(kept),
                   "by_source": {s: sum(l.source == s for l in raw.values()) for s in {l.source for l in raw.values()}}},
        "errors": errors,
        "listings": [l.to_dict() for l in kept],
    }
