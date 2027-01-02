"""Auto-posting of good-to-go reels to YouTube Shorts and Instagram (docs/REELS.md, "Auto-posting").

This module holds the queue, the slots and the running of a post. It never talks to a platform: that is the step
function given to set_step(). A reel must never be posted twice, so
- reel_posts.reel_key and slot_at are UNIQUE: one post per reel, one reel per slot;
- `asking` is committed before every call and cleared with its answer. A crash or an exception in between leaves it set,
  and the next call may only ask the platform what happened.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, NamedTuple

from core import db, scheduler
from core.config import config
from core.logger import get_logger
from editor import notify_outbox, uploader_api
from reel_review import reels_api as ra

log = get_logger("ReelPosting")

PLATFORMS = ("youtube", "instagram")
NAMES = {"youtube": "YouTube", "instagram": "Instagram"}
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving
GRACE_SECONDS = 90 * 60
PLAN_DAYS = 14
FEW_TITLED = 8
MAX_TRIES = 6               # calls without an answer before a post is unsure
RUN_MAX_SECONDS = 6 * 3600  # a post still running after this is the owner's to look at
KEEP_FILE_SECONDS = 7 * 86400
_TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")

_DDL = """
CREATE TABLE IF NOT EXISTS reel_posting (
    reel_key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', ai_made INTEGER NOT NULL DEFAULT 0,
    held INTEGER NOT NULL DEFAULT 0, cover_version INTEGER, cover_s REAL, cover_x REAL, cover_by TEXT, cover_id TEXT,
    suggested_title TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS reel_files (
    reel_key TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
    received INTEGER NOT NULL DEFAULT 0, done_at REAL, PRIMARY KEY (reel_key, version)
);
CREATE TABLE IF NOT EXISTS reel_slots (slot_at REAL PRIMARY KEY, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reel_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, reel_key TEXT NOT NULL UNIQUE, name TEXT NOT NULL, game TEXT NOT NULL,
    slot_at REAL NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS reel_post_platforms (
    post_id INTEGER NOT NULL REFERENCES reel_posts(id), platform TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running','done','failed','unsure')), version INTEGER NOT NULL,
    title TEXT NOT NULL, text TEXT NOT NULL, hashtags TEXT NOT NULL, ai_made INTEGER NOT NULL,
    cover_s REAL NOT NULL, cover_x REAL NOT NULL, cover_by TEXT NOT NULL, cover_id TEXT NOT NULL,
    asking INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL DEFAULT '{}', attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL, started_at REAL NOT NULL, updated_at REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 1,
    remote_id TEXT, url TEXT, error TEXT, warning TEXT, posted_at REAL, PRIMARY KEY (post_id, platform)
);
CREATE TABLE IF NOT EXISTS reel_media_tokens (
    token_hash TEXT PRIMARY KEY, post_id INTEGER NOT NULL, platform TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('video','cover')), expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reel_stats (
    post_id INTEGER NOT NULL REFERENCES reel_posts(id), platform TEXT NOT NULL, age_h INTEGER NOT NULL,
    taken_at REAL NOT NULL, "values" TEXT NOT NULL, raw TEXT NOT NULL, PRIMARY KEY (post_id, platform, age_h)
);
CREATE TABLE IF NOT EXISTS reel_nightly (
    day TEXT NOT NULL, post_id INTEGER NOT NULL REFERENCES reel_posts(id), platform TEXT NOT NULL,
    taken_at REAL NOT NULL, "values" TEXT NOT NULL, PRIMARY KEY (day, post_id, platform)
);
CREATE TABLE IF NOT EXISTS reel_screenshots (
    post_id INTEGER NOT NULL REFERENCES reel_posts(id), id TEXT NOT NULL, platform TEXT NOT NULL, type TEXT NOT NULL,
    added_at REAL NOT NULL, "read" TEXT, read_at REAL, PRIMARY KEY (post_id, id)
);
"""


def _c():
    ra._c()
    db.ensure(db._META_DDL)
    if _DDL not in db._ensured:  # once per database, not on every query
        have = {r["name"] for r in db.get().execute("PRAGMA table_info(reel_posting)")}
        if have and "suggested_title" not in have:
            db.ensure("ALTER TABLE reel_posting ADD COLUMN suggested_title TEXT NOT NULL DEFAULT '';")
        db.ensure(_DDL)
    return db.get()


# --- slots and choice: pure --------------------------------------------------------------------

class Slots(NamedTuple):
    many: list[str]
    few: list[str]
    above: int


def _on_day(day, times: list[str]) -> list[float]:
    found = {m.groups() for m in map(_TIME.fullmatch, times) if m}
    return sorted(datetime(day.year, day.month, day.day, int(h), int(m), tzinfo=IST).timestamp() for h, m in found)


def last_slot(now: float, s: Slots) -> float | None:
    """The newest time of either list that has come, if it is not over 90 minutes ago."""
    today = datetime.fromtimestamp(now, IST).date()
    past = [t for day in (today - timedelta(days=1), today) for t in _on_day(day, s.many + s.few) if t <= now]
    return past[-1] if past and now - past[-1] <= GRACE_SECONDS else None


def is_used(slot: float, left: int, s: Slots) -> bool:
    return datetime.fromtimestamp(slot, IST).strftime("%H:%M") in (s.many if left > s.above else s.few)


def choose(ready: list[dict], last_game: str | None) -> dict | None:
    """`ready` is newest first. The same game twice in a row only when nothing else is left."""
    other = (r for r in ready if last_game is None or r["game"].casefold() != last_game.casefold())
    return next(other, ready[0] if ready else None)


def plan(now: float, ready: list[dict], left: int, last_game: str | None, s: Slots,
         due: float | None = None) -> list[tuple[float, dict | None]]:
    """What the coming slots would post if nothing changed, up to the first empty one. `due`: a slot that has come but
    is not decided yet."""
    ready, out = list(ready), []
    today = datetime.fromtimestamp(now, IST).date()
    coming = [t for d in range(PLAN_DAYS) for t in _on_day(today + timedelta(days=d), s.many + s.few) if t > now]
    for t in ([due] if due is not None else []) + coming:
        if not is_used(t, left, s):
            continue
        r = choose(ready, last_game)
        out.append((t, r))
        if r is None:
            break
        ready.remove(r)
        left, last_game = left - 1, r["game"]
    return out


# --- texts -------------------------------------------------------------------------------------

def units(text: str) -> int:
    """Length as JavaScript counts it, so the page's counter and this agree; never less than the characters."""
    return len(text.encode("utf-16-le")) // 2


def clean_tags(value) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        raise ra._Fail(400, "Hashtags must be a list of words")
    out = {}
    for tag in value:
        tag = tag.strip().removeprefix("#")
        # Marks (M*) are the vowel signs of Hindi and other scripts, which isalnum() refuses.
        if not tag or len(tag) > 100 or tag.isdigit() \
                or not all(c.isalnum() or c == "_" or unicodedata.category(c)[0] == "M" for c in tag):
            raise ra._Fail(400, f"#{tag[:40]} is not a hashtag: letters, digits and _ only")
        out.setdefault(tag.casefold(), tag)
    if len(out) > 15:
        raise ra._Fail(400, "At most 15 hashtags per list")
    return list(out.values())


def text_for(platform: str, title: str, description: str, tags: list[str]) -> str:
    """YouTube's description exactly as the owner wrote it; Instagram's caption: title, four lines with a dot, hashtags."""
    if platform == "youtube":
        return description
    return "\n".join((title, *"••••", " ".join(f"#{t}" for t in tags))) if tags else title


def title_for(platform: str, title: str, tags: list[str]) -> str:
    """YouTube's title ends with as many whole hashtags as fit in 100 characters; one already in the title is not repeated."""
    there = {t.casefold() for t in re.findall(r"#(\S+)", title)}
    for tag in tags if platform == "youtube" else ():
        if tag.casefold() not in there and units(f"{title} #{tag}") <= 100:
            title += f" #{tag}"
    return title


def check_texts(titles: list[str], description: str, lists: list[list[str]]) -> None:
    """Refuses what a platform would refuse, for every title with every hashtag list: a reel's game can still change."""
    if any(c in text for text in (description, *titles) for c in "<>"):
        raise ra._Fail(400, "YouTube does not allow < or >")
    if len(description.encode()) > 5000:
        raise ra._Fail(400, "Too long for YouTube: the description is over 5000 bytes")
    for tags in lists:
        for title in titles:
            caption = text_for("instagram", title, description, tags)
            if units(caption) > 2200:
                raise ra._Fail(400, "Too long for Instagram: title and hashtags are over 2200 characters")
            if len(re.findall(r"#\w", caption)) > 30:
                raise ra._Fail(400, "Instagram allows at most 30 hashtags in title and hashtag list together")
            if caption.count("@") > 20:
                raise ra._Fail(400, "Instagram allows at most 20 @ mentions")


def texts() -> dict:
    empty = {"description": "", "hashtags": {}, "default_hashtags": []}
    return empty | json.loads(db.meta_get("reel_posting_texts", "{}"))


def tag_lists(t: dict) -> list[list[str]]:
    return [t["default_hashtags"], *t["hashtags"].values()]


def tags_for(game: str, t: dict) -> list[str]:
    own = {g.casefold(): tags for g, tags in t["hashtags"].items()}
    return own.get(game.casefold()) or t["default_hashtags"]


# --- what is there -----------------------------------------------------------------------------

def slots() -> Slots:
    return Slots(config.get("posting_slots_many", ["10:00", "14:00", "18:00", "22:00"]),
                 config.get("posting_slots_few", ["10:00", "18:00"]), config.get("posting_many_above", 14))


def file_path(key: str, version: int, sha256: str) -> Path:
    return ra.folder() / "posting" / f"{key}_v{version}_{sha256[:12]}.mp4"


def cover_path(key: str, cover_id: str) -> Path:
    return ra.folder() / "covers" / f"{key}_{cover_id}.jpg"


def file_row(key: str, version: int):
    return _c().execute("SELECT * FROM reel_files WHERE reel_key=? AND version=?", (key, version)).fetchone()


def _file_ok(row) -> bool:
    return row is not None and row["done_at"] is not None \
        and file_path(row["reel_key"], row["version"], row["sha256"]).is_file()


def running(key: str) -> bool:
    return _c().execute("SELECT 1 FROM reel_posts p JOIN reel_post_platforms x ON x.post_id=p.id "
                        "WHERE p.reel_key=? AND x.state='running'", (key,)).fetchone() is not None


def all_done(key: str) -> bool:
    states = [r["state"] for r in _c().execute("SELECT x.state FROM reel_posts p JOIN reel_post_platforms x "
                                               "ON x.post_id=p.id WHERE p.reel_key=?", (key,))]
    return bool(states) and set(states) == {"done"}


def cover_view(key: str, r) -> dict:
    return {"s": r["cover_s"], "x": r["cover_x"], "by": r["cover_by"], "url": f"/api/reels/{key}/covers/{r['cover_id']}.jpg"}


def reel_view(reel) -> dict:
    """One reel as the queue sees it. The cover counts only for the version it was cut from."""
    key, versions = reel["key"], ra._versions(reel["key"])
    v, released = versions[0], ra._newest_released(versions)
    p = _c().execute("SELECT * FROM reel_posting WHERE reel_key=?", (key,)).fetchone()
    f = file_row(key, v["version"])
    has_cover = p is not None and p["cover_version"] == v["version"] and cover_path(key, p["cover_id"]).is_file()
    own, suggested = (p["title"], p["suggested_title"]) if p else ("", "")
    title, held = own or suggested, bool(p and p["held"])
    is_open = any(c["done_in"] is None for row in versions for c in ra._comments(row))
    missing = [name for name, bad in (
        ("release", v["released_at"] is None), ("approval", v["verdict"] != "approved"), ("title", not title),
        ("cover", not has_cover), ("file", not _file_ok(f)), ("comments", is_open), ("held", held)) if bad]
    return {
        "key": key, "name": reel["title"], "title": title, "own_title": own, "suggested_title": suggested, "game": v["game"],
        "version": v["version"],
        "duration_s": v["duration_s"], "created_at": reel["created_at"], "ai_made": bool(p and p["ai_made"]), "held": held,
        "cover": cover_view(key, p) if has_cover else None,
        "file": {"sha256": f["sha256"], "size": f["size"], "received": f["received"], "done": _file_ok(f)} if f else None,
        "good_to_go": released is not None and released["verdict"] == "approved", "missing": missing, "ready": not missing,
    }


def waiting() -> list[dict]:
    """Every reel never posted, newest first."""
    posted = {r["reel_key"] for r in _c().execute("SELECT reel_key FROM reel_posts")}
    return [reel_view(r) for r in reversed(ra._reels()) if r["key"] not in posted]


def _last_game() -> str | None:
    """Of the last reel that may have gone out; one that failed everywhere does not count."""
    row = _c().execute("SELECT game FROM reel_posts p WHERE EXISTS (SELECT 1 FROM reel_post_platforms x WHERE "
                       "x.post_id=p.id AND x.state<>'failed') ORDER BY slot_at DESC LIMIT 1").fetchone()
    return row["game"] if row else None


def _undecided(now: float, s: Slots) -> float | None:
    slot = last_slot(now, s)
    if slot is None or _c().execute("SELECT 1 FROM reel_slots WHERE slot_at=?", (slot,)).fetchone():
        return None
    return slot


def last_check(platform: str) -> dict | None:
    """What post_common.check() found last about this login."""
    return json.loads(db.meta_get(f"{platform}_posting_check", "null"))


def accounts() -> dict:
    out = {}
    for platform, key in (("youtube", "youtube_refresh_token"), ("instagram", "instagram_access_token")):
        on = bool(config.get(key, ""))
        checked = (last_check(platform) if on else None) or {}
        out[platform] = {"connected": on, "name": db.meta_get(f"{platform}_posting_name") if on else None,
                         "ok": checked.get("ok"), "checked_at": checked.get("checked_at")}
    return out


def connected() -> bool:
    return _step is not None and all(a["connected"] for a in accounts().values())


def _left(reels: list[dict]) -> list[dict]:
    return [r for r in reels if r["good_to_go"] and not r["held"]]


def overview(now: float) -> dict:
    reels, s, on, words = waiting(), slots(), bool(config.get("posting_enabled", False)), texts()
    good = _left(reels)
    coming = plan(now, [r for r in reels if r["ready"]], len(good), _last_game(), s, _undecided(now, s) if on else None)
    return {"enabled": on, "connected": connected(), "accounts": accounts(), "left": len(good),
            "titled": sum(bool(r["title"]) for r in good),
            "schedule": [{"at": t, **{k: r[k] if r else None for k in ("key", "title", "game")},
                          "youtube_title": title_for("youtube", r["title"], tags_for(r["game"], words)) if r else None}
                         for t, r in coming],
            "texts": words, "reels": reels, "posts": posts(50)}


def _post_view(p, snapshots: bool) -> dict:
    out = {}
    for x in _c().execute("SELECT * FROM reel_post_platforms WHERE post_id=?", (p["id"],)).fetchall():
        out[x["platform"]] = view = {
            **{k: x[k] for k in ("state", "version", "url", "remote_id", "posted_at", "error", "warning", "updated_at",
                                 "title", "text")},
            "hashtags": json.loads(x["hashtags"]), "ai_made": bool(x["ai_made"]), "cover": cover_view(p["reel_key"], x)}
        if snapshots:
            view["snapshots"] = [
                {"age_h": r["age_h"], "taken_at": r["taken_at"], "values": json.loads(r["values"])} for r in _c().execute(
                    "SELECT * FROM reel_stats WHERE post_id=? AND platform=? ORDER BY age_h", (p["id"], x["platform"]))]
            view["nightly"] = [
                {"day": r["day"], "taken_at": r["taken_at"], "values": json.loads(r["values"])} for r in _c().execute(
                    "SELECT * FROM reel_nightly WHERE post_id=? AND platform=? ORDER BY day", (p["id"], x["platform"]))]
    return {"id": p["id"], "key": p["reel_key"], "name": p["name"], "game": p["game"], "slot_at": p["slot_at"],
            "platforms": out, "screenshots": screenshots(p["id"])}


def screenshots(post_id: int) -> list[dict]:
    return [{"id": s["id"], "platform": s["platform"], "added_at": s["added_at"],
             "url": f"/api/reels/posts/{post_id}/screenshots/{s['id']}",
             "read_from_screenshot": json.loads(s["read"]) if s["read"] else None, "read_at": s["read_at"]}
            for s in _c().execute("SELECT * FROM reel_screenshots WHERE post_id=? ORDER BY added_at, id", (post_id,))]


def screenshot_path(post_id: int, shot_id: str) -> Path:
    return ra.folder() / "screenshots" / f"{post_id}_{shot_id}"


def posts(limit: int = -1, snapshots: bool = False) -> list[dict]:
    rows = _c().execute("SELECT * FROM reel_posts ORDER BY slot_at DESC LIMIT ?", (limit,)).fetchall()
    return [_post_view(p, snapshots) for p in rows]


def post(post_id: int) -> dict:
    row = _c().execute("SELECT * FROM reel_posts WHERE id=?", (post_id,)).fetchone()
    if row is None:
        raise ra._Fail(404, "This post does not exist")
    return _post_view(row, False)


# --- the owner's changes -----------------------------------------------------------------------

def set_fields(key: str, fields: dict) -> None:
    """The keys are column names written in this package, never the sender's."""
    names = ", ".join(fields)
    _c().execute(f"INSERT INTO reel_posting (reel_key, {names}) VALUES (?{', ?' * len(fields)}) ON CONFLICT(reel_key) "
                 f"DO UPDATE SET {', '.join(f'{k}=excluded.{k}' for k in fields)}", (key, *fields.values()))


def titles() -> list[str]:
    """Every title that may be posted. A suggestion behind an owner's title too: it is back when the owner's is removed."""
    return [r["title"] for r in _c().execute("SELECT title FROM reel_posting WHERE title<>'' UNION "
                                             "SELECT suggested_title FROM reel_posting WHERE suggested_title<>''")]


def owner_titles() -> list[dict]:
    """What the pipeline learns from: every reel with a title of the owner's, posted ones too, newest first."""
    return [dict(r) for r in _c().execute(
        "SELECT r.key, r.title AS name, v.game, p.suggested_title AS suggested, p.title AS own FROM reel_posting p "
        "JOIN reels r ON r.key=p.reel_key JOIN reel_versions v ON v.reel_key=r.key AND v.version="
        "(SELECT MAX(version) FROM reel_versions WHERE reel_key=r.key) WHERE p.title<>'' "
        "ORDER BY r.created_at DESC, r.key DESC")]


def drop_cover(key: str, cover_id: str | None) -> None:
    """Removes a picture nobody points at. One a post used stays, to be compared later."""
    if cover_id and not _c().execute(
            "SELECT 1 FROM reel_posting WHERE reel_key=? AND cover_id=? UNION SELECT 1 FROM reel_posts p "
            "JOIN reel_post_platforms x ON x.post_id=p.id WHERE p.reel_key=? AND x.cover_id=?",
            (key, cover_id, key, cover_id)).fetchone():
        cover_path(key, cover_id).unlink(missing_ok=True)


def forget(conn, key: str) -> list[str]:
    """The reel is being deleted, in the caller's transaction (running() was called before it, so the tables exist).
    Answers the files to remove, relative to reels/. Posts stay: they say what is on the platforms."""
    p = conn.execute("SELECT cover_id FROM reel_posting WHERE reel_key=?", (key,)).fetchone()
    used = conn.execute("SELECT 1 FROM reel_posts p JOIN reel_post_platforms x ON x.post_id=p.id "
                        "WHERE p.reel_key=? AND x.cover_id=?", (key, p["cover_id"] if p else None)).fetchone()
    gone = [cover_path(key, p["cover_id"])] if p and p["cover_id"] and not used else []
    gone += [file_path(key, f["version"], f["sha256"])
             for f in conn.execute("SELECT * FROM reel_files WHERE reel_key=?", (key,))]
    conn.execute("DELETE FROM reel_posting WHERE reel_key=?", (key,))
    conn.execute("DELETE FROM reel_files WHERE reel_key=?", (key,))
    return [str(path.relative_to(ra.folder())) for path in gone]


def _stopped(post_id: int, platform: str):
    post(post_id)  # 404
    row = _platform(post_id, platform)
    if row["state"] not in ("failed", "unsure"):
        raise ra._Fail(409, "This post is not waiting for you any more", kind="state")
    return row


def mark_posted(post_id: int, platform: str, url: str | None) -> None:
    row = _stopped(post_id, platform)
    # updated_at is when the last attempt ended, the best guess at when it went out.
    _c().execute("UPDATE reel_post_platforms SET state='done', error=NULL, url=COALESCE(?, url), posted_at=?, data='{}' "
                 "WHERE post_id=? AND platform=?", (url, row["updated_at"], post_id, platform))


def retry(post_id: int, platform: str, now: float) -> None:
    _stopped(post_id, platform)
    reel = reel_view(ra._reel(post(post_id)["key"]))
    missing = [m for m in reel["missing"] if m != "held"]
    if missing:
        raise ra._Fail(409, "This reel is not ready to be posted: " + ", ".join(missing), kind="not_ready", missing=missing)
    fields = _content(platform, reel) | {"state": "running", "asking": 0, "data": "{}", "attempts": 0, "next_at": now,
                                         "started_at": now, "updated_at": now, "error": None, "warning": None,
                                         "remote_id": None, "url": None}
    _c().execute(f"UPDATE reel_post_platforms SET {', '.join(f'{k}=?' for k in fields)}, tries=tries+1 "
                 "WHERE post_id=? AND platform=?", (*fields.values(), post_id, platform))


# --- the slot decision -------------------------------------------------------------------------

def _content(platform: str, reel: dict) -> dict:
    """What is sent, kept with the post."""
    t = texts()
    tags = tags_for(reel["game"], t)
    return {"version": reel["version"], "title": title_for(platform, reel["title"], tags), "ai_made": int(reel["ai_made"]),
            "text": text_for(platform, reel["title"], t["description"], tags),
            "hashtags": json.dumps(tags, ensure_ascii=False), "cover_s": reel["cover"]["s"], "cover_x": reel["cover"]["x"],
            "cover_by": reel["cover"]["by"], "cover_id": Path(reel["cover"]["url"]).stem}


def decide(now: float) -> None:
    """Settles the slot that has come, once. No await in here, and the outcome commits together with the post."""
    s = slots()
    slot = _undecided(now, s)
    if slot is None:
        return
    from reel_review import post_common  # here, because it imports this module
    outcome, chosen, dm, on = "paused", None, None, bool(config.get("posting_enabled", False))
    # Settings can switch posting on without a login, and then every slot passes unused.
    lost = [platform for platform, a in accounts().items() if on and not a["connected"]]
    if on and connected():
        good = _left(waiting())
        at = datetime.fromtimestamp(slot, IST)
        if not is_used(slot, len(good), s):
            outcome = "unused"
        else:
            chosen = choose([r for r in good if r["ready"]], _last_game())
            titled = sum(bool(r["title"]) for r in good if r is not chosen)
            if chosen is None:
                outcome, dm = "empty", (f"No reel was ready for the {at:%H:%M} slot, so nothing was posted.",
                                        f"posting_empty:{slot:.0f}")
            else:
                outcome = "posted"
                if titled < FEW_TITLED:
                    dm = (f"Only {titled} good-to-go reels with a title are left to post.", f"posting_low:{at:%Y-%m-%d}")
    rows = [(platform, _content(platform, chosen)) for platform in PLATFORMS] if chosen else []
    notify_outbox.ensure_schema()
    with db.transaction() as conn:
        conn.execute("INSERT INTO reel_slots VALUES (?,?)", (slot, outcome))
        if chosen:
            post_id = conn.execute("INSERT INTO reel_posts (reel_key, name, game, slot_at) VALUES (?,?,?,?)",
                                   (chosen["key"], chosen["name"], chosen["game"], slot)).lastrowid
            for platform, content in rows:
                fields = content | {"post_id": post_id, "platform": platform, "state": "running", "next_at": now,
                                    "started_at": now, "updated_at": now}
                conn.execute(f"INSERT INTO reel_post_platforms ({', '.join(fields)}) VALUES (?{', ?' * (len(fields) - 1)})",
                             tuple(fields.values()))
        if dm:
            notify_outbox.enqueue("streamer", *dm, now=now)
        for platform in lost:
            post_common.tell_login_lost(platform, now)
    if outcome != "paused":
        log.info("Slot %s: %s %s", datetime.fromtimestamp(slot, IST).isoformat(), outcome, chosen["key"] if chosen else "")


# --- running a post ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Step:
    """The answer of the step function; docs/REELS.md, "For the code that talks to the platforms"."""
    state: str
    data: dict = field(default_factory=dict)
    wait_s: float = 0
    remote_id: str | None = None
    url: str | None = None
    error: str | None = None
    warning: str | None = None


_step: Callable[[str, dict, bool], Awaitable[Step]] | None = None
_tasks: dict[tuple[int, str], asyncio.Task] = {}


def set_step(fn) -> None:
    global _step
    _step = fn


def _platform(post_id: int, platform: str):
    return _c().execute("SELECT x.*, p.reel_key FROM reel_post_platforms x JOIN reel_posts p ON p.id=x.post_id "
                        "WHERE x.post_id=? AND x.platform=?", (post_id, platform)).fetchone()


def _job(row) -> dict:
    key, f = row["reel_key"], file_row(row["reel_key"], row["version"])
    return {"post_id": row["post_id"], "key": key, "version": row["version"], "title": row["title"], "text": row["text"],
            "hashtags": json.loads(row["hashtags"]), "ai_made": bool(row["ai_made"]), "data": json.loads(row["data"]),
            "file": file_path(key, f["version"], f["sha256"]), "size": f["size"], "cover": cover_path(key, row["cover_id"]),
            "cover_s": row["cover_s"]}


def _end(row, state: str, now: float, r: Step) -> None:
    platform, name = row["platform"], NAMES[row["platform"]]
    error = None if state == "done" else (r.error or f"{name} gave no reason")[:500]
    notify_outbox.ensure_schema()
    with db.transaction() as conn:
        conn.execute("UPDATE reel_post_platforms SET state=?, asking=0, data=?, remote_id=COALESCE(?, remote_id), "
                     "url=COALESCE(?, url), error=?, warning=COALESCE(?, warning), posted_at=?, updated_at=? "
                     "WHERE post_id=? AND platform=?",
                     (state, "{}" if state == "done" else json.dumps(r.data or json.loads(row["data"])), r.remote_id, r.url,
                      error, r.warning, now if state == "done" else None, now, row["post_id"], platform))
        conn.execute("DELETE FROM reel_media_tokens WHERE post_id=? AND platform=?", (row["post_id"], platform))
        if state != "done":
            what = "was not posted" if state == "failed" else "may or may not be posted. Please look there"
            notify_outbox.enqueue("streamer", f"{name}: the reel \"{row['title']}\" {what}. {error} "
                                  "Open /reels and press Posted or Try again.",
                                  f"posting:{row['post_id']}:{platform}:{row['tries']}", now=now)
    log.info("Post %s on %s: %s", row["post_id"], platform, state)


async def advance(post_id: int, platform: str, clock: Callable[[], float] = time.time) -> bool:
    """One call to the platform. True when the next one may follow at once."""
    row = _platform(post_id, platform)
    if _step is None or row is None or row["state"] != "running" or row["next_at"] > clock():
        return False
    ask, where = bool(row["asking"]), (post_id, platform)
    _c().execute("UPDATE reel_post_platforms SET asking=1 WHERE post_id=? AND platform=?", where)
    try:
        r = await _step(platform, _job(row), ask)
        if r.state not in ("running", "done", "failed", "unsure"):
            raise ValueError("unknown state")
        data = json.dumps(r.data)
    except Exception as e:  # the type only: a message can hold a link with a token in it
        now, attempts = clock(), row["attempts"] + 1
        log.warning("Post %s on %s: no answer (%s), %s of %s", post_id, platform, type(e).__name__, attempts, MAX_TRIES)
        if attempts >= MAX_TRIES:
            _end(row, "unsure", now, Step("unsure", error=f"{NAMES[platform]} did not answer."))
        else:
            _c().execute("UPDATE reel_post_platforms SET attempts=?, next_at=? WHERE post_id=? AND platform=?",
                         (attempts, now + scheduler.backoff_seconds(attempts), *where))
        return False
    now = clock()
    if r.state != "running":
        _end(row, r.state, now, r)
        return False
    if now - row["started_at"] > RUN_MAX_SECONDS:
        _end(row, "unsure", now, Step("unsure", r.data, error="It took over 6 hours."))
        return False
    # An answered question does not reset the count, or a call that always breaks would be asked about for ever.
    _c().execute("UPDATE reel_post_platforms SET asking=0, data=?, attempts=?, next_at=?, updated_at=?, "
                 "remote_id=COALESCE(?, remote_id), warning=COALESCE(?, warning) WHERE post_id=? AND platform=?",
                 (data, row["attempts"] if ask else 0, now + r.wait_s, now, r.remote_id, r.warning, *where))
    return r.wait_s <= 0


async def _drive(post_id: int, platform: str) -> None:
    try:
        while await advance(post_id, platform):
            pass
    except Exception:
        log.exception("Post %s on %s stopped; asked about at the next tick", post_id, platform)


def _clean_up(now: float) -> None:
    """Posting files 7 days after both platforms are done, and those of a version that has a newer one."""
    _c().execute("DELETE FROM reel_media_tokens WHERE expires_at<=?", (now,))
    for f in _c().execute("SELECT f.*, (SELECT MAX(version) FROM reel_versions v WHERE v.reel_key=f.reel_key) newest, "
                          "(SELECT MAX(x.posted_at) FROM reel_posts p JOIN reel_post_platforms x ON x.post_id=p.id "
                          "WHERE p.reel_key=f.reel_key) posted_at FROM reel_files f").fetchall():
        key = f["reel_key"]
        old = f["posted_at"] is not None and now - f["posted_at"] >= KEEP_FILE_SECONDS and all_done(key)
        if (old or f["version"] != f["newest"]) and not running(key):
            file_path(key, f["version"], f["sha256"]).unlink(missing_ok=True)
            _c().execute("DELETE FROM reel_files WHERE reel_key=? AND version=?", (key, f["version"]))


async def run(now: float) -> None:
    """Scheduler job, so only while the clock can be trusted. Posts run beside the loop: an upload takes minutes, and
    deletes and DMs must not wait for it."""
    decide(now)
    # Begun while the clock was ahead and since corrected: without this its waits would last until that date.
    _c().execute("UPDATE reel_post_platforms SET started_at=?, next_at=? WHERE state='running' AND started_at>?",
                 (now, now, now))
    for r in _c().execute("SELECT post_id, platform FROM reel_post_platforms WHERE state='running' AND next_at<=?",
                          (now,)).fetchall():
        where = (r["post_id"], r["platform"])
        if _step is not None and (where not in _tasks or _tasks[where].done()):
            _tasks[where] = asyncio.create_task(_drive(*where))
    _clean_up(now)


# --- Instagram's link to the cover and the speed while live ------------------------------------

def media_url(post_id: int, platform: str) -> str:
    """A link to the cover of a running post. Only its hash is kept, so a lost link is made anew."""
    token, row = secrets.token_urlsafe(32), _platform(post_id, platform)
    _c().execute("INSERT INTO reel_media_tokens VALUES (?,?,?,'cover',?)", (
        hashlib.sha256(token.encode()).hexdigest(), post_id, platform, row["started_at"] + RUN_MAX_SECONDS))
    return f"{config.get('public_base_url', '').rstrip('/')}/api/reels-media/{token}"


def media_file(token: str, now: float) -> Path | None:
    t = _c().execute("SELECT * FROM reel_media_tokens WHERE token_hash=? AND kind='cover' AND expires_at>?",
                     (hashlib.sha256(token.encode()).hexdigest(), now)).fetchone()
    row = _platform(t["post_id"], t["platform"]) if t else None
    if row is None or row["state"] != "running":
        return None
    return _job(row)["cover"]


_live = (float("-inf"), False)
_free_at = 0.0


async def pace(size: int) -> None:
    """Call before sending `size` bytes. While the stream is live, everything sent shares posting_live_mbps."""
    global _live, _free_at
    now = time.monotonic()
    if now - _live[0] >= 60:
        _live = (now, _live[1])  # first, so chunks sent meanwhile do not all ask
        _live = (now, bool(await uploader_api.live_now()))
    if _live[1]:
        now = time.monotonic()
        _free_at = max(_free_at, now) + size * 8 / (config.get("posting_live_mbps", 8) * 1e6)
        await asyncio.sleep(_free_at - now)
