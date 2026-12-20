"""Recommended reels: reference videos the streamer adds for the editor, with real playback tracking.

Kinds: 'youtube' (a link, played through the YouTube IFrame API), 'file' (a video uploaded browser to Drive)
and 'instagram' (a link only, played in Instagram's own embed). The hub never downloads from Instagram.

Proof of watching, youtube and file: the site reports the intervals its player actually played while the page
was visible; the union of the editor's intervals over the duration is `watched_pct`, and 90% makes the reel
watched (seeking to the end adds nothing). Instagram's embed reports nothing, so for it the site reports
whether the editor clicked into the player (`play_pressed`) and the seconds the reel was open and visible
(`visible_s`); watched = play pressed and visible_s >= 90% of the length, which the hub reads once on create
by opening the reel's embed page in its browser (`reel_length`), else the streamer types it. That is time on
screen, not proof of attention. The streamer's plays are ignored. The editor may archive a reel or put it in
a folder (one free-typed name per reel, matched case-insensitively) only once watched; only the streamer deletes. A file's delete is a Drive DELETE (404 = done) retried with backoff by run_due.
A reel's length never comes from the editor: a link needs it on create (Instagram read by the hub or typed, YouTube
typed), a file takes Drive's videoMediaMetadata at complete (else the length the streamer's upload form sent), and
only the streamer's progress reports may raise it. With no stored length nothing counts as watched.
The UI is stream-site components/editor/RecommendedView.tsx (branch editor-refs), which calls /view and /folder and
renders the Instagram embed.
"""
import asyncio
import json
import math
import re
import time
from urllib.parse import parse_qs, urlsplit

from core import db
from core import scheduler
from core.config import config
from core.logger import get_logger
from editor import editor_service as svc
from editor import editor_store as es
from editor import gdrive
from editor import gdrive_oauth

log = get_logger("References")

KINDS = ("file", "youtube", "instagram")
STATUSES = ("live", "archived")
WATCHED_PCT = 0.9
MAX_BYTES = 500 * 1024 * 1024
MAX_TAGS = 10
TAG_MAX = 30
TITLE_MAX = 120
MAX_INTERVALS = 500
WATCH_FIRST = "Watch the whole reel first"
ONLY_STREAMER = "Only the streamer can do this."
FOLDER_MAX = 40
GONE = "No such reference reel"
TYPE_LENGTH = "Could not read this reel's length: type it in seconds"
VIEW_CAP_S = 30  # most visible seconds one /view call may add
LENGTH_TIMEOUT = 60
_LENGTH_JS = """(() => { const v = document.querySelector('video');
  if (!v) return 0; if (!(v.duration > 0)) { v.preload = 'metadata'; v.muted = true; v.load(); }
  return isFinite(v.duration) && v.duration > 0 ? v.duration : 0; })()"""
FOLDER_KEY = "gdrive_recommended"  # "Recommended" under "DualBladeX Editor"

_DDL = """
CREATE TABLE IF NOT EXISTS editor_refs(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('file','youtube','instagram')),
  title TEXT NOT NULL, source_url TEXT, game TEXT, tags TEXT NOT NULL DEFAULT '[]',
  url TEXT, drive_file_id TEXT, size INTEGER, mime TEXT, duration_s REAL,
  added_by TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('uploading','live','archived','deleting','deleted')),
  watched_at REAL, watched_s REAL, played TEXT NOT NULL DEFAULT '[]', last_played_at REAL,
  play_pressed INTEGER NOT NULL DEFAULT 0, visible_s REAL NOT NULL DEFAULT 0, last_view_at REAL,
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL, last_error TEXT);
"""

_YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_IG_ID = re.compile(r"[A-Za-z0-9_-]{5,64}")


def _c():
    es._c()  # record_event writes events inside our transactions
    db.ensure(_DDL)
    conn = db.get()
    if "folder" not in {r["name"] for r in conn.execute("PRAGMA table_info(editor_refs)")}:
        db.ensure("ALTER TABLE editor_refs ADD COLUMN folder TEXT;")
    return conn


def normalise_link(url) -> "tuple[str, str]":
    """(kind, canonical url) for a YouTube or Instagram reel link; ValueError for anything else."""
    bad = ValueError("Only a YouTube link (youtube.com/shorts/, youtu.be/, youtube.com/watch?v=)"
                     " or an Instagram reel link (instagram.com/reel/)")
    if not isinstance(url, str) or len(url) > 500:
        raise bad
    try:
        u = urlsplit(url.strip())
        host = (u.hostname or "").lower()
        port = u.port
    except ValueError:
        raise bad
    if u.scheme != "https" or u.username or u.password or port is not None:
        raise bad
    parts = [p for p in u.path.split("/") if p]
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if len(parts) == 2 and parts[0] == "shorts":
            vid = parts[1]
        elif parts == ["watch"]:
            vid = (parse_qs(u.query).get("v") or [""])[0]
        else:
            raise bad
    elif host == "youtu.be" and len(parts) == 1:
        vid = parts[0]
    elif host in ("instagram.com", "www.instagram.com") and len(parts) == 2 and parts[0] in ("reel", "reels"):
        if not _IG_ID.fullmatch(parts[1]):
            raise bad
        return "instagram", f"https://www.instagram.com/reel/{parts[1]}/"
    else:
        raise bad
    if not _YT_ID.fullmatch(vid):
        raise bad
    return "youtube", f"https://www.youtube.com/watch?v={vid}"


def _title(v) -> str:
    if not isinstance(v, str) or not v.strip() or len(v.strip()) > TITLE_MAX:
        raise ValueError(f"title must be 1-{TITLE_MAX} characters")
    return v.strip()


def _game(v) -> "str | None":
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if not isinstance(v, str) or len(v.strip()) > es.GAME_MAX:
        raise ValueError(f"game must be at most {es.GAME_MAX} characters")
    return v.strip()


def _tags(v) -> list:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(t, str) for t in v):
        raise ValueError("tags must be a list of words")
    out = list(dict.fromkeys(t.strip().lower() for t in v if t.strip()))
    if len(out) > MAX_TAGS or any(len(t) > TAG_MAX for t in out):
        raise ValueError(f"At most {MAX_TAGS} tags of up to {TAG_MAX} characters")
    return out


def _duration(v) -> "float | None":
    if v is None:
        return None
    v = _num(v, "duration_s must be a number of seconds")
    if not 0 < v <= 86400:
        raise ValueError("duration_s must be a number of seconds")
    return v


def _num(v, msg) -> float:
    """A finite float from an int or float; ValueError otherwise (10**400 overflows float() and isfinite())."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(msg)
    try:
        v = float(v)
    except (OverflowError, ValueError):
        raise ValueError(msg)
    if not math.isfinite(v):
        raise ValueError(msg)
    return v


def _view(r: dict) -> dict:
    r = dict(r)
    r["watched_pct"] = _pct(r)
    r["play_pressed"] = bool(r["play_pressed"])
    for k in ("played", "attempts", "next_attempt_at", "last_error", "size", "mime", "last_view_at"):
        r.pop(k, None)
    r["tags"] = json.loads(r["tags"])
    r["first_seen_at"] = r["watched_at"]  # when it first reached WATCHED_PCT
    return r


def get_row(rid) -> "dict | None":
    _c()
    return es._one("SELECT * FROM editor_refs WHERE id=?", (rid,))


def get(rid) -> "dict | None":
    """The ref as the site sees it; None when missing, still uploading, or deleted."""
    r = get_row(rid)
    return _view(r) if r and r["status"] in ("live", "archived", "deleting") else None


def _added(actor, title, now) -> None:
    es.record_event(actor, "ref_added", f"{actor} added a reference reel: {title}", now=now)


def create_link(actor, url, title, game=None, tags=None, duration_s=None, now=None) -> dict:
    now = time.time() if now is None else now
    kind, url = normalise_link(url)
    title, game, tags, duration_s = _title(title), _game(game), _tags(tags), _duration(duration_s)
    if duration_s is None:  # every link kind; only a file can read its length from Drive
        raise ValueError(TYPE_LENGTH)
    conn = _c()
    with db.transaction():
        rid = conn.execute(
            "INSERT INTO editor_refs(kind, title, game, tags, url, duration_s, added_by, created_at, updated_at,"
            " status) VALUES(?,?,?,?,?,?,?,?,?,'live')",
            (kind, title, game, json.dumps(tags), url, duration_s, actor, now, now)).lastrowid
        _added(actor, title, now)
    return get(rid)


async def reel_length(url) -> "float | None":
    """An Instagram reel's length in seconds, read by opening its public embed page in the hub's browser (headless
    nodriver, no login, cookies never read) and asking the <video>. None when there is no browser, Instagram shows
    no video (a login wall) or it takes over LENGTH_TIMEOUT."""
    from flats import browser
    if config.get("flats_browser", "off") != "nodriver" or not browser.usable():
        return None
    session = None
    try:
        async with asyncio.timeout(LENGTH_TIMEOUT):
            session = await browser._Nodriver.launch(None, headless=True)
            tab = await session.browser.get(url.rstrip("/") + "/embed/")
            for _ in range(30):
                await tab.sleep(1)
                d = await tab.evaluate(_LENGTH_JS)
                if isinstance(d, (int, float)) and 0 < d <= 86400:
                    return float(d)
    except Exception as e:
        log.info("reel length not read: %s", type(e).__name__)
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass
    return None


async def create_link_reading_length(actor, url, title, game=None, tags=None, duration_s=None) -> dict:
    """create_link, first reading an Instagram reel's length when none was typed."""
    kind, canon = normalise_link(url)
    if kind == "instagram" and duration_s is None:
        _title(title)  # a bad title is refused before the browser starts
        duration_s = await reel_length(canon)
    return create_link(actor, url, title, game, tags, duration_s)


def create_upload(actor, title, size, mime, source_url=None, game=None, tags=None, duration_s=None,
                  now=None) -> dict:
    """The row for a file upload (status 'uploading'); live once complete() checks Drive's file."""
    now = time.time() if now is None else now
    kind = "file"
    if source_url is not None:
        raise ValueError("An Instagram reel is added by its link alone")
    if (not isinstance(mime, str) or not mime.startswith("video/") or isinstance(size, bool)
            or not isinstance(size, int) or not 0 < size <= MAX_BYTES):
        raise ValueError("A video file up to 500 MB")
    title, game, tags, duration_s = _title(title), _game(game), _tags(tags), _duration(duration_s)
    conn = _c()
    with db.transaction():
        rid = conn.execute(
            "INSERT INTO editor_refs(kind, title, source_url, game, tags, size, mime, duration_s, added_by,"
            " created_at, updated_at, status) VALUES(?,?,?,?,?,?,?,?,?,?,?,'uploading')",
            (kind, title, source_url, game, json.dumps(tags), size, mime, duration_s, actor, now, now)).lastrowid
    return get_row(rid)


def forget(rid) -> None:
    """The Drive session could not be made. Kept as 'deleted', not removed, so its id is never reused."""
    with db.transaction() as conn:
        conn.execute("UPDATE editor_refs SET status='deleted' WHERE id=? AND status='uploading'", (rid,))


async def _folder() -> str:
    async with gdrive_oauth._folder_lock:
        fid = db.meta_get(FOLDER_KEY)
        if not fid:
            root = db.meta_get("gdrive_root") or (await gdrive_oauth.ensure_layout_locked())["gdrive_root"]
            fid = await gdrive.create_folder("Recommended", root)
            db.meta_set(FOLDER_KEY, fid)
        return fid


async def start_upload(actor, title, size, mime, source_url=None, game=None, tags=None, duration_s=None) -> dict:
    """{id, upload_url}: a resumable Drive session in the Recommended folder; bytes go browser to Google."""
    r = create_upload(actor, title, size, mime, source_url, game, tags, duration_s)  # invisible until complete
    try:
        url = await gdrive.start_resumable_upload(r["title"], await _folder(), size, mime, {"ref_id": str(r["id"])},
                                                  config.get("public_base_url") or None)
    except BaseException:
        forget(r["id"])
        raise
    return {"id": r["id"], "upload_url": url}


async def complete(rid, file_id, actor) -> dict:
    """Checks Drive's file is this upload (folder, appProperties, size, type), then shares it with the editor."""
    r = get_row(rid)
    if r is None or r["status"] == "deleted":
        raise ValueError(GONE)
    if r["status"] != "uploading":
        return get(rid)
    f = await gdrive.get_file(file_id)
    own = f.get("appProperties", {}).get("ref_id") == str(rid)
    if (db.meta_get(FOLDER_KEY) not in f.get("parents", []) or not own
            or f.get("size") != r["size"] or f.get("mimeType") != r["mime"]):
        if own:  # only this upload's own file: any other id is refused untouched
            await gdrive.delete_file(file_id)
        with db.transaction() as conn:
            conn.execute("UPDATE editor_refs SET status='deleted' WHERE id=? AND status='uploading'", (rid,))
        raise ValueError("That file is not this reel's upload")
    email = config.get("editor_google_email", "")
    if email:
        try:
            await gdrive.share_with(file_id, email, "reader")
        except Exception as e:
            log.warning(f"could not share reference reel {rid} with the editor: {e}")
    return mark_uploaded(rid, file_id, actor, duration_s=_drive_length(f))


def _drive_length(f) -> "float | None":
    """Drive's own reading of the video's length; None while Drive has not processed it."""
    try:
        return _duration(int((f.get("videoMediaMetadata") or {}).get("durationMillis")) / 1000)
    except (TypeError, ValueError, OverflowError):
        return None


async def media_link(rid, role) -> dict:
    r = get(rid)
    if r is None or r["status"] == "deleting" or not r["drive_file_id"]:
        raise svc.Unavailable(404, "This reel has no file to play")
    await svc._share_with_editor(role, r["drive_file_id"])
    return {"url": f"{gdrive.API}/files/{r['drive_file_id']}?alt=media", **await svc._credentials(role)}


def mark_uploaded(rid, file_id, actor, now=None, duration_s=None) -> dict:
    """duration_s (Drive's) wins over the length the upload form sent."""
    now = time.time() if now is None else now
    conn = _c()
    with db.transaction():
        if conn.execute("UPDATE editor_refs SET status='live', drive_file_id=?, updated_at=?,"
                        " duration_s=COALESCE(?, duration_s) WHERE id=? AND status='uploading'",
                        (file_id, now, duration_s, rid)).rowcount:
            _added(actor, get_row(rid)["title"], now)
    return get(rid)


def update(rid, *, title=None, game=..., tags=None, now=None) -> dict:
    now = time.time() if now is None else now
    if get(rid) is None:
        raise ValueError(GONE)
    cols = {}
    if title is not None:
        cols["title"] = _title(title)
    if game is not ...:
        cols["game"] = _game(game)
    if tags is not None:
        cols["tags"] = json.dumps(_tags(tags))
    if cols:
        with db.transaction() as conn:
            conn.execute(f"UPDATE editor_refs SET {', '.join(f'{k}=?' for k in cols)}, updated_at=? WHERE id=?",
                         (*cols.values(), now, rid))
    return get(rid)


def _merge(intervals) -> list:
    out: list = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _pct(r) -> float:
    d = r["duration_s"]
    if not d:
        return 0.0
    if r["kind"] == "instagram" and not r["drive_file_id"]:  # an uploaded file counts what was played
        return min(1.0, (r["visible_s"] or 0) / d) if r["play_pressed"] else 0.0
    covered = sum(max(0.0, min(b, d) - a) for a, b in json.loads(r["played"]) if a < d)
    return min(1.0, covered / d)


def _intervals(played) -> list:
    if not isinstance(played, list) or len(played) > MAX_INTERVALS:
        raise ValueError(f"played must be a list of at most {MAX_INTERVALS} [start_s, end_s] pairs")
    out = []
    for p in played:
        msg = "Each played entry must be [start_s, end_s] with 0 <= start_s <= end_s"
        if not isinstance(p, list) or len(p) != 2:
            raise ValueError(msg)
        a, b = _num(p[0], msg), _num(p[1], msg)
        if not 0 <= a <= b <= 86400:
            raise ValueError(msg)
        if b > a:
            out.append([a, b])
    return out


def record_progress(rid, role, played, duration_s=None, now=None) -> dict:
    """Only the editor's plays count. Only the streamer's reported duration is kept, and it can only raise the
    stored one: an editor-sent length could make a one-second play count as the whole reel."""
    now = time.time() if now is None else now
    intervals = _intervals(played)
    duration_s = _duration(duration_s) if role == "admin" else None
    _c()
    with db.transaction() as conn:
        r = get_row(rid)
        if r is None or r["status"] not in ("live", "archived"):
            raise ValueError(GONE)
        if r["kind"] == "instagram" and not r["drive_file_id"]:
            raise ValueError("Instagram reels report views, not played intervals")
        dur = max(r["duration_s"] or 0, duration_s or 0) or None
        if role == "editor" and intervals:
            merged = _merge(json.loads(r["played"]) + intervals)
            watched_s = max(r["watched_s"] or 0, max(b for _, b in intervals))
            conn.execute("UPDATE editor_refs SET played=?, watched_s=?, last_played_at=?, duration_s=? WHERE id=?",
                         (json.dumps(merged), watched_s, now, dur, rid))
        elif dur != r["duration_s"]:
            conn.execute("UPDATE editor_refs SET duration_s=? WHERE id=?", (dur, rid))
        r = get_row(rid)
        if r["watched_at"] is None and _pct(r) >= WATCHED_PCT:
            conn.execute("UPDATE editor_refs SET watched_at=? WHERE id=?", (now, rid))
    return get(rid)


def record_view(rid, role, play_pressed, visible_s, now=None) -> dict:
    """Instagram reels: the editor clicked into the embed (play_pressed) and the seconds it was open and visible.
    One call adds at most VIEW_CAP_S and no more than the time since the previous call plus 5 s, so a burst of
    calls cannot add up time that did not pass."""
    now = time.time() if now is None else now
    if not isinstance(play_pressed, bool):
        raise ValueError("play_pressed must be true or false")
    visible_s = _num(visible_s, "visible_s must be a number of seconds")
    if visible_s < 0:
        raise ValueError("visible_s must be a number of seconds")
    _c()
    with db.transaction() as conn:
        r = get_row(rid)
        if r is None or r["status"] not in ("live", "archived"):
            raise ValueError(GONE)
        if r["kind"] != "instagram" or r["drive_file_id"]:
            raise ValueError("Only Instagram reels report views; others report what was played")
        if role == "editor":
            cap = VIEW_CAP_S if r["last_view_at"] is None else min(VIEW_CAP_S, max(0.0, now - r["last_view_at"]) + 5)
            conn.execute("UPDATE editor_refs SET play_pressed=MAX(play_pressed, ?), visible_s=visible_s+?,"
                         " last_view_at=?, last_played_at=? WHERE id=?",
                         (int(play_pressed), min(float(visible_s), cap), now, now, rid))
            r = get_row(rid)
            if r["watched_at"] is None and _pct(r) >= WATCHED_PCT:
                conn.execute("UPDATE editor_refs SET watched_at=? WHERE id=?", (now, rid))
    return get(rid)


def _may_change(r, role) -> None:
    if role != "admin" and r["watched_at"] is None:
        raise PermissionError(WATCH_FIRST)


def _folder_name(v) -> "str | None":
    if v is None:
        return None
    if not isinstance(v, str) or not 1 <= len(v.strip()) <= FOLDER_MAX:
        raise ValueError(f"folder must be 1-{FOLDER_MAX} characters, or null")
    v = v.strip()
    seen = es._one("SELECT folder FROM editor_refs WHERE lower(folder)=lower(?) AND status IN ('live','archived')"
                   " ORDER BY updated_at, id LIMIT 1", (v,))
    return seen["folder"] if seen else v  # the first spelling seen wins


def set_folder(rid, role, folder, now=None) -> dict:
    now = time.time() if now is None else now
    r = get(rid)
    if r is None or r["status"] == "deleting":
        raise ValueError(GONE)
    _may_change(r, role)
    folder = _folder_name(folder)
    with db.transaction() as conn:
        conn.execute("UPDATE editor_refs SET folder=?, updated_at=? WHERE id=? AND status IN ('live','archived')",
                     (folder, now, rid))
    return get(rid)


def folders() -> list:
    """[{name, count}] over live refs, by name."""
    _c()
    return [{"name": r["folder"], "count": r["n"]} for r in es._all(
        "SELECT folder, COUNT(*) AS n FROM editor_refs WHERE status='live' AND folder IS NOT NULL"
        " GROUP BY lower(folder) ORDER BY lower(folder)", ())]


def set_archived(rid, role, archived: bool, now=None) -> dict:
    now = time.time() if now is None else now
    r = get(rid)
    if r is None or r["status"] == "deleting":
        raise ValueError(GONE)
    _may_change(r, role)
    with db.transaction() as conn:
        conn.execute("UPDATE editor_refs SET status=?, updated_at=? WHERE id=? AND status IN ('live','archived')",
                     ("archived" if archived else "live", now, rid))
    return get(rid)


async def delete(rid, role, now=None) -> None:
    """Permanent. A link is gone at once; a file waits for Drive (retried by run_due until Drive agrees)."""
    now = time.time() if now is None else now
    r = get(rid)
    if r is None or r["status"] == "deleting":
        raise ValueError(GONE)
    if role != "admin":
        raise PermissionError(ONLY_STREAMER)
    with db.transaction() as conn:
        conn.execute("UPDATE editor_refs SET status=?, updated_at=?, next_attempt_at=? WHERE id=?",
                     ("deleting" if r["drive_file_id"] else "deleted", now, now, rid))
    if r["drive_file_id"]:
        await _delete_file(get_row(rid), now)


async def _delete_file(r, now) -> None:
    try:
        await gdrive.delete_file(r["drive_file_id"])  # outside any transaction; a 404 counts as done
    except Exception as e:
        if not isinstance(e, (gdrive.DriveNotConnected, gdrive.DriveError)):
            log.exception("Unexpected error deleting reference reel %s", r["id"])
        with db.transaction() as conn:
            conn.execute("UPDATE editor_refs SET attempts=attempts+1, next_attempt_at=?, last_error=? WHERE id=?",
                         (now + scheduler.backoff_seconds(r["attempts"]), type(e).__name__, r["id"]))
        return
    with db.transaction() as conn:
        conn.execute("UPDATE editor_refs SET status='deleted', last_error=NULL WHERE id=? AND status='deleting'",
                     (r["id"],))


async def run_due(now: float) -> None:
    """Scheduler job: retries file deletes Drive has not confirmed. Never raises."""
    try:
        rows = _c().execute("SELECT * FROM editor_refs WHERE status='deleting' AND next_attempt_at<=?",
                            (now,)).fetchall()
    except Exception:
        log.exception("Could not read due reference deletes")
        return
    for r in rows:
        try:
            await _delete_file(dict(r), now)
        except Exception:
            log.exception("Reference delete %s failed", r["id"])


def _rows(statuses) -> list:
    _c()
    return [_view(r) for r in es._all(
        f"SELECT * FROM editor_refs WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY created_at DESC, id DESC",
        tuple(statuses))]


def _matches(r, q) -> bool:
    return (q in r["title"].lower() or q in (r["game"] or "").lower() or q in (r["folder"] or "").lower()
            or any(q in t for t in r["tags"]))


def list_refs(q="", game="", tag="", status="live", folder="") -> list:
    """q matches title, game, folder or a tag (case-insensitive substring); game, tag and folder are exact
    (case-insensitive)."""
    if status not in STATUSES:
        raise ValueError("status must be live or archived")
    q, game, tag, folder = ((x or "").strip().lower() for x in (q, game, tag, folder))
    # ponytail: filtered in Python; a few hundred refs at most. Move to SQL if that ever stops being true.
    return [r for r in _rows((status,))
            if (not q or _matches(r, q)) and (not game or (r["game"] or "").lower() == game)
            and (not tag or tag in r["tags"]) and (not folder or (r["folder"] or "").lower() == folder)]


def search(query, limit=50) -> list:
    """Site search hits (kind 'reference') over live and archived refs."""
    q = (query or "").strip().lower()
    if not q:
        return []
    return [{"kind": "reference", "ref_id": r["id"], "comment_id": None, "snippet": r["title"],
             "status": r["status"]} for r in _rows(STATUSES) if _matches(r, q)][:limit]
