"""The editor's weekly quota, per Monday-Sunday week, local time.

What is owed on a day is a *format*: a name and 1-8 items, each `{kind: short|video, game: str|None,
count, minutes}` (short = reels and clips; game None = any game). The format that applies on a day is the
quota_formats row with the newest start_date (then highest id) running that day (end_date inclusive, NULL =
until stopped); with none, the default format (meta quota_default: a JSON list of {since, name, items},
newest last, so a replaced default never rewrites the days it covered); before any default was saved, the
old quota_targets history (newest row at or before the week: `videos`, `reels`), so past weeks keep theirs.

An edit counts once it is Final and not quota_exempt, on the day its Final version was *uploaded*
(edits.final_upload_at, set by editor_store.update_edit), so a late approval never costs the editor;
removing Final removes the credit. It counts toward one item of that day's format: same kind group (NULL
kind counts as video), the item naming its game (case-insensitive) first, else the any-game item, else
none ("unmatched": it still adds minutes). A week under one format is met when every item is done; a week
whose format changed is judged by minutes (`target_minutes`: each day's format minutes / 7, summed).
A week with leave days (editor/leaves.py, live ones) is judged by minutes too, every target scaled by
(7 - leave days) / 7.
Each week stands alone (no carry-over). Tracking starts at meta quota_start_week. An excused week is
never "missed".

run() is the scheduler job for the two DMs: Friday from 18:00 to the editor while the week is behind,
Monday from 09:00 to the streamer with last week's line. Both dedupe per week, so a tick that comes late
(the Mac Mini was off) still sends once, and neither replays.
"""
import json
import math
import time
from datetime import date, timedelta

from core import db
from core.config import config
from core.logger import get_logger
from editor import editor_store as es
from editor import leaves
from editor import notify_outbox

log = get_logger(__name__)

DEFAULT_VIDEOS = 2
DEFAULT_REELS = 10
MAX_TARGET = 100
MAX_ITEMS = 8
NAME_MAX = 60
DEFAULT_MINUTES = {"short": 1, "video": 10}
FRIDAY_HOUR = 18
BAD_WEEK = "week must be a Monday, written YYYY-MM-DD"
MONDAY_HOUR = 9

_DDL = """
CREATE TABLE IF NOT EXISTS quota_targets(week TEXT PRIMARY KEY, videos INTEGER NOT NULL, reels INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS quota_excused(week TEXT PRIMARY KEY, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS quota_formats(id INTEGER PRIMARY KEY, name TEXT NOT NULL, items TEXT NOT NULL,
  start_date TEXT NOT NULL, end_date TEXT, created_at REAL NOT NULL);
"""


def _c():
    es._c()
    db.ensure(_DDL)
    db.ensure(db._META_DDL)
    return db.get()


# -- weeks: "YYYY-MM-DD" of the Monday, local time --

def week_of(ts: float) -> str:
    d = date.fromtimestamp(ts)
    return (d - timedelta(days=d.weekday())).isoformat()


def parse_week(week: str) -> str:
    """ValueError unless it is a Monday written as YYYY-MM-DD."""
    try:
        d = date.fromisoformat(str(week))
    except ValueError:
        d = None
    if d is None or d.weekday() != 0 or d.isoformat() != week:
        raise ValueError(BAD_WEEK)
    return week


def _next(week: str) -> str:
    return (date.fromisoformat(week) + timedelta(days=7)).isoformat()


def week_start_ts(week: str) -> float:
    return time.mktime(date.fromisoformat(week).timetuple())


def _day(value, what: str) -> date:
    try:
        d = date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        d = None
    if d is None or d.isoformat() != value:
        raise ValueError(f"{what} must be a date written YYYY-MM-DD")
    return d


# -- settings --

def start_week(now: float) -> str:
    _c()
    week = db.meta_get("quota_start_week")
    if not week:
        week = week_of(now)
        db.meta_set("quota_start_week", week)
    return week


def set_start_week(week: str, now: float) -> str:
    parse_week(week)
    if week > week_of(now):
        raise ValueError("The start week can't be in the future")
    _c()
    db.meta_set("quota_start_week", week)
    return week


def targets_for(week: str) -> dict:
    row = _c().execute("SELECT videos, reels FROM quota_targets WHERE week<=? ORDER BY week DESC LIMIT 1",
                       (week,)).fetchone()
    return {"videos": row["videos"], "reels": row["reels"]} if row else {"videos": DEFAULT_VIDEOS, "reels": DEFAULT_REELS}


def set_targets(videos: int, reels: int, now: float) -> dict:
    """From this week on; earlier weeks keep what they had."""
    for n in (videos, reels):
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= MAX_TARGET:
            raise ValueError(f"Targets must be whole numbers from 0 to {MAX_TARGET}")
    conn = _c()
    with db.transaction():
        conn.execute("INSERT OR REPLACE INTO quota_targets(week, videos, reels) VALUES(?,?,?)",
                     (week_of(now), videos, reels))
    # An older site's "Save targets": once a default or a format exists, the targets above no longer
    # decide anything, so the numbers become the default from today (a running format still wins).
    if _defaults() or _formats():
        set_default("Default", [{"kind": "video", "game": None, "count": videos},
                                {"kind": "short", "game": None, "count": reels}], now)
    return targets_for(week_of(now))


def set_excused(week: str, excused: bool, note: str = "") -> None:
    parse_week(week)
    conn = _c()
    with db.transaction():
        if excused:
            conn.execute("INSERT OR REPLACE INTO quota_excused(week, note) VALUES(?,?)", (week, note.strip()[:200]))
        else:
            conn.execute("DELETE FROM quota_excused WHERE week=?", (week,))


# -- formats --

def _clean_name(name) -> str:
    name = name.strip() if isinstance(name, str) else ""
    if not 1 <= len(name) <= NAME_MAX:
        raise ValueError(f"The name must be 1 to {NAME_MAX} characters")
    return name


def clean_items(items) -> list:
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError(f"A format needs 1 to {MAX_ITEMS} items")
    out = []
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("kind"), str) or it["kind"] not in DEFAULT_MINUTES:
            raise ValueError('An item\'s kind must be "short" or "video"')
        game = it.get("game")
        if game is not None and not isinstance(game, str):
            raise ValueError("An item's game must be text, or empty for any game")
        game = (game or "").strip() or None
        if game and len(game) > es.GAME_MAX:
            raise ValueError(f"The game name can be at most {es.GAME_MAX} characters")
        count = it.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= MAX_TARGET:
            raise ValueError(f"An item's count must be a whole number from 0 to {MAX_TARGET}")
        minutes = it.get("minutes")
        minutes = DEFAULT_MINUTES[it["kind"]] if minutes is None else minutes
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 0.1 <= minutes <= 120:
            raise ValueError("An item's minutes must be from 0.1 to 120")
        out.append({"kind": it["kind"], "game": game, "count": count, "minutes": minutes})
    return out


def _legacy(week: str) -> dict:
    t = targets_for(week)
    return {"format_id": None, "name": "Default", "items": [
        {"kind": "video", "game": None, "count": t["videos"], "minutes": DEFAULT_MINUTES["video"]},
        {"kind": "short", "game": None, "count": t["reels"], "minutes": DEFAULT_MINUTES["short"]}]}


def _defaults() -> list:
    _c()
    return json.loads(db.meta_get("quota_default") or "[]")


def default_format(now: float) -> dict:
    d = _defaults()
    f = d[-1] if d else _legacy(week_of(now))
    return {"name": f["name"], "items": f["items"]}


def set_default(name, items, now: float) -> dict:
    """From today on; earlier days keep the default they had."""
    entry = {"since": date.fromtimestamp(now).isoformat(), "name": _clean_name(name), "items": clean_items(items)}
    db.meta_set("quota_default", json.dumps([d for d in _defaults() if d["since"] < entry["since"]] + [entry]))
    return default_format(now)


def _formats() -> list:
    """Newest start first, then highest id: the order in which they win a day."""
    rows = [dict(r) for r in _c().execute("SELECT * FROM quota_formats ORDER BY start_date DESC, id DESC")]
    for r in rows:
        r["items"] = json.loads(r["items"])
    return rows


def _runs(f: dict, day: str) -> bool:
    return f["start_date"] <= day and (f["end_date"] is None or day <= f["end_date"])


def list_formats(now: float) -> list:
    today = date.fromtimestamp(now).isoformat()
    return [{**f, "active": _runs(f, today)} for f in _formats()]


def get_format(id: int):
    return next((f for f in _formats() if f["id"] == id), None)


def create_format(name, items, start_date, end_date, now: float) -> dict:
    name, items = _clean_name(name), clean_items(items)
    start = _day(start_date, "start_date")
    if start < date.fromtimestamp(now):
        raise ValueError("A format can't start in the past")
    end = None if end_date is None else _day(end_date, "end_date")
    if end is not None and end < start:
        raise ValueError("The end date can't be before the start date")
    conn = _c()
    with db.transaction():
        cur = conn.execute("INSERT INTO quota_formats(name, items, start_date, end_date, created_at) VALUES(?,?,?,?,?)",
                           (name, json.dumps(items), start.isoformat(), end and end.isoformat(), now))
    return get_format(cur.lastrowid)


def stop_format(id: int, day, now: float) -> None:
    """Back on whatever applies next from `day` (default today) on. Stopping on or before its start deletes it."""
    f = get_format(id)
    today = date.fromtimestamp(now)
    day = today if day is None else _day(day, "date")
    if day < today:
        raise ValueError("A format can't be stopped in the past")
    if f["end_date"] is not None and day.isoformat() > f["end_date"]:
        raise ValueError("That is after the format already ends")
    conn = _c()
    with db.transaction():
        if day.isoformat() <= f["start_date"]:
            conn.execute("DELETE FROM quota_formats WHERE id=?", (id,))
        else:
            conn.execute("UPDATE quota_formats SET end_date=? WHERE id=?", ((day - timedelta(days=1)).isoformat(), id))


def delete_format(id: int, now: float) -> None:
    if get_format(id)["start_date"] <= date.fromtimestamp(now).isoformat():
        raise ValueError("This format has already started - stop it instead")
    conn = _c()
    with db.transaction():
        conn.execute("DELETE FROM quota_formats WHERE id=?", (id,))


def _applies(day: str, formats: list, defaults: list):
    """(segment key, format) for a local YYYY-MM-DD."""
    for f in formats:
        if _runs(f, day):
            return ("f", f["id"]), {"format_id": f["id"], "name": f["name"], "items": f["items"]}
    for d in reversed(defaults):
        if d["since"] <= day:
            return ("d", d["since"]), {"format_id": None, "name": d["name"], "items": d["items"]}
    d = date.fromisoformat(day)
    return ("t",), _legacy((d - timedelta(days=d.weekday())).isoformat())


def games() -> list:
    """Every game named on an edit or a format item, case-insensitively de-duplicated (first spelling wins)."""
    names = [r[0] for r in _c().execute("SELECT game FROM edits WHERE game IS NOT NULL ORDER BY id")]
    names += [it["game"] for f in _formats() + _defaults() for it in f["items"] if it["game"]]
    seen: dict = {}
    for n in names:
        seen.setdefault(n.casefold(), n)
    return sorted(seen.values(), key=str.casefold)


# -- the table --

def _credited(since: float) -> list:
    return [dict(r) for r in _c().execute(
        "SELECT t.id, t.name, COALESCE(t.kind, 'video') AS kind, t.game, t.project_id, p.name AS project_name,"
        " t.final_upload_at FROM edits t JOIN projects p ON p.id=t.project_id"
        " WHERE t.status='final' AND t.quota_exempt=0 AND t.final_upload_at IS NOT NULL AND t.final_upload_at>=?"
        " ORDER BY t.final_upload_at", (since,)).fetchall()]


def _group(kind: str) -> str:
    return "video" if kind == "video" else "short"


def _match(edit: dict, items: list):
    """Index of the item this edit counts toward, or None."""
    group, game = _group(edit["kind"]), (edit.get("game") or "").casefold()
    same = [i for i, it in enumerate(items) if it["kind"] == group]
    exact = [i for i in same if game and (items[i]["game"] or "").casefold() == game]
    anyg = [i for i in same if items[i]["game"] is None]
    return (exact or anyg or [None])[0]


def _week(w: str, edits: list, formats: list, defaults: list, leave_days=frozenset()) -> dict:
    monday = date.fromisoformat(w)
    segs: dict = {}
    by_day: dict = {}
    minutes = 0.0
    leave_dates = []
    for i in range(7):
        day = (monday + timedelta(days=i)).isoformat()
        if day in leave_days:
            leave_dates.append(day)
        key, f = _applies(day, formats, defaults)
        seg = segs.setdefault(key, {**f, "days": 0, "items": [dict(it, done=0) for it in f["items"]]})
        seg["days"] += 1
        by_day[day] = seg
        minutes += sum(it["count"] * it["minutes"] for it in f["items"])
    done_minutes = 0.0
    for t in edits:
        seg = by_day[date.fromtimestamp(t["final_upload_at"]).isoformat()]
        i = _match(t, seg["items"])
        if i is None:
            done_minutes += DEFAULT_MINUTES[_group(t["kind"])]
        else:
            seg["items"][i]["done"] += 1
            done_minutes += seg["items"][i]["minutes"]
    segments = list(segs.values())
    leave = len(leave_dates)
    scale = (7 - leave) / 7
    for seg in segments:
        for it in seg["items"]:
            it["target"] = round(it["count"] * seg["days"] / 7 * scale)
    out = {"segments": segments, "target_minutes": round(minutes / 7 * scale, 1),
           "done_minutes": round(done_minutes, 1), "leave_days": leave, "leave_dates": leave_dates}
    if len(segments) == 1 and not leave:
        out["met"] = all(it["done"] >= it["target"] for it in segments[0]["items"])
    else:
        out["met"] = out["done_minutes"] >= out["target_minutes"]
    return out


def _sums(items: list, key: str) -> dict:
    return {"videos": sum(it[key] for it in items if it["kind"] == "video"),
            "reels": sum(it[key] for it in items if it["kind"] == "short")}


def summary(now: "float | None" = None) -> dict:
    """Every week from the start week to this one, newest first."""
    now = time.time() if now is None else now
    start, current = start_week(now), week_of(now)
    excused = {r["week"]: r["note"] for r in _c().execute("SELECT week, note FROM quota_excused").fetchall()}
    formats, defaults = _formats(), _defaults()
    leave_days = leaves.live_days(start, (date.fromisoformat(current) + timedelta(days=6)).isoformat())
    by_week: dict = {}
    for t in _credited(week_start_ts(start)):
        by_week.setdefault(week_of(t["final_upload_at"]), []).append(t)
    weeks, w = [], start
    while w <= current:
        edits = by_week.get(w, [])
        v = _week(w, edits, formats, defaults, leave_days)
        # target/done/short: the old {videos, reels} shape, for sites from before formats
        target = _sums([it for s in v["segments"] for it in s["items"]], "target")
        done = {"videos": sum(t["kind"] == "video" for t in edits),
                "reels": sum(t["kind"] in ("reel", "clip") for t in edits)}
        met = v.pop("met")
        if met:
            status = "met"
        elif w in excused:
            status = "excused"
        else:
            status = "in_progress" if w == current else "missed"
        weeks.append({"week": w, "target": target, "done": done,
                      "short": {k: max(0, target[k] - done[k]) for k in target}, **v,
                      "status": status, "note": excused.get(w, ""), "excused": w in excused, "edits": edits})
        w = _next(w)
    today = _applies(date.fromtimestamp(now).isoformat(), formats, defaults)[1]
    return {"start_week": start, "current_week": current, "week_ends_at": week_start_ts(_next(current)),
            "targets": _sums(today["items"], "count"), "formats": list_formats(now),
            "default": default_format(now), "weeks": weeks[::-1]}


# -- the DMs --

def _label(item: dict, n: int) -> str:
    base = ("clip or reel", "clips & reels") if item["kind"] == "short" else ("video", "videos")
    return (f"{item['game']} " if item["game"] else "") + base[n != 1]


def _items(wk: dict) -> list:
    return [it for s in wk["segments"] for it in s["items"]]


def _by_minutes(wk: dict) -> bool:
    return len(wk["segments"]) > 1 or bool(wk.get("leave_days"))


def _counts(wk: dict) -> str:
    n = wk.get("leave_days", 0)
    if _by_minutes(wk):
        leave = f" ({n} leave day{'' if n == 1 else 's'})" if n else ""
        return f"about {wk['done_minutes']:g} of {wk['target_minutes']:g} minutes{leave}"
    return ", ".join(f"{_label(it, 2)} {it['done']}/{it['target']}" for it in _items(wk))


def _to_go(wk: dict) -> str:
    if _by_minutes(wk):
        return f"about {max(0.0, round(wk['target_minutes'] - wk['done_minutes'], 1)):g} minutes"
    return ", ".join(f"{n} {_label(it, n)}" for it in _items(wk) if (n := max(0, it["target"] - it["done"])))


def friday_text(wk: dict, days_left: int) -> str:
    return (f"Quota this week: {_counts(wk)}. {_to_go(wk)} to go, "
            f"{days_left} day{'' if days_left == 1 else 's'} left (the week ends Sunday night).")


def monday_text(wk: dict) -> str:
    end = (date.fromisoformat(wk["week"]) + timedelta(days=6)).strftime("%d %b")
    head = f"Last week's quota ({date.fromisoformat(wk['week']).strftime('%d %b')} - {end}): {_counts(wk)}"
    if wk["status"] == "met":
        return f"{head}. Met."
    if wk["status"] == "excused":
        return f"{head}. Excused{': ' + wk['note'] if wk['note'] else ''}."
    return f"{head}. Missed by {_to_go(wk)}."


async def run(now: float) -> None:
    try:
        notify_outbox.ensure_schema()
        s = summary(now)
        lt = time.localtime(now)
        this = s["weeks"][0]
        if config.get("editor_quota_friday_reminder", True) and (lt.tm_wday > 4 or (lt.tm_wday == 4 and lt.tm_hour >= FRIDAY_HOUR)) \
                and this["status"] == "in_progress":
            days = max(1, math.ceil((s["week_ends_at"] - now) / 86400))
            notify_outbox.enqueue("editor", friday_text(this, days), f"quota_friday:{this['week']}", now)
        if config.get("editor_quota_monday_summary", True) and (lt.tm_wday > 0 or lt.tm_hour >= MONDAY_HOUR) \
                and len(s["weeks"]) > 1:
            last = s["weeks"][1]
            notify_outbox.enqueue("streamer", monday_text(last), f"quota_monday:{last['week']}", now, channel="editor")
    except Exception:
        log.exception("quota reminders failed")
