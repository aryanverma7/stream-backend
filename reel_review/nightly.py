"""TEMPORARY, only while the retention experiments run: the numbers of every posted reel, each night. How to remove it: "Nightly
numbers (temporary)" in docs/REELS.md.

Every night from 23:00 (India) each `done` post of any age gets one reel_nightly row: YouTube's public counts, Instagram's
insights. Until 05:00 what is not there yet is asked again every hour, still for the evening's day; after that it stays missing.
In `values` null is what the platform refused or does not show; a name that is not there got no answer.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from core import db
from core.logger import get_logger
from reel_review import post_common as pc
from reel_review import post_stats, posting

log = get_logger("ReelStats")

NIGHT_FROM, NIGHT_TO = 23, 5  # hours
BATCH = 50  # the most ids videos.list takes
SILENT_MOST = 3  # posts in a row without any answer: the platform is down, so the rest waits for the next hour

_DDL = """
CREATE TABLE IF NOT EXISTS reel_nightly (
    day TEXT NOT NULL, post_id INTEGER NOT NULL REFERENCES reel_posts(id), platform TEXT NOT NULL,
    taken_at REAL NOT NULL, "values" TEXT NOT NULL, PRIMARY KEY (day, post_id, platform)
);
"""

_asked: dict[str, float] = {}  # platform: when it was last asked


def _c():
    posting._c()
    db.ensure(_DDL)
    return db.get()


def view(post_id: int, platform: str) -> list[dict]:
    return [{"day": r["day"], "taken_at": r["taken_at"], "values": json.loads(r["values"])} for r in _c().execute(
        "SELECT * FROM reel_nightly WHERE post_id=? AND platform=? ORDER BY day", (post_id, platform))]


def _evening(now: float) -> datetime | None:
    """The midnight that began the day whose night it is; None outside 23:00 to 05:00."""
    t = datetime.fromtimestamp(now, posting.IST)
    if NIGHT_TO <= t.hour < NIGHT_FROM:
        return None
    return (t - timedelta(hours=NIGHT_TO)).replace(hour=0, minute=0, second=0, microsecond=0)


def _keep(day: str, r, values: dict, now: float) -> None:
    _c().execute("INSERT OR REPLACE INTO reel_nightly (day, post_id, platform, taken_at, \"values\") VALUES (?,?,?,?,?)",
                 (day, r["post_id"], r["platform"], now, json.dumps(values)))


async def _youtube(day: str, rows: list, now: float) -> None:
    todo = [(r, remote) for r in rows if r["so_far"] is None and (remote := await post_stats._remote_id(r))]
    for i in range(0, len(todo), BATCH):
        part = todo[i:i + BATCH]
        live = await post_stats._live([remote for _, remote in part])
        for r, remote in part:
            got = post_stats._counts(live.get(remote, {}))
            if "views" in got:
                _keep(day, r, dict.fromkeys(post_stats.LIVE) | got, now)


async def _instagram(day: str, rows: list, now: float) -> None:
    names, silent = post_stats.NAMES["instagram"], 0
    for r in rows:
        so_far = json.loads(r["so_far"] or "{}")
        todo = [n for n in names if n not in so_far]
        if not todo or not (remote := await post_stats._remote_id(r)):
            continue
        answers = await post_stats._instagram(remote, r["posted_at"], now, todo)
        silent = 0 if answers else silent + 1
        if silent == SILENT_MOST:
            return
        values = so_far | {k: v for raw, got in answers.values() for k, v in got.items() if v is not None or "refused" in raw}
        # Only refusals, while the rest gave no answer, are no numbers of this night.
        if values != so_far and (len(values) == len(names) or any(v is not None for v in values.values())):
            _keep(day, r, values, now)


_ASK = {"youtube": _youtube, "instagram": _instagram}


async def work(now: float) -> None:
    if (evening := _evening(now)) is None:
        return
    day = f"{evening:%Y-%m-%d}"
    for platform, ask in _ASK.items():
        if 0 <= now - _asked.get(platform, float("-inf")) < post_stats.ASK_EVERY_S:
            continue
        _asked[platform] = now
        rows = _c().execute(  # what was posted after midnight belongs to the next day
            "SELECT x.post_id, x.platform, x.remote_id, x.url, x.posted_at, n.\"values\" AS so_far FROM reel_post_platforms x "
            "LEFT JOIN reel_nightly n ON n.day=? AND n.post_id=x.post_id AND n.platform=x.platform "
            "WHERE x.state='done' AND x.platform=? AND x.posted_at<? ORDER BY x.post_id DESC",
            (day, platform, (evening + timedelta(days=1)).timestamp())).fetchall()
        try:
            await ask(day, rows, now)
        except pc.LoginLost:
            pc.tell_login_lost(platform, now)
        except Exception as e:  # the type only: a message can hold an address with a token in it
            log.warning("No nightly statistics on %s (%s)", platform, type(e).__name__)
