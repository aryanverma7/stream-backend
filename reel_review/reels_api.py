"""Reel ratings: friends rate clip-pipeline reels before they are posted (docs/REELS.md).

/api/reels/* is the page's API (role reviewer or admin; `me` answers anyone), /api/reels-agent/* the pipeline's
(X-Reels-Secret). Ratings are blind: what others wrote about a version leaves the server only through `_version`,
and only for the admin, the pipeline, or someone who has rated that version.

A version is in testing (admin and pipeline only) until the admin releases it. Everything a reviewer asks for is read
through `_visible`, so an unreleased version does not exist for them. Owner comments and verdicts never reach a reviewer.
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
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_writes: dict[str, deque] = {}

_DDL = """
CREATE TABLE IF NOT EXISTS reels (
    key TEXT PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL,
    open INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reel_versions (
    id INTEGER PRIMARY KEY, reel_key TEXT NOT NULL REFERENCES reels(key), version INTEGER NOT NULL,
    sha256 TEXT NOT NULL, file TEXT NOT NULL, duration_s REAL NOT NULL, size INTEGER NOT NULL,
    what_changed TEXT NOT NULL, uploaded_at REAL NOT NULL, released_at REAL, verdict TEXT NOT NULL DEFAULT 'none',
    title TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT '', game TEXT NOT NULL DEFAULT '',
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
CREATE TABLE IF NOT EXISTS reel_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, version_id INTEGER NOT NULL REFERENCES reel_versions(id),
    client_id TEXT NOT NULL UNIQUE, start_s REAL, text TEXT NOT NULL, reply TEXT, done_in INTEGER,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
"""
# AUTOINCREMENT: an id is never used again, so a late reply from the pipeline cannot land on another comment.


class _Fail(Exception):
    def __init__(self, status: int, error: str, **extra):
        super().__init__(error)
        self.status, self.body = status, {"error": error, **extra}


def _migrate() -> None:
    """Adds the columns an older database lacks."""
    have = {r["name"] for r in db.get().execute("PRAGMA table_info(reel_versions)")}
    if not have or "game" in have:
        return
    # The new columns are the mark that this ran, and SQLite rolls ALTER back too: a power cut leaves all or nothing.
    with db.transaction() as conn:
        if "released_at" not in have:  # from before the testing stage: every version was already with the friends
            conn.execute("ALTER TABLE reel_versions ADD COLUMN released_at REAL")
            conn.execute("ALTER TABLE reel_versions ADD COLUMN verdict TEXT NOT NULL DEFAULT 'none'")
            conn.execute("ALTER TABLE reel_versions ADD COLUMN title TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE reel_versions ADD COLUMN type TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE reel_versions SET released_at=uploaded_at, title=(SELECT title FROM reels WHERE "
                         "key=reel_key), type=(SELECT type FROM reels WHERE key=reel_key)")
        conn.execute("ALTER TABLE reel_versions ADD COLUMN game TEXT NOT NULL DEFAULT ''")


def _c():
    if _DDL not in db._ensured:  # once per database, not on every query
        _migrate()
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


def _game(value) -> str:
    """Empty means unknown."""
    if isinstance(value, str) and not value.strip():
        return ""
    return _text(value, 40, "game must be text", "game is over 40 characters")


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


def _moment(at, duration: float) -> float:
    # A player can report a moment just past the end.
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 <= at <= duration + 1:
        raise _Fail(400, "A note's time is outside the video")
    return round(float(min(at, duration)), 2)


def _comment_text(value) -> str:
    return _text(value, 2000, "Write something first", "That is too long. Keep it under 2000 characters")


def _rating(body: dict, duration: float, owner: bool) -> tuple[int, str, bool | None, list]:
    """The owner may leave out the reason and would_share (stored as "" and None)."""
    score, share, notes = body.get("score"), body.get("would_share"), body.get("notes", [])
    if type(score) is not int or not 1 <= score <= 10:
        raise _Fail(400, "Pick a score from 1 to 10")
    reason = body.get("reason")
    if owner and (reason is None or isinstance(reason, str) and not reason.strip()):
        reason = ""
    else:
        reason = _text(reason, 2000, "Tell us why you gave that score",
                       "Your reason is too long. Keep it under 2000 characters")
    if not isinstance(share, bool) and not (owner and share is None):
        raise _Fail(400, "Say if you would share it: yes or no")
    if not isinstance(notes, list) or len(notes) > MAX_NOTES:
        raise _Fail(400, f"You can add up to {MAX_NOTES} notes")
    clean = []
    for n in notes:
        n = n if isinstance(n, dict) else {}
        clean.append((_moment(n.get("start_s"), duration),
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


def _visible(reel, admin: bool) -> tuple[dict, list] | None:
    """The reel and its versions, newest first, as this person may know them; None when there is nothing to see.
    A reviewer's title, type, game and date come from released versions too: an upload in testing changes the reel's."""
    rows = [v for v in _versions(reel["key"]) if admin or v["released_at"] is not None]
    if not rows:
        return None
    view = _reel_view(reel, rows[0])
    if not admin:
        view |= {"title": rows[0]["title"], "type": rows[0]["type"], "created_at": rows[-1]["uploaded_at"]}
    return view, rows


def _asked_reel(request, s) -> tuple[dict, list]:
    found = _visible(_reel(request.match_info["key"]), s["role"] == "admin")
    if found is None:
        raise _Fail(404, "This reel does not exist")  # word for word what _reel says
    return found


def _asked_version(request, rows: list):
    v = next((v for v in rows if v["version"] == int(request.match_info["n"])), None)
    if v is None:
        raise _Fail(404, "This version does not exist")
    return v


def _raters(version_id: int) -> set[str]:
    return {r["username"] for r in _c().execute("SELECT username FROM reel_ratings WHERE version_id=?", (version_id,))}


def _rating_view(r) -> dict:
    notes = _c().execute("SELECT start_s, text FROM reel_notes WHERE version_id=? AND username=? ORDER BY start_s, id",
                         (r["version_id"], r["username"])).fetchall()
    return {"name": r["name"], "owner": auth.role_for_username(r["username"]) == "admin", "score": r["score"],
            "reason": r["reason"], "would_share": None if r["would_share"] < 0 else bool(r["would_share"]),
            "notes": [dict(n) for n in notes], "updated_at": r["updated_at"]}


def _comment_view(r, version: int) -> dict:
    return {"id": r["id"], "version": version, "start_s": r["start_s"], "text": r["text"], "reply": r["reply"],
            "done_in": r["done_in"], "created_at": r["created_at"], "updated_at": r["updated_at"]}


def _comments(v) -> list[dict]:
    """In video order, the ones without a time first."""
    return [_comment_view(r, v["version"]) for r in
            _c().execute("SELECT * FROM reel_comments WHERE version_id=? ORDER BY start_s, id", (v["id"],))]


def _version(v, username: str, sees_all: bool) -> dict:
    """The one place other people's ratings leave the server. An empty username has no rating of its own."""
    rows = _c().execute("SELECT * FROM reel_ratings WHERE version_id=? ORDER BY created_at", (v["id"],)).fetchall()
    who = username.lower()
    mine = next((r for r in rows if r["username"] == who), None)
    released = v["released_at"] is not None
    friends = [r for r in rows if released and auth.role_for_username(r["username"]) != "admin"]
    total = len({r["username"] for r in friends} | {n.lower() for n in _reviewers()}) if released else 0
    revealed = sees_all or mine is not None
    out = {
        "version": v["version"], "duration_s": v["duration_s"], "size": v["size"], "what_changed": v["what_changed"],
        "uploaded_at": v["uploaded_at"],
        # ?v= is for the browser's cache: after a delete, the same key and version number can be another video.
        "video_url": f"/api/reels/{v['reel_key']}/versions/{v['version']}/video?v={v['sha256'][:12]}",
        "rated": len(friends), "total": total,
        "mine": _rating_view(mine) if mine else None, "revealed": revealed,
        "average": round(sum(r["score"] for r in friends) / len(friends), 1) if revealed and friends else None,
        "ratings": [_rating_view(r) for r in rows if r["username"] != who] if revealed else None,
    }
    if sees_all:  # nothing in here may reach a reviewer
        owner = [r for r in rows if auth.role_for_username(r["username"]) == "admin"]
        out |= {"released_at": v["released_at"], "verdict": v["verdict"], "owner_comments": _comments(v),
                "owner_score": max(owner, key=lambda r: r["updated_at"])["score"] if owner else None}
    return out


def _reel_view(reel, newest) -> dict:
    """`newest` is the newest version the caller may see; the game is kept only on versions."""
    return {"key": reel["key"], "title": reel["title"], "type": reel["type"], "game": newest["game"],
            "open": bool(reel["open"]), "created_at": reel["created_at"]}


def _newest_released(rows: list):
    return next((v for v in rows if v["released_at"] is not None), None)


def _not_rated(v) -> list[str]:
    """Who still has to rate this version; nobody when there is no released one."""
    if v is None:
        return []
    done = _raters(v["id"])
    return [n for n in _reviewers() if n.lower() not in done]


def _everything() -> dict:
    out = []
    for reel in _reels():
        rows = _versions(reel["key"])
        versions = [{**_version(v, "", True), "sha256": v["sha256"]} for v in rows]
        for v in versions:
            del v["mine"], v["revealed"]
        out.append({**_reel_view(reel, rows[0]), "not_rated": _not_rated(_newest_released(rows)), "versions": versions})
    return {"reels": out}


def _friend_ratings() -> list:
    """Every friend's rating of a released version, newest first."""
    rows = _c().execute("SELECT r.*, v.version, v.reel_key, reels.title FROM reel_ratings r "
                        "JOIN reel_versions v ON v.id=r.version_id JOIN reels ON reels.key=v.reel_key "
                        "WHERE v.released_at IS NOT NULL ORDER BY r.updated_at DESC")
    return [r for r in rows if auth.role_for_username(r["username"]) != "admin"]


def _seen(username: str) -> float:
    return float(db.meta_get(f"reels_seen_{username.lower()}", "0"))


def _home(username: str) -> dict:
    out, waiting, approved = [], [], []
    to_rate = dict.fromkeys(_reviewers(), 0)
    for reel in _reels():
        rows = _versions(reel["key"])
        v, shown = rows[0], _newest_released(rows)
        mine, friends = _version(v, username, True)["mine"], None
        if shown is not None:
            f, missing = _version(shown, "", True), _not_rated(shown)
            friends = {"version": f["version"], "average": f["average"], "rated": f["rated"], "total": f["total"],
                       "votes": [{"name": r["name"], "score": r["score"]} for r in f["ratings"] if not r["owner"]],
                       "not_rated": missing}
            if reel["open"]:
                for name in missing:
                    to_rate[name] += 1
        if not reel["open"]:
            stage = "closed"
        elif v["released_at"] is not None:
            stage = "with_friends"
        else:
            stage = "testing" if v["verdict"] == "none" else v["verdict"]
        short = {"key": reel["key"], "title": reel["title"], "game": v["game"], "version": v["version"],
                 "uploaded_at": v["uploaded_at"]}
        if stage == "testing":
            waiting.append(short)
        elif stage == "approved":
            approved.append(short)
        out.append({**_reel_view(reel, v), "version": v["version"], "uploaded_at": v["uploaded_at"], "stage": stage,
                    "verdict": v["verdict"], "released_at": v["released_at"], "my_score": mine["score"] if mine else None,
                    "open_comments": sum(c["done_in"] is None for row in rows for c in _comments(row)),
                    "friends": friends})
    ratings, seen = _friend_ratings(), _seen(username)
    # By lower-case name: everyone listed, then anyone removed who has rated.
    names, scores = {n.lower(): n for n in to_rate}, {n.lower(): [] for n in to_rate}
    for r in ratings:
        names.setdefault(r["username"], r["name"])
        scores.setdefault(r["username"], []).append(r["score"])
    return {
        "waiting_review": waiting, "approved_not_shown": approved,
        "new_ratings": [{"key": r["reel_key"], "title": r["title"], "version": r["version"], "name": r["name"],
                         "score": r["score"], "updated_at": r["updated_at"]} for r in ratings if r["updated_at"] > seen],
        "seen_up_to": max([seen, *(r["updated_at"] for r in ratings)]),
        "reels": out,
        "people": [{"name": names[u], "listed": names[u] in to_rate, "given": len(got),
                    "average": round(sum(got) / len(got), 1) if got else None, "to_rate": to_rate.get(names[u], 0)}
                   for u, got in scores.items()],
    }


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
    out, admin = [], s["role"] == "admin"
    for view, rows in filter(None, (_visible(reel, admin) for reel in _reels())):
        v = _version(rows[0], s["username"], admin)
        before = any(s["username"].lower() in _raters(r["id"]) for r in rows[1:])
        out.append({**view, "version": v["version"], "duration_s": v["duration_s"],
                    "what_changed": v["what_changed"], "uploaded_at": v["uploaded_at"],
                    "rated": v["rated"], "total": v["total"], "average": v["average"],
                    "my_score": v["mine"]["score"] if v["mine"] else None,
                    "status": "done" if v["mine"] else "new_version" if before else "to_do",
                    "released_at": rows[0]["released_at"]})  # a reviewer's rows are released ones only
    # Again, by the date this person sees: the order must not tell a reviewer about an older upload in testing.
    return _json({"reels": sorted(out, key=lambda r: (r["created_at"], r["key"]))})


@_person("admin")
async def overview(request, s):
    return _json(_everything())


@_person("admin", "reviewer")
async def get_reel(request, s):
    (view, rows), admin = _asked_reel(request, s), s["role"] == "admin"
    out = {**view, "versions": [_version(v, s["username"], admin) for v in rows]}
    if admin:
        older = [c for v in rows[1:] for c in _comments(v)]
        # Still open, or said to be fixed in the newest version: what the owner checks while watching it.
        out |= {"carried_comments": [c for c in older if c["done_in"] in (None, rows[0]["version"])],
                "reviewers": _reviewers()}
    return _json(out)


@_person("admin", "reviewer")
async def put_rating(request, s):
    admin = s["role"] == "admin"
    if not admin:
        _count_write(s["username"])
    body = await _body(request)
    who, now = s["username"].lower(), time.time()
    reel, versions = _asked_reel(request, s)
    v = _asked_version(request, versions)
    had = _version(v, who, False)["mine"]
    if admin and had and not body.keys() & {"reason", "would_share", "notes"}:
        body = {**had, **body}  # a score saved alone leaves the rest as it was
    score, reason, share, notes = _rating(body, v["duration_s"], admin)
    same = had is not None and (had["score"], had["reason"], had["would_share"]) == (score, reason, share) \
        and [(x["start_s"], x["text"]) for x in had["notes"]] == notes
    # A retry of a save whose answer was lost is a success, even if the reel has closed or moved on since.
    if not same:
        if not admin and not reel["open"]:
            raise _Fail(409, "This reel is closed. Ratings can't be changed any more", kind="closed")
        if not admin and v is not versions[0]:
            raise _Fail(409, "There is a newer version of this reel. Please watch and rate that one",
                        kind="new_version", version=versions[0]["version"])
        # No await since the checks above, so nothing can have changed under them.
        with db.transaction() as conn:
            conn.execute("INSERT INTO reel_ratings VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(version_id, username) DO UPDATE "
                         "SET name=excluded.name, score=excluded.score, reason=excluded.reason, "
                         "would_share=excluded.would_share, updated_at=excluded.updated_at",
                         # -1 is the owner's "not said": the column is NOT NULL in live databases.
                         (v["id"], who, s["username"], score, reason, -1 if share is None else int(share), now, now))
            conn.execute("DELETE FROM reel_notes WHERE version_id=? AND username=?", (v["id"], who))
            conn.executemany("INSERT INTO reel_notes (version_id, username, start_s, text) VALUES (?,?,?,?)",
                             [(v["id"], who, at, text) for at, text in notes])
    return _json(_version(v, who, admin))


@_person("admin", "reviewer")
async def video(request, s):
    v = _asked_version(request, _asked_reel(request, s)[1])
    path = folder() / v["file"]  # the name comes from the table, never from the request
    if not path.is_file():
        raise _Fail(404, "This video is missing")
    # FileResponse answers Range itself (206, 416), which iOS needs. The file behind a video_url never changes.
    return web.FileResponse(path, headers={"Content-Type": "video/mp4", "Cache-Control": "private, max-age=86400"})


# --- the owner's review ------------------------------------------------------------------------

@_person("admin")
async def home(request, s):
    return _json(_home(s["username"]))


@_person("admin")
async def home_seen(request, s):
    up_to = (await _body(request)).get("up_to")
    if isinstance(up_to, bool) or not isinstance(up_to, (int, float)) or not up_to >= 0:
        raise _Fail(400, "up_to must be the seen_up_to that home sent")
    # Never past the newest rating: a marker in the future would hide the ones still to come.
    newest = max((r["updated_at"] for r in _friend_ratings()), default=0.0)
    seen = max(_seen(s["username"]), float(min(up_to, newest)))
    db.meta_set(f"reels_seen_{s['username'].lower()}", repr(seen))
    return _json({"seen_up_to": seen})


def _set_on_version(request, s, v, column: str, value) -> web.Response:
    _c().execute(f"UPDATE reel_versions SET {column}=? WHERE id=?", (value, v["id"]))
    return _json(_version(_asked_version(request, _asked_reel(request, s)[1]), s["username"], True))


@_person("admin")
async def release(request, s):
    show = (await _body(request)).get("released")
    if not isinstance(show, bool):
        raise _Fail(400, "released must be true or false")
    rows = _asked_reel(request, s)[1]
    v, released_at = _asked_version(request, rows), None
    if show:
        released_at = v["released_at"] or time.time()  # a repeat keeps the first time
        if v["released_at"] is None and v is not rows[0]:
            raise _Fail(409, "There is a newer version of this reel. Show that one instead",
                        kind="new_version", version=rows[0]["version"])
    elif _version(v, "", True)["rated"]:
        raise _Fail(409, "A friend has already rated this version, so it can't be hidden. Close the reel instead",
                    kind="rated")
    return _set_on_version(request, s, v, "released_at", released_at)


@_person("admin")
async def set_verdict(request, s):
    verdict = (await _body(request)).get("verdict")
    if verdict not in ("none", "changes", "approved"):
        raise _Fail(400, "verdict must be none, changes or approved")
    v = _asked_version(request, _asked_reel(request, s)[1])
    return _set_on_version(request, s, v, "verdict", verdict)


def _comment(request):
    row = _c().execute("SELECT c.*, v.version, v.reel_key, v.duration_s FROM reel_comments c "
                       "JOIN reel_versions v ON v.id=c.version_id WHERE c.id=?", (int(request.match_info["id"]),)).fetchone()
    if row is None:
        raise _Fail(404, "This comment does not exist")
    return row


def _change_comment(request, fields: dict) -> web.Response:
    """The keys are column names written in this file, never the sender's."""
    fields = {**fields, "updated_at": time.time()}
    columns = ", ".join(f"{k}=?" for k in fields)
    _c().execute(f"UPDATE reel_comments SET {columns} WHERE id=?", (*fields.values(), int(request.match_info["id"])))
    row = _comment(request)
    return _json(_comment_view(row, row["version"]))


@_person("admin")
async def add_comment(request, s):
    body = await _body(request)
    v = _asked_version(request, _asked_reel(request, s)[1])
    client_id, at, now = body.get("client_id"), body.get("start_s"), time.time()
    if not isinstance(client_id, str) or not _CLIENT_ID.fullmatch(client_id):
        raise _Fail(400, "client_id must be 1 to 64 letters, digits, - or _")
    text = _comment_text(body.get("text"))
    at = None if at is None else _moment(at, v["duration_s"])
    created = _c().execute("INSERT INTO reel_comments (version_id, client_id, start_s, text, created_at, updated_at) "
                           "VALUES (?,?,?,?,?,?) ON CONFLICT(client_id) DO NOTHING",
                           (v["id"], client_id, at, text, now, now)).rowcount
    row = _c().execute("SELECT * FROM reel_comments WHERE client_id=?", (client_id,)).fetchone()
    if row["version_id"] != v["id"]:
        raise _Fail(400, "client_id was already used on another version")
    return _json(_comment_view(row, v["version"]), 201 if created else 200)


@_person("admin")
async def edit_comment(request, s):
    body = await _body(request)
    row, fields = _comment(request), {}
    if "text" in body:
        fields["text"] = _comment_text(body["text"])
    if "start_s" in body:
        fields["start_s"] = None if body["start_s"] is None else _moment(body["start_s"], row["duration_s"])
    if not fields:
        raise _Fail(400, "Send text, start_s or both")
    return _change_comment(request, fields)


@_person("admin")
async def delete_comment(request, s):
    row = _comment(request)
    _c().execute("DELETE FROM reel_comments WHERE id=?", (row["id"],))
    return _json({"id": row["id"], "deleted": True})


@_person("admin")
async def reopen_comment(request, s):
    _comment(request)
    return _change_comment(request, {"done_in": None})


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
    # Left out on a new version: the reel keeps the game it has.
    game = _game(fields["game"]) if "game" in fields else rows[0]["game"] if rows else ""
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
                     "uploaded_at, title, type, game) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (key, version, sha, name, duration, size, changed, now, title, kind, game))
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
    key, body = request.match_info["key"], await _body(request)
    if not body.keys() & {"open", "game"}:
        raise _Fail(400, "Send open, game or both")
    if "open" in body and not isinstance(body["open"], bool):
        raise _Fail(400, "open must be true or false")
    game = _game(body["game"]) if "game" in body else None
    _reel(key)
    with db.transaction() as conn:
        if "open" in body:
            conn.execute("UPDATE reels SET open=? WHERE key=?", (int(body["open"]), key))
        if game is not None:
            conn.execute("UPDATE reel_versions SET game=? WHERE reel_key=?", (game, key))
    return _json({"key": key, "open": bool(_reel(key)["open"]), "game": _versions(key)[0]["game"]})


@_agent
async def delete_reel(request):
    """No await in here: an upload of the same key ends wholly before it (and goes too) or after it (a new version 1)."""
    from reel_review import posting  # it imports this module
    key = request.match_info["key"]
    _reel(key)
    if posting.running(key):
        raise _Fail(409, "This reel is being posted right now. Try again later", kind="posting")
    files, of_reel = [v["file"] for v in _versions(key)], "version_id IN (SELECT id FROM reel_versions WHERE reel_key=?)"
    with db.transaction() as conn:
        for table in ("reel_notes", "reel_ratings", "reel_comments"):
            conn.execute(f"DELETE FROM {table} WHERE {of_reel}", (key,))
        conn.execute("DELETE FROM reel_versions WHERE reel_key=?", (key,))
        conn.execute("DELETE FROM reels WHERE key=?", (key,))
        files += posting.forget(conn, key)
    for name in files:
        try:
            (folder() / name).unlink()
        except OSError as e:
            log.warning("Reel %s is deleted, but its file %s could not be removed: %s", key, name, type(e).__name__)
    log.info("Reel %s deleted (%s versions)", key, len(files))
    return _json({"key": key, "deleted": True})


@_agent
async def feedback(request):
    return _json(_everything())


@_agent
async def answer_comment(request):
    body = await _body(request)
    row, fields = _comment(request), {}
    if "reply" in body:
        fields["reply"] = None if body["reply"] is None else _comment_text(body["reply"])
    if "done_in" in body:
        done = body["done_in"]
        later = {v["version"] for v in _versions(row["reel_key"]) if v["version"] > row["version"]}
        if done is not None and (type(done) is not int or done not in later):
            raise _Fail(400, "done_in must be a later version of this reel that is already uploaded")
        fields["done_in"] = done
    if not fields:
        raise _Fail(400, "Send reply, done_in or both")
    return _change_comment(request, fields)


def register_routes(app: web.Application) -> None:
    r, reel, version = app.router, f"/{{key:{_KEY}}}", r"/versions/{n:\d{1,6}}"
    r.add_get("/api/reels", list_reels)
    r.add_get("/api/reels/me", me)
    r.add_get("/api/reels/overview", overview)
    comment = r"/comments/{id:\d{1,15}}"  # "comments" has no "_", so it is never a reel's key
    r.add_get("/api/reels/home", home)
    r.add_post("/api/reels/home/seen", home_seen)
    r.add_patch(f"/api/reels{comment}", edit_comment)
    r.add_delete(f"/api/reels{comment}", delete_comment)
    r.add_post(f"/api/reels{comment}/reopen", reopen_comment)
    r.add_post(f"/api/reels{reel}{version}/release", release)
    r.add_put(f"/api/reels{reel}{version}/verdict", set_verdict)
    r.add_post(f"/api/reels{reel}{version}/comments", add_comment)
    r.add_get(f"/api/reels{reel}", get_reel)
    r.add_put(f"/api/reels{reel}{version}/rating", put_rating)
    r.add_get(f"/api/reels{reel}{version}/video", video)
    r.add_post(f"/api/reels-agent/reels{reel}/versions", upload)
    r.add_post(f"/api/reels-agent/reels{reel}/state", set_state)
    r.add_delete(f"/api/reels-agent/reels{reel}", delete_reel)
    r.add_get("/api/reels-agent/feedback", feedback)
    r.add_post(f"/api/reels-agent{comment}", answer_comment)
