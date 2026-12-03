"""
Follower counts over time, for the desk panel's "change over 24 hours".

stream_stats hands every snapshot to update(), which stores one row per
platform at most every 10 minutes (an unknown value is never stored) and
answers the growth block of the stats payload. Rows are kept 8 days.
"""
import time

from core import db

EVERY_SECONDS = 600
KEEP_SECONDS = 8 * 86400
DAY = 86400
PLATFORMS = {"twitch": "followers", "youtube": "subscribers", "kick": "followers"}

_DDL = ("CREATE TABLE IF NOT EXISTS follower_history(platform TEXT NOT NULL, at REAL NOT NULL, value INTEGER NOT NULL, "
        "PRIMARY KEY(platform, at))")


def _growth(conn, platform: str, value: int, now: float) -> "dict | None":
    oldest = conn.execute("SELECT at, value FROM follower_history WHERE platform=? AND at>=? AND at<=? ORDER BY at LIMIT 1",
                          (platform, now - KEEP_SECONDS, now)).fetchone()
    if oldest is None:
        return None
    row = oldest
    if oldest["at"] <= now - DAY:
        # Nothing younger than 12 h: after a gap of days the closest row could be the one from minutes ago,
        # which would read as "no change today".
        row = conn.execute("SELECT at, value FROM follower_history WHERE platform=? AND at>=? AND at<=? "
                           "ORDER BY abs(at-?) LIMIT 1",
                           (platform, now - KEEP_SECONDS, now - DAY / 2, now - DAY)).fetchone()
    return {"change_24h": value - row["value"], "since": row["at"]}


def update(snapshot: dict, now: "float | None" = None) -> dict:
    """Stores the snapshot's known counts when due; returns {platform: {change_24h, since} or None}."""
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
