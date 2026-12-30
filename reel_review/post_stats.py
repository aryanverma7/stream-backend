"""Statistics of posted reels: a snapshot 48 h, 96 h, 7 days and 28 days after each post, and Instagram's weekly login refresh.

Pages this was written from (read 2026-12-30):
- https://developers.google.com/youtube/analytics/reference/reports/query , which reports exist:
  https://developers.google.com/youtube/analytics/channel_reports , 48 to 72 hours late, days in Pacific time:
  https://developers.google.com/youtube/analytics/data_model
- https://developers.facebook.com/docs/instagram-platform/reference/instagram-media/insights : up to 48 hours late, no retention
  curve; it says `reposts` is not for this kind of login and `follows` not for reels, so each is asked alone and may be refused

One reel_stats row per post, platform and age. `raw` is {"open": bool, "reports": {name: answer or {"refused": why}}}. A report
that gave a value for everything, or was refused, is settled; the others are asked again every hour for 24 hours. What a
platform did not say is null.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone

from core.logger import get_logger
from reel_review import post_common as pc
from reel_review import post_instagram, post_youtube, posting

log = get_logger("ReelStats")

ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
AGES = (48, 96, 168, 672)
ASK_FOR_S, ASK_EVERY_S = 24 * 3600, 3600
PACIFIC = timezone(timedelta(hours=-8))  # an hour off in summer, which only matters around midnight

TOTALS = ("views", "engagedViews", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage", "likes", "dislikes",
          "comments", "shares", "subscribersGained", "subscribersLost", "videosAddedToPlaylists")
_SPLIT = "views,engagedViews,estimatedMinutesWatched"
# value's name: (dimensions, metrics, metrics to ask for when those are refused)
REPORTS = {
    "retention": ("elapsedVideoTimeRatio", "audienceWatchRatio,relativeRetentionPerformance,startedWatching,stoppedWatching,"
                  "totalSegmentImpressions", "audienceWatchRatio,relativeRetentionPerformance"),
    "traffic_sources": ("insightTrafficSourceType", _SPLIT, None),
    "countries": ("country", _SPLIT, None),
    "devices": ("deviceType", _SPLIT, None),
    "subscribed_status": ("subscribedStatus", _SPLIT, None),
    "age_gender": ("ageGroup,gender", "viewerPercentage", None),
}
INSIGHTS = ("views", "reach", "likes", "comments", "shares", "saved", "total_interactions", "ig_reels_avg_watch_time",
            "ig_reels_video_view_total_time", "reels_skip_rate")
ALONE = ("reposts", "follows")
NAMES = {"youtube": (*TOTALS, *REPORTS), "instagram": (*INSIGHTS, *ALONE)}

_task: asyncio.Task | None = None
_failed: dict[str, float] = {}  # platform: when it last could not be asked at all


# --- asking: each answers {report: (raw, values)}; a report without an answer is left out ------

def _refused(e: pc.Refused, names) -> tuple[dict, dict]:
    return {"refused": str(e)}, dict.fromkeys(names)


def _rows(got: dict) -> list[dict]:
    names = [c.get("name") for c in got.get("columnHeaders") or []]
    return [dict(zip(names, row)) for row in got.get("rows") or []]


async def _youtube(video: str, posted_at: float, until: float, todo) -> dict:
    out, days = {}, {"startDate": f"{datetime.fromtimestamp(posted_at, PACIFIC) - timedelta(days=1):%Y-%m-%d}",
                     "endDate": f"{datetime.fromtimestamp(until, PACIFIC):%Y-%m-%d}"}

    async def report(metrics: str, dimensions: str = "") -> dict:
        extra = {"dimensions": dimensions} if dimensions else {}
        return (await post_youtube.call("GET", ANALYTICS, params={
            "ids": "channel==MINE", "metrics": metrics, "filters": f"video=={video}", **days, **extra}))[1]

    async def one(name: str) -> tuple[dict, dict]:
        if name == "totals":
            got = await report(",".join(TOTALS))
            row = (_rows(got) or [{}])[0]
            return got, {k: row.get(k) for k in TOTALS}
        dimensions, metrics, fewer = REPORTS[name]
        try:
            got = await report(metrics, dimensions)
        except pc.Refused:
            if not fewer:
                raise
            got = await report(fewer, dimensions)
        return got, {name: _rows(got) or None}

    for name in ("totals", *REPORTS):
        if name in todo:
            try:
                out[name] = await one(name)
            except pc.Refused as e:
                out[name] = _refused(e, TOTALS if name == "totals" else (name,))
            except (pc.NoAnswer, pc.Limited):
                pass
    return out


async def _instagram(media: str, posted_at: float, until: float, todo) -> dict:
    out = {}

    async def ask(names) -> None:
        try:
            got = await post_instagram.call("GET", f"{media}/insights", params={"metric": ",".join(names)})
        except pc.Refused as e:
            if len(names) == 1:
                out[names[0]] = _refused(e, names)
                return
            for name in names:  # one metric it does not know spoils the whole request
                await ask((name,))
            return
        except (pc.NoAnswer, pc.Limited):
            return
        found = {m.get("name"): m for m in got.get("data") or []}
        for name in names:
            m = found.get(name) or {}
            value = (m.get("values") or [{}])[0].get("value", (m.get("total_value") or {}).get("value"))
            out[name] = (m, {name: value})

    for group in (INSIGHTS, *((name,) for name in ALONE)):
        if wanted := tuple(n for n in group if n in todo):
            await ask(wanted)
    return out


_ASK = {"youtube": (_youtube, ("totals", *REPORTS)), "instagram": (_instagram, (*INSIGHTS, *ALONE))}


# --- snapshots ---------------------------------------------------------------------------------

def _due(now: float) -> list:
    """(post row, age, its snapshot so far or None) for everything to be asked now."""
    out = []
    for age in AGES:
        out += [(r, age) for r in posting._c().execute(
            "SELECT x.post_id, x.platform, x.remote_id, x.url, x.posted_at, s.\"values\" AS so_far, s.raw FROM "
            "reel_post_platforms x LEFT JOIN reel_stats s ON s.post_id=x.post_id AND s.platform=x.platform AND s.age_h=:age "
            "WHERE x.state='done' AND x.posted_at+:s<=:now AND (s.raw IS NULL OR (json_extract(s.raw,'$.open') AND "
            "s.taken_at+:every<=:now)) ORDER BY x.post_id", {"age": age, "s": age * 3600, "now": now, "every": ASK_EVERY_S})]
    return out


async def _remote_id(r) -> str | None:
    """Also for a post the owner marked as posted with its link."""
    if r["remote_id"] or not r["url"]:
        return r["remote_id"]
    if r["platform"] == "youtube":
        found = re.search(r"(?:shorts/|[?&]v=|youtu\.be/)([\w-]{11})(?![\w-])", r["url"])
        remote = found and found[1]
    else:
        try:
            remote = await post_instagram.media_id(r["url"])
        except (pc.NoAnswer, pc.Limited, pc.Refused):
            return None
    if remote:
        posting._c().execute("UPDATE reel_post_platforms SET remote_id=? WHERE post_id=? AND platform=? AND url=?",
                             (remote, r["post_id"], r["platform"], r["url"]))
    return remote


async def _snapshot(r, age: int, now: float) -> None:
    platform, until = r["platform"], r["posted_at"] + age * 3600
    values = dict.fromkeys(NAMES[platform]) | json.loads(r["so_far"] or "{}")
    reports = json.loads(r["raw"] or '{"reports": {}}')["reports"]
    ask, names = _ASK[platform]

    def missing() -> list[str]:
        return [n for n in names if "refused" not in reports.get(n, {})
                and any(values[k] is None for k in (TOTALS if n == "totals" else (n,)))]
    # Too late (the hub was off): the numbers of another age would pass for this one's.
    remote = await _remote_id(r) if now < until + ASK_FOR_S else None
    if remote:
        for name, (raw, got) in (await ask(remote, r["posted_at"], until, missing())).items():
            reports[name] = raw
            values |= {k: v for k, v in got.items() if v is not None}
    is_open = bool(missing()) and now + ASK_EVERY_S < until + ASK_FOR_S
    posting._c().execute("INSERT OR REPLACE INTO reel_stats (post_id, platform, age_h, taken_at, \"values\", raw) VALUES "
                         "(?,?,?,?,?,?)", (r["post_id"], platform, age, now, json.dumps(values),
                                           json.dumps({"open": is_open, "reports": reports})))


async def work(now: float) -> None:
    try:
        await post_instagram.refresh(now)
    except (pc.NoAnswer, pc.Limited, pc.Refused) as e:
        log.warning("Instagram login not refreshed (%s), trying again in an hour", type(e).__name__)
    for r, age in _due(now):
        platform = r["platform"]
        if 0 <= now - _failed.get(platform, float("-inf")) < ASK_EVERY_S:
            continue
        try:
            await _snapshot(r, age, now)
        except pc.LoginLost:  # nothing is written, so it is asked once the login works
            _failed[platform] = now
            pc.tell_login_lost(platform, now)
        except Exception as e:  # the type only: a message can hold an address with a token in it
            _failed[platform] = now
            log.warning("No statistics of post %s on %s (%s)", r["post_id"], platform, type(e).__name__)


async def _guarded(now: float) -> None:
    try:
        await work(now)
    except Exception as e:
        log.error("Statistics stopped (%s)", type(e).__name__)


async def run(now: float) -> None:
    """Scheduler job. The asking goes on beside the loop, which must not wait for it."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_guarded(now))
