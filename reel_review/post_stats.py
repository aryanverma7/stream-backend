"""Statistics of posted reels: a snapshot 24 h, 48 h, 96 h, 7 days and 28 days after each post, the numbers of every post each
night, and the warning before Instagram's login ends.

Pages this was written from (read 2026-12-30):
- https://developers.google.com/youtube/analytics/reference/reports/query , which reports exist:
  https://developers.google.com/youtube/analytics/channel_reports , 48 to 72 hours late, days in Pacific time:
  https://developers.google.com/youtube/analytics/data_model
- the live counts: https://developers.google.com/youtube/v3/docs/videos#statistics
- https://developers.facebook.com/documentation/instagram-platform/reference/instagram-media/insights : up to 48 hours late, no
  retention curve; it says `follows` is not for reels, and `reposts` not for every kind of login, so each is asked alone

One reel_stats row per post, platform and age. `raw` is {"open": bool, "reports": {name: answer or {"refused": why}}}. A report
that gave a value for everything, or was refused, is settled; the others are asked again every hour, Instagram for 24 hours and
YouTube for 6 days. What a platform did not say is null. An age whose time was over before it was ever asked (the hub was off, or
the post is older than the age's place in AGES) stays null on Instagram; on YouTube, Analytics is asked for it until it answers.

YouTube is asked in two ways. `videos.list` gives views, likes and comments of this moment, so it counts only within 24 hours of
the age, once. Analytics answers a video it has no numbers of yet with a row of zeros, not with an error, so its reports count
only once the channel's newest day with views has reached the report's last day. That day is fixed, so asking late is right. Its
totals then replace the live numbers, but never with null or with 0 views. From the last hour of the 6 days on, whatever has
views is taken and the row is closed, but only by an answer or a refusal: without one (no network, a 5xx, a 429) it is asked again
every hour, LATE_TRIES times at most, counted in `raw` as "late". `raw` has "v": 2 in YouTube's rows since this rule; an older row
with 0 views is asked again.

Every night from 23:00 (India) each `done` post of any age gets one reel_nightly row: YouTube's public counts, Instagram's
insights. Until 05:00 what is not there yet is asked again every hour, still for the evening's day; after that it stays missing.
In `values` null is what the platform refused or does not show; a name that is not there got no answer.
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
AGES = (24, 48, 96, 168, 672)
ASK_FOR_S, ASK_EVERY_S = {"youtube": 6 * 86400, "instagram": 86400}, 3600
LATE_TRIES = 24  # YouTube only, from the last hour of its 6 days on, while it does not answer
LIVE_FOR_S = 86400  # later, the numbers of another age would pass for this one's
LIVE = {"views": "viewCount", "likes": "likeCount", "comments": "commentCount"}
NIGHT_FROM, NIGHT_TO = 23, 5  # hours
BATCH = 50  # the most ids videos.list takes
SILENT_MOST = 3  # posts in a row without any answer: the platform is down, so the rest waits for the next hour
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
_nightly_asked: dict[str, float] = {}  # platform: when the nightly numbers were last asked for


# --- asking: each answers {report: (raw, values)}; a report without an answer is left out ------

def _refused(e: pc.Refused, names) -> tuple[dict, dict]:
    return {"refused": str(e)}, dict.fromkeys(names)


def _rows(got: dict) -> list[dict]:
    names = [c.get("name") for c in got.get("columnHeaders") or []]
    return [dict(zip(names, row)) for row in got.get("rows") or []]


def _day(t: float) -> str:
    return f"{datetime.fromtimestamp(t, PACIFIC):%Y-%m-%d}"


async def _live(videos: list[str]) -> dict[str, dict]:
    """The counts of this moment by video, at most BATCH; without those that got no answer. A refusal (a used-up quota) is asked
    again too."""
    try:
        _, got = await post_youtube.call("GET", f"{post_youtube.API}/videos",
                                         params={"part": "statistics", "id": ",".join(videos)})
    except (pc.NoAnswer, pc.Limited, pc.Refused):
        return {}
    return {v["id"]: v["statistics"] for v in got.get("items") or [] if v.get("statistics")}


def _counts(live: dict) -> dict:
    return {k: int(live[theirs]) for k, theirs in LIVE.items() if theirs in live}


async def _newest_day(now: float) -> str | None:
    """The channel's newest day with views in Analytics, "" when there is none, None when it did not say."""
    try:
        _, got = await post_youtube.call("GET", ANALYTICS, params={
            "ids": "channel==MINE", "metrics": "views", "dimensions": "day", "startDate": _day(now - 30 * 86400),
            "endDate": _day(now)})
    except (pc.NoAnswer, pc.Limited, pc.Refused):
        return None
    return max((r["day"] for r in _rows(got) if r["views"]), default="")


def _has_views(name: str, got: dict) -> bool:
    if name == "totals":
        return bool(got["views"])
    return any(row.get("views", 1) for row in got[name] or [])


async def _youtube(video: str, posted_at: float, until: float, todo) -> dict:
    out, days = {}, {"startDate": _day(posted_at - 86400), "endDate": _day(until)}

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
            "WHERE x.state='done' AND x.posted_at+:s<=:now AND (s.raw IS NULL OR ((json_extract(s.raw,'$.open') OR "
            "(x.platform='youtube' AND json_extract(s.\"values\",'$.views')=0 AND json_extract(s.raw,'$.v') IS NULL)) AND "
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


async def _snapshot(r, age: int, now: float, newest: dict) -> None:
    """`newest` keeps the answer of _newest_day for the whole pass."""
    platform, until = r["platform"], r["posted_at"] + age * 3600
    youtube, end = platform == "youtube", until + ASK_FOR_S[platform]
    values = dict.fromkeys(NAMES[platform]) | json.loads(r["so_far"] or "{}")
    raw_so_far = json.loads(r["raw"] or '{"reports": {}}')
    reports = raw_so_far["reports"]
    ask, names = _ASK[platform]
    if youtube and "v" not in raw_so_far and values["views"] == 0:  # the false 0 of before
        values = dict.fromkeys(values)
        reports = {n: x for n, x in reports.items() if "refused" in x}

    def missing() -> list[str]:
        return [n for n in names if "refused" not in reports.get(n, {})
                and any(values[k] is None for k in (TOTALS if n == "totals" else (n,)))]
    # Too late (the hub was off, or the age is new): on Instagram the numbers of another age would pass for this one's. YouTube
    # is still asked, however late: its reports end on the age's own day.
    remote = await _remote_id(r) if now < end or youtube else None
    last, there, silent = now + ASK_EVERY_S >= end, True, False  # silent: a question got no answer
    late = raw_so_far.get("late", 0) + 1 if youtube and last else 0
    if youtube and remote:
        if values["views"] is None and now < until + LIVE_FOR_S and (live := (await _live([remote])).get(remote)):
            reports["live"] = live
            values |= _counts(live)
        if missing():
            if "day" not in newest:
                newest["day"] = await _newest_day(now)
            silent = newest["day"] is None
            there = not silent and newest["day"] >= _day(until)
    if remote and (there or last and (not silent or late >= LATE_TRIES)):
        wanted = missing()
        answers = await ask(remote, r["posted_at"], until, wanted)
        silent = len(answers) < len(wanted)
        for name, (raw, got) in answers.items():
            if youtube and "refused" not in raw:
                if not there and not _has_views(name, got):
                    continue
                if name == "totals" and not got["views"]:
                    if values["views"]:
                        continue
                    got = {k: v for k, v in got.items() if values[k] is None}
            reports[name] = raw
            values |= {k: v for k, v in got.items() if v is not None}
    again = silent and late < LATE_TRIES if late else bool(missing()) and not last
    posting._c().execute("INSERT OR REPLACE INTO reel_stats (post_id, platform, age_h, taken_at, \"values\", raw) VALUES "
                         "(?,?,?,?,?,?)", (r["post_id"], platform, age, now, json.dumps(values),
                                           json.dumps({"open": again, "reports": reports} | ({"v": 2} if youtube else {})
                                                      | ({"late": late} if late else {}))))


# --- every night -------------------------------------------------------------------------------

def _evening(now: float) -> datetime | None:
    """The midnight that began the day whose night it is; None outside 23:00 to 05:00."""
    t = datetime.fromtimestamp(now, posting.IST)
    if NIGHT_TO <= t.hour < NIGHT_FROM:
        return None
    return (t - timedelta(hours=NIGHT_TO)).replace(hour=0, minute=0, second=0, microsecond=0)


def _keep(day: str, r, values: dict, now: float) -> None:
    posting._c().execute("INSERT OR REPLACE INTO reel_nightly (day, post_id, platform, taken_at, \"values\") VALUES (?,?,?,?,?)",
                         (day, r["post_id"], r["platform"], now, json.dumps(values)))


async def _youtube_night(day: str, rows: list, now: float) -> None:
    todo = [(r, remote) for r in rows if r["so_far"] is None and (remote := await _remote_id(r))]
    for i in range(0, len(todo), BATCH):
        part = todo[i:i + BATCH]
        live = await _live([remote for _, remote in part])
        for r, remote in part:
            got = _counts(live.get(remote, {}))
            if "views" in got:
                _keep(day, r, dict.fromkeys(LIVE) | got, now)


async def _instagram_night(day: str, rows: list, now: float) -> None:
    names, silent = NAMES["instagram"], 0
    for r in rows:
        so_far = json.loads(r["so_far"] or "{}")
        todo = [n for n in names if n not in so_far]
        if not todo or not (remote := await _remote_id(r)):
            continue
        answers = await _instagram(remote, r["posted_at"], now, todo)
        silent = 0 if answers else silent + 1
        if silent == SILENT_MOST:
            return
        values = so_far | {k: v for raw, got in answers.values() for k, v in got.items() if v is not None or "refused" in raw}
        # Only refusals, while the rest gave no answer, are no numbers of this night.
        if values != so_far and (len(values) == len(names) or any(v is not None for v in values.values())):
            _keep(day, r, values, now)


_NIGHT = {"youtube": _youtube_night, "instagram": _instagram_night}


async def _nightly(now: float) -> None:
    if (evening := _evening(now)) is None:
        return
    day = f"{evening:%Y-%m-%d}"
    for platform, ask in _NIGHT.items():
        if 0 <= now - _nightly_asked.get(platform, float("-inf")) < ASK_EVERY_S:
            continue
        _nightly_asked[platform] = now
        rows = posting._c().execute(  # what was posted after midnight belongs to the next day
            "SELECT x.post_id, x.platform, x.remote_id, x.url, x.posted_at, n.\"values\" AS so_far FROM reel_post_platforms x "
            "LEFT JOIN reel_nightly n ON n.day=? AND n.post_id=x.post_id AND n.platform=x.platform "
            "WHERE x.state='done' AND x.platform=? AND x.posted_at<? ORDER BY x.post_id DESC",
            (day, platform, (evening + timedelta(days=1)).timestamp())).fetchall()
        try:
            await ask(day, rows, now)
        except pc.LoginLost:
            pc.tell_login_lost(platform, now)
        except Exception as e:  # the type only, as below
            log.warning("No nightly statistics on %s (%s)", platform, type(e).__name__)


async def work(now: float) -> None:
    post_instagram.warn_of_the_end(now)
    newest: dict[str, str] = {}
    for r, age in _due(now):
        platform = r["platform"]
        if 0 <= now - _failed.get(platform, float("-inf")) < ASK_EVERY_S:
            continue
        try:
            await _snapshot(r, age, now, newest)
        except pc.LoginLost:  # nothing is written, so it is asked once the login works
            _failed[platform] = now
            pc.tell_login_lost(platform, now)
        except Exception as e:  # the type only: a message can hold an address with a token in it
            _failed[platform] = now
            log.warning("No statistics of post %s on %s (%s)", r["post_id"], platform, type(e).__name__)
    await _nightly(now)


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
