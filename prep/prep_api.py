"""Storage for the /prep interview-roadmap page: one opaque JSON object the site owns. Anyone may read it
(the page is public, view only); only the admin may write.

GET /api/prep -> {rev, data, canEdit} (canEdit: the caller is the admin). PUT /api/prep {rev, data} -> {rev}, or 409 {error, rev, data} when another
device saved first (rev is not the stored one).
"""
from __future__ import annotations

import json
import time

from aiohttp import web

from core import auth, db

MAX_BYTES = 512 * 1024


def _c():
    db.ensure("CREATE TABLE IF NOT EXISTS prep_state (id INTEGER PRIMARY KEY CHECK(id=1), rev INTEGER NOT NULL, "
              "data TEXT NOT NULL, updated_at REAL NOT NULL)")
    return db.get()


def _admin(request) -> web.Response | None:
    s = auth.session_for(request)
    if s is None:
        return web.json_response({"error": "Not signed in"}, status=401)
    return None if s["role"] == "admin" else web.json_response({"error": "Only the streamer can do this."}, status=403)


def _read(conn) -> tuple[int, dict]:
    row = conn.execute("SELECT rev, data FROM prep_state WHERE id=1").fetchone()
    return (row[0], json.loads(row[1])) if row else (0, {})


async def get_state(request):
    s = auth.session_for(request)
    rev, data = _read(_c())
    return web.json_response({"rev": rev, "data": data, "canEdit": bool(s and s["role"] == "admin")})


async def put_state(request):
    if (r := _admin(request)) is not None:
        return r
    if request.content_length is not None and request.content_length > MAX_BYTES + 1024:
        return web.json_response({"error": "Too large"}, status=400)
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"error": "Body must be JSON"}, status=400)
    rev, data = body.get("rev") if isinstance(body, dict) else None, body.get("data") if isinstance(body, dict) else None
    if type(rev) is not int or not isinstance(data, dict):
        return web.json_response({"error": "Expected {rev: integer, data: object}"}, status=400)
    text = json.dumps(data, separators=(",", ":"))
    if len(text.encode()) > MAX_BYTES:
        return web.json_response({"error": "data is over 512 KB"}, status=400)
    conn = _c()
    with db.transaction():
        cur, stored = _read(conn)
        if rev != cur:
            return web.json_response({"error": "Saved from another device", "rev": cur, "data": stored}, status=409)
        conn.execute("INSERT INTO prep_state (id, rev, data, updated_at) VALUES (1, ?, ?, ?) "
                     "ON CONFLICT(id) DO UPDATE SET rev=excluded.rev, data=excluded.data, updated_at=excluded.updated_at",
                     (cur + 1, text, time.time()))
    return web.json_response({"rev": cur + 1})


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/prep", get_state)
    app.router.add_put("/api/prep", put_state)
