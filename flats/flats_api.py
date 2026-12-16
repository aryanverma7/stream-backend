"""Flat finder routes. auth.py lets the admin in, and, while flats_open_login is on, the editor and any
other GitHub account (role "flats"); the page and /api/flats/options then open without a session.

A search takes a minute or more (polite delays between pages), so it runs as a job: POST
starts it, GET polls it. A job, and an imported page, belong to the user who made them."""
from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from collections import deque
from datetime import date

from aiohttp import web

from core import auth, db
from core.config import config
from core.logger import get_logger
from flats import alerts, blocks, browser, commute, household, imports, search, store, suggest, usage
from flats.models import AMENITIES, FURNISHING, IMPORTED, NEARBY, SCRAPED, TRAVEL_MODES, Query

log = get_logger("flats")
jobs: dict[str, dict] = {}  # ponytail: in memory, lost on restart; persist if a search must survive one
MAX_JOBS = 20
IMPORT_MAX_BYTES = 15 * 1024 * 1024  # a saved results page is several MB; the app's default cap is 1 MB
started: dict[str, deque] = {}  # username -> start times of their searches in the last hour (in memory)
imported: dict[str, deque] = {}  # username -> times of their imports in the last hour (in memory)
IMPORTS_PER_HOUR = 20
clock = time.monotonic


def _int(key: str, default: int, low: int) -> int:
    try:
        return max(low, int(config.get(key, default)))
    except (TypeError, ValueError):
        return default


def per_hour() -> int:
    return _int("flats_searches_per_hour", 6, 1)


def _wait(times: deque, limit: int) -> int | None:
    now = clock()
    while times and now - times[0] >= 3600:
        times.popleft()
    return math.ceil(times[0] + 3600 - now) if len(times) >= limit else None


def _prune(d: dict[str, deque]) -> None:
    """Forget users with nothing in the last hour, or open login grows these dicts forever."""
    now = clock()
    for k in [k for k, v in d.items() if not v or now - v[-1] >= 3600]:
        del d[k]


def retry_after(username: str) -> int | None:
    """Seconds until this user may start another search, or None if they may now."""
    _prune(started)
    return _wait(started.setdefault(username, deque()), per_hour())


def _routes_key() -> str:
    return f"flats_routes_{date.today().isoformat()}"  # local day; ponytail: one small meta row per day kept


def routes_left_today() -> int:
    """Route requests everyone but the admin may still spend on commute searches today (shared)."""
    return _int("flats_others_routes_per_day", 0, 0) - int(db.meta_get(_routes_key(), "0"))


def _geocodes_key() -> str:
    return f"flats_geocodes_{date.today().isoformat()}"


def geocodes_left_today() -> int:
    """Locality lookups everyone but the admin may still spend on commute searches today (shared)."""
    return _int("flats_others_geocode_per_day", 40, 0) - int(db.meta_get(_geocodes_key(), "0"))


def _spend_routes(n: int, key: str) -> None:
    """key: the day the search started, so one running past midnight is charged to that day."""
    if n:
        db.meta_set(key, str(int(db.meta_get(key, "0")) + n))


def _refused():  # auth.py already refuses these; never act for nobody
    return web.json_response({"error": "Not signed in"}, status=401)


async def options(_):
    return web.json_response({"amenities": AMENITIES, "furnishing": FURNISHING,
                              "scraped": SCRAPED, "imported": IMPORTED,
                              "society": ["strict", "likely", "any"],
                              "tenant": ["family", "bachelor_male", "bachelor_female"],
                              "posted_by": ["owner", "agent"],
                              "nearby": NEARBY, "travel_mode": TRAVEL_MODES,
                              # sources that need the headless browser, listed only when one is set up here
                              "browser": [n for n, m in search.SOURCES.items() if getattr(m, "BROWSER", False)] if browser.usable() else []})


async def me(request):
    s = auth.session_for(request)
    if s is None:
        return _refused()
    return web.json_response({"username": s["username"], "role": s["role"]})


SUGGESTS_PER_MINUTE = 40
suggested: dict[str, deque] = {}  # username -> times of their type-ahead calls in the last minute (in memory)


async def suggest_places(request):
    s = auth.session_for(request)
    if s is None:
        return _refused()
    times = suggested.setdefault(s["username"].lower(), deque())
    now = clock()
    while times and now - times[0] >= 60:
        times.popleft()
    if len(times) >= SUGGESTS_PER_MINUTE:
        return web.json_response({"items": []})  # a hint box has no use for a 429 page
    times.append(now)
    if len(suggested) > 200:
        for k in [k for k, v in suggested.items() if not v or now - v[-1] >= 60]:
            del suggested[k]
    kind = request.query.get("kind", "area")
    items = await suggest.lookup(request.query.get("q", ""), request.query.get("city", ""), kind)
    return web.json_response({"items": items})


async def start(request):
    s = auth.session_for(request)
    if s is None:
        return _refused()
    try:
        body = await request.json()
        q = Query(**body)
    except RecursionError:  # absurdly nested JSON
        return web.json_response({"error": "Body is nested too deeply"}, status=400)
    except (TypeError, ValueError) as e:
        return web.json_response({"error": str(e)}, status=400)
    if q.commute and not commute.route_keys():
        return web.json_response({"error": "Add a Google Routes key in Settings"}, status=400)
    name, admin = s["username"].lower(), s["role"] == "admin"
    if not admin and (wait := retry_after(name)) is not None:
        return web.json_response({"error": f"At most {per_hour()} searches an hour; try again later.",
                                  "retry_after": wait}, status=429)
    if not admin and (browser_only := sorted(set(q.sources) & set(IMPORTED))):
        # these start the browser through the owner's paid proxies
        return web.json_response({"error": f"Only the streamer can search {', '.join(browser_only)}."}, status=400)
    limit = geo_limit = None
    if q.commute and not admin:  # route calls spend the admin's paid keys: a shared daily allowance
        if _int("flats_others_routes_per_day", 0, 0) == 0:
            return web.json_response({"error": "Searching by commute time is only open to the streamer."}, status=403)
        if (limit := routes_left_today()) <= 0:
            return web.json_response({"error": "Today's commute searches are used up; try again tomorrow."},
                                     status=403)
        geo_limit = max(0, geocodes_left_today())  # 0: typed areas only, no localities found for them
    # two slots, one at a time each (the sites rate-limit): the admin's, and one every other person shares
    if any(j["status"] == "running" and j["admin"] == admin for j in jobs.values()):
        return web.json_response({"error": "A search is already running"}, status=409)
    while len(jobs) >= MAX_JOBS:  # forget the oldest finished search; a running one (at most two) is never dropped
        if (old := next((k for k, j in jobs.items() if j["status"] != "running"), None)) is None:
            return web.json_response({"error": "A search is already running"}, status=409)
        jobs.pop(old)
    jid = uuid.uuid4().hex[:12]
    job = jobs[jid] = {"status": "running", "progress": [], "sources": {}, "result": None, "error": None, "user": name,
                       "admin": admin, "show_hidden": q.show_hidden}
    if not admin:
        started[name].append(clock())

    day_key, geo_key = _routes_key(), _geocodes_key()

    async def go():
        spent, geo_spent = [0], [0]
        try:
            job["result"] = await search.run(q, job["progress"].append, name, limit, spent, shared=admin,
                                             geocode_limit=geo_limit, geocode_spent=geo_spent,
                                             source_status=lambda n, **f: job["sources"].setdefault(n, {}).update(f))
            job["status"] = "done"
        except Exception as e:
            job.update(status="failed", error=f"{type(e).__name__}: {e}")
        finally:
            if not admin:
                _spend_routes(spent[0], day_key)
                _spend_routes(geo_spent[0], geo_key)

    job["task"] = asyncio.create_task(go())
    return web.json_response({"job": jid}, status=202)


async def status(request):
    job, s = jobs.get(request.match_info["id"]), auth.session_for(request)
    if not job or s is None or job["user"] != s["username"].lower():  # someone else's search is not found
        return web.json_response({"error": "No such search"}, status=404)
    out = {k: v for k, v in job.items() if k not in ("task", "user", "admin", "show_hidden")}
    if job["result"]:  # the household's view, worked out on every poll so a mark or an undo shows at once
        shown, n_hidden = household.annotate(job["result"].get("listings", []), job["user"],
                                             job.get("show_hidden", False))
        out["result"] = {**job["result"], "listings": shown, "hidden_count": n_hidden}
    return web.json_response(out)


async def import_page(request):
    s = auth.session_for(request)
    if s is None:
        return _refused()
    name, admin = s["username"].lower(), s["role"] == "admin"
    _prune(imported)
    times = imported.setdefault(name, deque())
    if not admin and (wait := _wait(times, IMPORTS_PER_HOUR)) is not None:
        return web.json_response({"error": f"At most {IMPORTS_PER_HOUR} imports an hour; try again later.",
                                  "retry_after": wait}, status=429)
    if not admin:
        times.append(clock())  # counted on arrival: a refused or broken page still costs the server the read
    if (request.content_length or 0) > IMPORT_MAX_BYTES:
        return web.json_response({"error": "Page too large"}, status=413)
    raw = bytearray()
    async for chunk in request.content.iter_chunked(1 << 16):
        raw += chunk
        if len(raw) > IMPORT_MAX_BYTES:
            return web.json_response({"error": "Page too large"}, status=413)
    def parse():  # up to 15 MB from anyone signed in: off the event loop, so the stream hub never stalls
        body = json.loads(raw)
        url, html, mode = body["url"], body["html"], body.get("mode")
        if not isinstance(url, str) or not isinstance(html, str) or mode not in (None, "rent", "buy"):
            raise ValueError("send url, html and optionally mode (rent or buy)")
        try:
            return imports.import_page(html, url, mode)
        except imports.BadPage:
            raise
        except Exception as e:  # an odd page must never be a 500
            log.exception("flats: import of %s failed", url[:200])
            raise imports.BadPage("Could not read listings from this page") from e

    try:
        source, listings = await asyncio.to_thread(parse)
    except RecursionError:  # absurdly nested JSON
        return web.json_response({"error": "Body is nested too deeply"}, status=400)
    except imports.BadPage as e:  # the importer's own plain messages ("say rent or buy", "No listings found...")
        return web.json_response({"error": str(e)}, status=400)
    except (KeyError, TypeError, ValueError) as e:
        return web.json_response({"error": str(e) if not isinstance(e, KeyError) else f"missing {e}"}, status=400)
    mode = listings[0].mode
    store.save_import(listings, mode, name)
    return web.json_response({"source": source, "count": len(listings), "mode": mode})


def _admin(request) -> web.Response | None:
    """None for the admin, else the refusal (auth.py may let others reach /api/flats while it is open)."""
    s = auth.session_for(request)
    if s is None:
        return _refused()
    return None if s["role"] == "admin" else web.json_response({"error": "Only the streamer can do this."}, status=403)


async def admin_health(request):
    if (no := _admin(request)) is not None:
        return no
    sources = [{"name": n, "wait_seconds": blocks.wait(f"source:{n}"), "blocked_n": blocks.count(f"source:{n}"),
                "last_alert": alerts.last_for(n), "last_ok": alerts.last_ok(n)} for n in search.SOURCES]
    return web.json_response({"sources": sources, "alerts": alerts.recent(100), "unacked": alerts.unacked(),
                              "browser": browser.status()})


async def admin_ack(request):
    if (no := _admin(request)) is not None:
        return no
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        return web.json_response({"error": "send {ids: [...]} or {all: true}"}, status=400)
    if body.get("all") is True:
        alerts.ack(None)
    elif isinstance(ids := body.get("ids"), list) and all(type(i) is int for i in ids):
        alerts.ack(ids)
    else:
        return web.json_response({"error": "send {ids: [...]} or {all: true}"}, status=400)
    return web.json_response({"unacked": alerts.unacked()})


async def admin_clear(request):
    if (no := _admin(request)) is not None:
        return no
    alerts.clear()
    return web.json_response({"unacked": 0})


async def admin_clear_wait(request):
    if (no := _admin(request)) is not None:
        return no
    name = request.match_info["name"]
    if name not in search.SOURCES:
        return web.json_response({"error": "No such source"}, status=404)
    blocks.clear_wait(f"source:{name}")
    return web.json_response({"name": name, "wait_seconds": blocks.wait(f"source:{name}")})


GOOGLE_NOTE = ("Estimates from this server's request counts, not Google's billing; "
               "set a hard daily quota in Google Cloud Console too.")
GOOGLE_MAX = 100000
GOOGLE_LIMIT_MAX = 10000000


def _google_view() -> dict:
    return {**{api: {"today": usage.today(api), "month": usage.month(api), "cap_day": usage.cap(api),
                     "month_free_left": max(0, usage.free(api) - usage.month(api))} for api in usage.APIS},
            "enabled": usage.enabled(), "spend": usage.spend_view(),
            "blocked": {api: usage.blocked(api) for api in usage.APIS}, "note": GOOGLE_NOTE}


async def admin_google(request):
    if (no := _admin(request)) is not None:
        return no
    return web.json_response(_google_view())


async def admin_google_put(request):
    if (no := _admin(request)) is not None:
        return no
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        body = {}
    vals = [body.get(k) for k in ("routes_per_day", "places_per_day")]
    limit, on, geo = body.get("month_limit_inr"), body.get("enabled"), body.get("geocode_per_day")
    if not (all(type(v) is int and 0 <= v <= GOOGLE_MAX for v in vals)
            and (geo is None or (type(geo) is int and 0 <= geo <= GOOGLE_MAX))
            and (limit is None or (type(limit) in (int, float) and 0 <= limit <= GOOGLE_LIMIT_MAX))
            and (on is None or type(on) is bool)):
        return web.json_response({"error": f"send routes_per_day and places_per_day, whole numbers 0 to {GOOGLE_MAX}; "
                                           f"optional geocode_per_day 0 to {GOOGLE_MAX}, "
                                           f"month_limit_inr 0 to {GOOGLE_LIMIT_MAX} and enabled true/false"},
                                 status=400)
    config.set(usage.CAP_KEYS["routes"], vals[0])
    config.set(usage.CAP_KEYS["places"], vals[1])
    if geo is not None:
        config.set(usage.CAP_KEYS["geocode"], geo)
    if limit is not None:
        config.set(usage.LIMIT_KEY, limit)
    if on is not None:
        config.set(usage.ENABLED_KEY, on)
    config.save()
    return web.json_response(_google_view())


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/flats/admin/google", admin_google)
    app.router.add_put("/api/flats/admin/google", admin_google_put)
    app.router.add_get("/api/flats/admin/health", admin_health)
    app.router.add_post("/api/flats/admin/alerts/ack", admin_ack)
    app.router.add_delete("/api/flats/admin/alerts", admin_clear)
    app.router.add_post("/api/flats/admin/sources/{name}/clear-wait", admin_clear_wait)
    app.router.add_get("/api/flats/options", options)
    app.router.add_get("/api/flats/me", me)
    app.router.add_get("/api/flats/suggest", suggest_places)
    app.router.add_post("/api/flats/search", start)
    app.router.add_get("/api/flats/search/{id}", status)
    app.router.add_post("/api/flats/import", import_page)
