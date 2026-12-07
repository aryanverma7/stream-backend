"""Flat finder routes. Admin only: auth.py gives every /api/* path that already (editors get 403).

A search takes a minute or more (polite delays between pages), so it runs as a job: POST
starts it, GET polls it."""
from __future__ import annotations

import asyncio
import json
import uuid

from aiohttp import web

from core.config import config
from core.logger import get_logger
from flats import imports, search, store
from flats.models import AMENITIES, FURNISHING, IMPORTED, NEARBY, SCRAPED, TRAVEL_MODES, Query

log = get_logger("flats")
jobs: dict[str, dict] = {}  # ponytail: in memory, lost on restart; persist if a search must survive one
MAX_JOBS = 20
IMPORT_MAX_BYTES = 15 * 1024 * 1024  # a saved results page is several MB; the app's default cap is 1 MB


async def options(_):
    return web.json_response({"amenities": AMENITIES, "furnishing": FURNISHING,
                              "scraped": SCRAPED, "imported": IMPORTED,
                              "society": ["strict", "likely", "any"],
                              "tenant": ["family", "bachelor_male", "bachelor_female"],
                              "posted_by": ["owner", "agent"],
                              "nearby": NEARBY, "travel_mode": TRAVEL_MODES})


async def start(request):
    try:
        body = await request.json()
        q = Query(**body)
    except RecursionError:  # absurdly nested JSON
        return web.json_response({"error": "Body is nested too deeply"}, status=400)
    except (TypeError, ValueError) as e:
        return web.json_response({"error": str(e)}, status=400)
    if q.commute and not str(config.get("tomtom_api_key") or "").strip():
        return web.json_response({"error": "Add a TomTom key in Settings"}, status=400)
    if any(j["status"] == "running" for j in jobs.values()):
        return web.json_response({"error": "A search is already running"}, status=409)
    while len(jobs) >= MAX_JOBS:
        jobs.pop(next(iter(jobs)))
    jid = uuid.uuid4().hex[:12]
    job = jobs[jid] = {"status": "running", "progress": [], "result": None, "error": None}

    async def go():
        try:
            job["result"] = await search.run(q, job["progress"].append)
            job["status"] = "done"
        except Exception as e:
            job.update(status="failed", error=f"{type(e).__name__}: {e}")

    job["task"] = asyncio.create_task(go())
    return web.json_response({"job": jid}, status=202)


async def status(request):
    job = jobs.get(request.match_info["id"])
    if not job:
        return web.json_response({"error": "No such search"}, status=404)
    return web.json_response({k: v for k, v in job.items() if k != "task"})


async def import_page(request):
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
    store.save(listings, mode, imported=True)
    return web.json_response({"source": source, "count": len(listings), "mode": mode})


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/flats/options", options)
    app.router.add_post("/api/flats/search", start)
    app.router.add_get("/api/flats/search/{id}", status)
    app.router.add_post("/api/flats/import", import_page)
