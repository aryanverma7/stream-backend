"""
Follower counts over time, for the desk panel's "change today" (local midnight to midnight).

stream_stats hands every snapshot to update(), which stores one row per
platform at most every 10 minutes (an unknown value is never stored) and
answers the growth block of the stats payload. Rows are kept 8 days.
"""
import time

from core import db

EVERY_SECONDS = 600
KEEP_SECONDS = 8 * 86400
PLATFORMS = {"twitch": "followers", "youtube": "subscribers", "kick": "followers"}

_DDL = ("CREATE TABLE IF NOT EXISTS follower_history(platform TEXT NOT NULL, at REAL NOT NULL, value INTEGER NOT NULL, "
        "PRIMARY KEY(platform, at))")


def day_start(now: float) -> float:
    """Local midnight at the start of now's day."""
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def _growth(conn, platform: str, value: int, now: float) -> "dict | None":
    midnight = day_start(now)
    row = conn.execute("SELECT at, value FROM follower_history WHERE platform=? AND at>=? AND at<=? ORDER BY at DESC LIMIT 1",
                       (platform, now - KEEP_SECONDS, midnight)).fetchone()
    if row is None:  # the history starts today
        row = conn.execute("SELECT at, value FROM follower_history WHERE platform=? AND at>? AND at<=? ORDER BY at LIMIT 1",
                           (platform, midnight, now)).fetchone()
    return None if row is None else {"change_today": value - row["value"], "since": row["at"]}


def update(snapshot: dict, now: "float | None" = None) -> dict:
    """Stores the snapshot's known counts when due; returns {platform: {change_today, since} or None}."""
    now = time.time() if now is None else now
    db.ensure(_DDL)
    conn = db.get()
    growth: dict = {}
    for platform, field in PLATFORMS.items():
        value = (snapshot.get(platform) or {}).get(field)
        if not isinstance(value, int) or isinstance(value, bool):
            growth[platform] = None
            continue
        growth[platform] = _growth(conn, platform, value, now)
        # at<=now: rows written while the clock was ahead must not stop recording once it is corrected.
        last = conn.execute("SELECT max(at) AS at FROM follower_history WHERE platform=? AND at<=?",
                            (platform, now)).fetchone()["at"]
        if last is None or now - last >= EVERY_SECONDS:
            with db.transaction():
                conn.execute("INSERT INTO follower_history(platform, at, value) VALUES(?, ?, ?)", (platform, now, value))
                conn.execute("DELETE FROM follower_history WHERE at<?", (now - KEEP_SECONDS,))
    return growth
