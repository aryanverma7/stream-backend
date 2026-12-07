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

from aiohttp import web

from core import auth
from core.config import config
from core.logger import get_logger
from flats import commute, imports, search, store
from flats.models import AMENITIES, FURNISHING, IMPORTED, NEARBY, SCRAPED, TRAVEL_MODES, Query

log = get_logger("flats")
jobs: dict[str, dict] = {}  # ponytail: in memory, lost on restart; persist if a search must survive one
MAX_JOBS = 20
IMPORT_MAX_BYTES = 15 * 1024 * 1024  # a saved results page is several MB; the app's default cap is 1 MB
started: dict[str, deque] = {}  # username -> start times of their searches in the last hour (in memory)
clock = time.monotonic


def per_hour() -> int:
    try:
        return max(1, int(config.get("flats_searches_per_hour", 6)))
    except (TypeError, ValueError):
        return 6


def retry_after(username: str) -> int | None:
    """Seconds until this user may start another search, or None if they may now."""
    now, times = clock(), started.setdefault(username, deque())
    while times and now - times[0] >= 3600:
        times.popleft()
    return math.ceil(times[0] + 3600 - now) if len(times) >= per_hour() else None


def _refused():  # auth.py already refuses these; never act for nobody
    return web.json_response({"error": "Not signed in"}, status=401)


async def options(_):
    return web.json_response({"amenities": AMENITIES, "furnishing": FURNISHING,
                              "scraped": SCRAPED, "imported": IMPORTED,
                              "society": ["strict", "likely", "any"],
                              "tenant": ["family", "bachelor_male", "bachelor_female"],
                              "posted_by": ["owner", "agent"],
                              "nearby": NEARBY, "travel_mode": TRAVEL_MODES})


async def me(request):
    s = auth.session_for(request)
    if s is None:
        return _refused()
    return web.json_response({"username": s["username"], "role": s["role"]})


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
        return web.json_response({"error": "Add a TomTom or Google Routes key in Settings"}, status=400)
    name, admin = s["username"].lower(), s["role"] == "admin"
    if not admin and (wait := retry_after(name)) is not None:
        return web.json_response({"error": f"At most {per_hour()} searches an hour; try again later.",
                                  "retry_after": wait}, status=429)
    if any(j["status"] == "running" for j in jobs.values()):  # one at a time for everyone: the sites rate-limit
        return web.json_response({"error": "A search is already running"}, status=409)
    while len(jobs) >= MAX_JOBS:
        jobs.pop(next(iter(jobs)))
    jid = uuid.uuid4().hex[:12]
    job = jobs[jid] = {"status": "running", "progress": [], "result": None, "error": None, "user": name}
    if not admin:
        started[name].append(clock())

    async def go():
        try:
            job["result"] = await search.run(q, job["progress"].append, name)
            job["status"] = "done"
        except Exception as e:
            job.update(status="failed", error=f"{type(e).__name__}: {e}")

    job["task"] = asyncio.create_task(go())
    return web.json_response({"job": jid}, status=202)


async def status(request):
    job, s = jobs.get(request.match_info["id"]), auth.session_for(request)
    if not job or s is None or job["user"] != s["username"].lower():  # someone else's search is not found
        return web.json_response({"error": "No such search"}, status=404)
    return web.json_response({k: v for k, v in job.items() if k not in ("task", "user")})


async def import_page(request):
    s = auth.session_for(request)
    if s is None:
        return _refused()
    if (request.content_length or 0) > IMPORT_MAX_BYTES:
        return web.json_response({"error": "Page too large"}, status=413)
    raw = bytearray()
    async for chunk in request.content.iter_chunked(1 << 16):
        raw += chunk
        if len(raw) > IMPORT_MAX_BYTES:
            return web.json_response({"error": "Page too large"}, status=413)
    try:
        body = json.loads(raw)
        url, html, mode = body["url"], body["html"], body.get("mode")
        if not isinstance(url, str) or not isinstance(html, str) or mode not in (None, "rent", "buy"):
            raise ValueError("send url, html and optionally mode (rent or buy)")
    except RecursionError:  # absurdly nested JSON
        return web.json_response({"error": "Body is nested too deeply"}, status=400)
    except (KeyError, TypeError, ValueError) as e:
        return web.json_response({"error": str(e) if not isinstance(e, KeyError) else f"missing {e}"}, status=400)
    try:
        source, listings = imports.import_page(html, url, mode)
    except imports.BadPage as e:  # the importer's own plain messages ("say rent or buy", "No listings found...")
        return web.json_response({"error": str(e)}, status=400)
    except Exception:  # an odd page must never be a 500
        log.exception("flats: import of %s failed", url[:200])
        return web.json_response({"error": "Could not read listings from this page"}, status=400)
    mode = listings[0].mode
    store.save(listings, mode, imported_by=s["username"])
    return web.json_response({"source": source, "count": len(listings), "mode": mode})


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/flats/options", options)
    app.router.add_get("/api/flats/me", me)
    app.router.add_post("/api/flats/search", start)
    app.router.add_get("/api/flats/search/{id}", status)
    app.router.add_post("/api/flats/import", import_page)
