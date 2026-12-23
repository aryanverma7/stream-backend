"""Reel ratings: friends rate clip-pipeline reels before they are posted (docs/REELS.md).

/api/reels/* is the page's API (role reviewer or admin; `me` answers anyone), /api/reels-agent/* the pipeline's
(X-Reels-Secret). Ratings are blind: what others wrote about a version leaves the server only through `_version`,
and only for the admin, the pipeline, or someone who has rated that version.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import os
import re
import secrets
import time
from collections import deque
from pathlib import Path

from aiohttp import BodyPartReader, web
from aiohttp.http_exceptions import HttpProcessingError

from core import auth, db
from core.config import config
from core.logger import get_logger

log = get_logger("Reels")

MAX_VIDEO_BYTES = 40 * 1024 * 1024
MAX_DURATION_S = 600
MAX_BODY_BYTES = 256 * 1024
MAX_NOTES = 50
WRITES_PER_HOUR = 120
STALE_UPLOAD_SECONDS = 3600
# <vod>_<row>: always has a "_", so a key can never be one of the fixed routes ("me", "overview").
_KEY = r"[A-Za-z0-9_-]{1,60}_[A-Za-z0-9_-]{1,60}"
_GITHUB = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_writes: dict[str, deque] = {}

_DDL = """
CREATE TABLE IF NOT EXISTS reels (
    key TEXT PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL,
    open INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reel_versions (
    id INTEGER PRIMARY KEY, reel_key TEXT NOT NULL REFERENCES reels(key), version INTEGER NOT NULL,
    sha256 TEXT NOT NULL, file TEXT NOT NULL, duration_s REAL NOT NULL, size INTEGER NOT NULL,
    what_changed TEXT NOT NULL, uploaded_at REAL NOT NULL,
    UNIQUE (reel_key, version), UNIQUE (reel_key, sha256)
);
CREATE TABLE IF NOT EXISTS reel_ratings (
    version_id INTEGER NOT NULL REFERENCES reel_versions(id), username TEXT NOT NULL, name TEXT NOT NULL,
    score INTEGER NOT NULL, reason TEXT NOT NULL, would_share INTEGER NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (version_id, username)
);
CREATE TABLE IF NOT EXISTS reel_notes (
    id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL, username TEXT NOT NULL, start_s REAL NOT NULL, text TEXT NOT NULL,
    FOREIGN KEY (version_id, username) REFERENCES reel_ratings(version_id, username)
);
"""


class _Fail(Exception):
    def __init__(self, status: int, error: str, **extra):
        super().__init__(error)
        self.status, self.body = status, {"error": error, **extra}


def _c():
    db.ensure(_DDL)
    return db.get()


def folder() -> Path:
    """reels/ beside the app database in use."""
    return Path(db.get().execute("PRAGMA database_list").fetchone()["file"]).parent / "reels"


def _json(data: dict, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def _errors(handler):
    @functools.wraps(handler)
    async def wrapped(request):
        try:
            return await handler(request)
        except _Fail as e:
            return _json(e.body, e.status)
    return wrapped


def _person(*roles):
    """The handler gets the session as its second argument; checked here too, not only by auth.py's path lists."""
    def deco(handler):
        @functools.wraps(handler)
        async def wrapped(request):
            s = auth.session_for(request)
            if s is None:
                raise _Fail(401, "Please sign in again")
            if s["role"] not in roles:
                raise _Fail(403, "You can't open this page")
            return await handler(request, s)
        return _errors(wrapped)
    return deco


def _agent(handler):
    @functools.wraps(handler)
    async def wrapped(request):
        expected = config.get("reels_secret", "")
        given = request.headers.get("X-Reels-Secret", "").encode("utf-8", "replace")
        if not expected or not hmac.compare_digest(given, expected.encode()):
            raise _Fail(401, "Invalid or missing X-Reels-Secret")
        return await handler(request)
    return _errors(wrapped)


# --- input -------------------------------------------------------------------------------------

def _text(value, most: int, missing: str, too_long: str) -> str:
    if not isinstance(value, str):
        raise _Fail(400, missing)
    # A lone surrogate (half an emoji) is valid JSON but SQLite cannot store it.
    value = value.encode("utf-8", "replace").decode().replace("\0", "").strip()
    if not value:
        raise _Fail(400, missing)
    if len(value) > most:
        raise _Fail(400, too_long)
    return value


# Everything reading a malformed body can raise. aiohttp has no single class for it: a multipart body cut off before its
# closing boundary is an AssertionError, a bad _charset_ part a RuntimeError, an unknown charset a LookupError, broken
# gzip or chunked data a RequestPayloadError. OSError stays out: a full disk is our fault, not the sender's.
_BAD_BODY = (ValueError, LookupError, AssertionError, RuntimeError, EOFError, HttpProcessingError, web.RequestPayloadError)


async def _body(request) -> dict:
    too_big = _Fail(413, "That is too much text. Please shorten it")
    if (request.content_length or 0) > MAX_BODY_BYTES:
        raise too_big
    try:
        body = await request.json()
    except web.HTTPRequestEntityTooLarge:
        raise too_big from None
    except _BAD_BODY:  # RecursionError (deeply nested JSON) is a RuntimeError
        body = None
    if not isinstance(body, dict):
        raise _Fail(400, "Something went wrong sending that. Please try again")
    return body


def _rating(body: dict, duration: float) -> tuple[int, str, bool, list]:
    score, share, notes = body.get("score"), body.get("would_share"), body.get("notes", [])
    if type(score) is not int or not 1 <= score <= 10:
        raise _Fail(400, "Pick a score from 1 to 10")
    reason = _text(body.get("reason"), 2000, "Tell us why you gave that score",
                   "Your reason is too long. Keep it under 2000 characters")
    if not isinstance(share, bool):
        raise _Fail(400, "Say if you would share it: yes or no")
    if not isinstance(notes, list) or len(notes) > MAX_NOTES:
        raise _Fail(400, f"You can add up to {MAX_NOTES} notes")
    clean = []
    for n in notes:
        n = n if isinstance(n, dict) else {}
        at = n.get("start_s")
        # A player can report a moment just past the end.
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 <= at <= duration + 1:
            raise _Fail(400, "A note's time is outside the video")
        clean.append((round(float(min(at, duration)), 2),
                      _text(n.get("text"), 1000, "One of your notes is empty",
                            "One of your notes is too long. Keep it under 1000 characters")))
    return score, reason, share, sorted(clean, key=lambda x: x[0])


def _count_write(username: str) -> None:
    now = time.monotonic()
    q = _writes.setdefault(username.lower(), deque())  # only listed people get here, so this stays small
    while q and now - q[0] >= 3600:
        q.popleft()
    if len(q) >= WRITES_PER_HOUR:
        raise _Fail(429, "You have saved a lot in the last hour. Try again later",
                    retry_after=int(3600 - (now - q[0])) + 1)
    q.append(now)


# --- reading -----------------------------------------------------------------------------------

def _reviewers() -> list[str]:
    names = {n.lower(): n for n in config.get("reel_reviewer_usernames", [])}
    return [n for n in names.values() if auth.role_for_username(n) == "reviewer"]


def _reel(key: str):
    row = _c().execute("SELECT * FROM reels WHERE key=?", (key,)).fetchone()
    if row is None:
        raise _Fail(404, "This reel does not exist")
    return row


def _reels() -> list:
    return _c().execute("SELECT * FROM reels ORDER BY created_at, key").fetchall()


def _versions(key: str) -> list:
    """Newest first; the first one is the one being rated."""
    return _c().execute("SELECT * FROM reel_versions WHERE reel_key=? ORDER BY version DESC", (key,)).fetchall()


def _raters(version_id: int) -> set[str]:
    return {r["username"] for r in _c().execute("SELECT username FROM reel_ratings WHERE version_id=?", (version_id,))}


def _rating_view(r) -> dict:
    notes = _c().execute("SELECT start_s, text FROM reel_notes WHERE version_id=? AND username=? ORDER BY start_s, id",
                         (r["version_id"], r["username"])).fetchall()
    return {"name": r["name"], "owner": auth.role_for_username(r["username"]) == "admin", "score": r["score"],
            "reason": r["reason"], "would_share": bool(r["would_share"]), "notes": [dict(n) for n in notes],
            "updated_at": r["updated_at"]}


def _version(v, username: str, sees_all: bool) -> dict:
    """The one place other people's ratings leave the server. An empty username has no rating of its own."""
    rows = _c().execute("SELECT * FROM reel_ratings WHERE version_id=? ORDER BY created_at", (v["id"],)).fetchall()
    who = username.lower()
    mine = next((r for r in rows if r["username"] == who), None)
    friends = [r for r in rows if auth.role_for_username(r["username"]) != "admin"]
    revealed = sees_all or mine is not None
    return {
        "version": v["version"], "duration_s": v["duration_s"], "size": v["size"], "what_changed": v["what_changed"],
        "uploaded_at": v["uploaded_at"], "video_url": f"/api/reels/{v['reel_key']}/versions/{v['version']}/video",
        "rated": len(friends), "total": len({r["username"] for r in friends} | {n.lower() for n in _reviewers()}),
        "mine": _rating_view(mine) if mine else None, "revealed": revealed,
        "average": round(sum(r["score"] for r in friends) / len(friends), 1) if revealed and friends else None,
        "ratings": [_rating_view(r) for r in rows if r["username"] != who] if revealed else None,
    }


def _reel_view(reel) -> dict:
    return {"key": reel["key"], "title": reel["title"], "type": reel["type"], "open": bool(reel["open"]),
            "created_at": reel["created_at"]}


def _everything() -> dict:
    out = []
    for reel in _reels():
        rows = _versions(reel["key"])
        versions = [{**_version(v, "", True), "sha256": v["sha256"]} for v in rows]
        for v in versions:
            del v["mine"], v["revealed"]
        done = _raters(rows[0]["id"])
        out.append({**_reel_view(reel), "not_rated": [n for n in _reviewers() if n.lower() not in done],
                    "versions": versions})
    return {"reels": out}


# --- the page's routes -------------------------------------------------------------------------

async def me(request):
    s = auth.session_for(request)
    if s is not None:
        state = s["role"] if s["role"] in ("admin", "reviewer") else "not_listed"
        return _json({"state": state, "username": s["username"]})
    # Set at sign-in for an account with no access anywhere: its own name, shown back to it, so it is not signed.
    name = request.cookies.get(auth.REELS_GUEST_COOKIE, "")
    if _GITHUB.fullmatch(name) and auth.role_for_username(name) is None:
        return _json({"state": "not_listed", "username": name})
    return _json({"state": "signed_out", "username": None})


@_person("admin", "reviewer")
async def list_reels(request, s):
    out = []
    for reel in _reels():
        rows = _versions(reel["key"])
        v = _version(rows[0], s["username"], s["role"] == "admin")
        before = any(s["username"].lower() in _raters(r["id"]) for r in rows[1:])
        out.append({**_reel_view(reel), "version": v["version"], "duration_s": v["duration_s"],
                    "what_changed": v["what_changed"], "uploaded_at": v["uploaded_at"],
                    "rated": v["rated"], "total": v["total"], "average": v["average"],
                    "my_score": v["mine"]["score"] if v["mine"] else None,
                    "status": "done" if v["mine"] else "new_version" if before else "to_do"})
    return _json({"reels": out})


@_person("admin")
async def overview(request, s):
    return _json(_everything())


@_person("admin", "reviewer")
async def get_reel(request, s):
    reel = _reel(request.match_info["key"])
    return _json({**_reel_view(reel), "versions": [_version(v, s["username"], s["role"] == "admin")
                                                   for v in _versions(reel["key"])]})


@_person("admin", "reviewer")
async def put_rating(request, s):
    key, n = request.match_info["key"], int(request.match_info["n"])
    _count_write(s["username"])
    body = await _body(request)
    who, now = s["username"].lower(), time.time()
    reel, versions = _reel(key), _versions(key)
    v = next((v for v in versions if v["version"] == n), None)
    if v is None:
        raise _Fail(404, "This version does not exist")
    score, reason, share, notes = _rating(body, v["duration_s"])
    had = _version(v, who, False)["mine"]
    same = had is not None and (had["score"], had["reason"], had["would_share"]) == (score, reason, share) \
        and [(x["start_s"], x["text"]) for x in had["notes"]] == notes
    # A retry of a save whose answer was lost is a success, even if the reel has closed or moved on since.
    if not same:
        if not reel["open"]:
            raise _Fail(409, "This reel is closed. Ratings can't be changed any more", kind="closed")
        if n != versions[0]["version"]:
            raise _Fail(409, "There is a newer version of this reel. Please watch and rate that one",
                        kind="new_version", version=versions[0]["version"])
        # No await since the checks above, so nothing can have changed under them.
        with db.transaction() as conn:
            conn.execute("INSERT INTO reel_ratings VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(version_id, username) DO UPDATE "
                         "SET name=excluded.name, score=excluded.score, reason=excluded.reason, "
                         "would_share=excluded.would_share, updated_at=excluded.updated_at",
                         (v["id"], who, s["username"], score, reason, int(share), now, now))
            conn.execute("DELETE FROM reel_notes WHERE version_id=? AND username=?", (v["id"], who))
            conn.executemany("INSERT INTO reel_notes (version_id, username, start_s, text) VALUES (?,?,?,?)",
                             [(v["id"], who, at, text) for at, text in notes])
    return _json(_version(v, who, s["role"] == "admin"))


@_person("admin", "reviewer")
async def video(request, s):
    row = _c().execute("SELECT file FROM reel_versions WHERE reel_key=? AND version=?",
                       (request.match_info["key"], int(request.match_info["n"]))).fetchone()
    path = folder() / row["file"] if row else None  # the name comes from the table, never from the request
    if path is None or not path.is_file():
        raise _Fail(404, "This video is missing")
    # FileResponse answers Range itself (206, 416), which iOS needs. A version's file never changes.
    return web.FileResponse(path, headers={"Content-Type": "video/mp4", "Cache-Control": "private, max-age=86400"})


# --- the pipeline's routes ---------------------------------------------------------------------

def _sync(f) -> None:
    f.flush()
    os.fsync(f.fileno())


async def _save_part(part, tmp: Path) -> tuple[str, int]:
    sha, size, head = hashlib.sha256(), 0, b""
    with open(tmp, "wb") as f:
        while chunk := await part.read_chunk(256 * 1024):
            size += len(chunk)
            if size > MAX_VIDEO_BYTES:
                raise _Fail(413, "The video is over 40 MB")
            if len(head) < 12:
                head = (head + chunk)[:12]
            sha.update(chunk)
            f.write(chunk)
        await asyncio.to_thread(_sync, f)
    if len(head) < 12 or head[4:8] != b"ftyp" or head[8:12] == b"qt  ":  # "qt  " is a QuickTime .mov
        raise _Fail(400, "file must be an mp4")
    return sha.hexdigest(), size


async def _read_form(request, tmp: Path) -> tuple[dict, str, int]:
    fields, saved = {}, None
    try:
        async for part in await request.multipart():
            if not isinstance(part, BodyPartReader) or part.name in fields or (part.name == "file" and saved):
                raise _Fail(400, "Each form field must be sent once")
            if part.name == "file":
                saved = await _save_part(part, tmp)
                continue
            raw = b""
            while chunk := await part.read_chunk():
                raw += chunk
                if len(raw) > 16 * 1024:
                    raise _Fail(400, f"{part.name} is too long")
            fields[part.name] = raw.decode("utf-8")
    except _BAD_BODY:
        raise _Fail(400, "Body must be multipart/form-data in UTF-8") from None
    if saved is None:
        raise _Fail(400, "file is missing")
    return fields, *saved


def _add_version(key: str, fields: dict, sha: str, size: int, tmp: Path) -> tuple[int, bool]:
    """(version, whether it is new). No awaits in here, so two uploads cannot take the same version number."""
    title = _text(fields.get("title"), 200, "title is missing", "title is over 200 characters")
    kind = _text(fields.get("type"), 40, "type is missing", "type is over 40 characters")
    changed = fields.get("what_changed", "").strip()
    if changed:
        changed = _text(changed, 2000, "", "what_changed is over 2000 characters")
    try:
        duration = float(fields.get("duration_s", ""))
    except ValueError:
        duration = 0
    if not 0 < duration <= MAX_DURATION_S:
        raise _Fail(400, f"duration_s must be seconds, more than 0 and at most {MAX_DURATION_S}")
    rows = _versions(key)
    for v in rows:
        if v["sha256"] == sha:
            if not (tmp.parent / v["file"]).is_file():
                os.replace(tmp, tmp.parent / v["file"])  # the file was lost: sending it again brings it back
            return v["version"], False
    if rows and not changed:
        raise _Fail(400, "what_changed is needed for a new version")
    version, now = (rows[0]["version"] + 1 if rows else 1), time.time()
    name = f"{key}_v{version}_{sha[:12]}.mp4"
    os.replace(tmp, tmp.parent / name)  # before the row: a crash between leaves a stray file, never a row without one
    with db.transaction() as conn:
        conn.execute("INSERT INTO reels (key, title, type, created_at) VALUES (?,?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET title=excluded.title, type=excluded.type", (key, title, kind, now))
        conn.execute("INSERT INTO reel_versions (reel_key, version, sha256, file, duration_s, size, what_changed, "
                     "uploaded_at) VALUES (?,?,?,?,?,?,?,?)", (key, version, sha, name, duration, size, changed, now))
    log.info("Reel %s version %s uploaded (%s bytes)", key, version, size)
    return version, True


@_agent
async def upload(request):
    key = request.match_info["key"]
    if not request.content_type.startswith("multipart/"):
        raise _Fail(400, "Body must be multipart/form-data")
    if (request.content_length or 0) > MAX_VIDEO_BYTES + MAX_BODY_BYTES:
        raise _Fail(413, "The video is over 40 MB")
    out = folder()
    out.mkdir(exist_ok=True)
    for old in out.glob("*.tmp"):  # left behind by a power cut
        if time.time() - old.stat().st_mtime > STALE_UPLOAD_SECONDS:
            old.unlink(missing_ok=True)
    tmp = out / f"{secrets.token_hex(8)}.tmp"
    try:
        fields, sha, size = await _read_form(request, tmp)
        version, created = _add_version(key, fields, sha, size, tmp)
    finally:
        tmp.unlink(missing_ok=True)
    return _json({"key": key, "version": version, "sha256": sha, "created": created, "open": bool(_reel(key)["open"])},
                 201 if created else 200)


@_agent
async def set_state(request):
    key, is_open = request.match_info["key"], (await _body(request)).get("open")
    if not isinstance(is_open, bool):
        raise _Fail(400, "open must be true or false")
    _reel(key)
    _c().execute("UPDATE reels SET open=? WHERE key=?", (int(is_open), key))
    return _json({"key": key, "open": is_open})


@_agent
async def feedback(request):
    return _json(_everything())


def register_routes(app: web.Application) -> None:
    r, reel, version = app.router, f"/{{key:{_KEY}}}", r"/versions/{n:\d{1,6}}"
    r.add_get("/api/reels", list_reels)
    r.add_get("/api/reels/me", me)
    r.add_get("/api/reels/overview", overview)
    r.add_get(f"/api/reels{reel}", get_reel)
    r.add_put(f"/api/reels{reel}{version}/rating", put_rating)
    r.add_get(f"/api/reels{reel}{version}/video", video)
    r.add_post(f"/api/reels-agent/reels{reel}/versions", upload)
    r.add_post(f"/api/reels-agent/reels{reel}/state", set_state)
    r.add_get("/api/reels-agent/feedback", feedback)
