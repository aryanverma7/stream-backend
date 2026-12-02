"""
YouTube Data API v3 reads for the stats overlays: the channel's subscriber
count and the live broadcast's concurrent viewers.

Needs youtube_api_key (a server key, NOT the website-restricted Drive key) and,
for subscribers, youtube_channel_id. The key goes in the X-goog-api-key header,
never the URL. Quota: each call costs 1 unit of the free 10,000 a day.

YouTube's public subscriber count is rounded down to three significant figures
(documented), so a goal fed by it moves in steps.
"""
import asyncio
import re
import time

import aiohttp

from core.config import config
from core.logger import get_logger
from stream import discord_live

log = get_logger("YouTube")

API = "https://www.googleapis.com/youtube/v3"
TIMEOUT = aiohttp.ClientTimeout(total=10)
# /live is a ~1 MB page: remember what it said instead of fetching it every tick.
VIDEO_ID_TTL_SECONDS = 300
NO_VIDEO_TTL_SECONDS = 60

TOP_SHORTS_TTL = 6 * 3600
TOP_SHORTS_RETRY_SECONDS = 300  # after a failed refresh, so visitors can't turn an outage into a call each
SHORT_MAX_SECONDS = 180
UPLOAD_PAGES = 4  # of 50 videos, newest first

_video_id: tuple = (0.0, "")
_uploads: tuple = ("", "")  # (channel, uploads playlist id)
_shorts: tuple = ("", 0.0, [])  # (channel, refresh when monotonic reaches this, ranked list)
_shorts_failing = False
_shorts_lock = asyncio.Lock()


class YouTubeError(Exception):
    pass


def _key() -> str:
    return str(config.get("youtube_api_key", "") or "").strip()


async def _get_page(path: str, params: dict) -> dict:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        async with session.get(f"{API}/{path}", params=params, headers={"X-goog-api-key": _key()}) as resp:
            if resp.status >= 400:
                # Say which: quotaExceeded (the daily 10,000 units are gone until midnight Pacific) needs a
                # different fix from keyInvalid or a blip.
                try:
                    errors = ((await resp.json()).get("error") or {}).get("errors") or [{}]
                    reason = errors[0].get("reason") or ""
                except Exception:
                    reason = ""
                raise YouTubeError(f"YouTube {path} failed: HTTP {resp.status} {reason}".rstrip())
            return await resp.json()


async def _get(path: str, params: dict) -> list:
    return (await _get_page(path, params)).get("items", []) or []


async def subscriber_count() -> "int | None":
    channel = str(config.get("youtube_channel_id", "") or "").strip()
    if not _key() or not channel:
        return None
    items = await _get("channels", {"part": "statistics", "id": channel})
    stats = items[0].get("statistics", {}) if items else {}
    if not stats or stats.get("hiddenSubscriberCount"):
        return None
    return int(stats.get("subscriberCount", 0))


async def video(video_id: str) -> "dict | None":
    """A video's snippet and liveStreamingDetails; None without a key or when there is no such video."""
    if not _key():
        return None
    items = await _get("videos", {"part": "snippet,liveStreamingDetails", "id": video_id})
    return items[0] if items else None


async def _live_video_id(now: float) -> str:
    global _video_id
    at, vid = _video_id
    if now - at < (VIDEO_ID_TTL_SECONDS if vid else NO_VIDEO_TTL_SECONDS):
        return vid
    vid = await _live_from_uploads()
    if not vid:
        vid = await discord_live.youtube_live_video_id()
    _video_id = (now, vid)
    return vid


LIVE_SCAN = 10  # newest uploads checked for a broadcast that is live right now


async def _live_from_uploads() -> str:
    """The broadcast that is live NOW, from the API (2 quota units): the channel's newest uploads, keeping only one
    whose liveBroadcastContent is "live". The /live page can instead point at a scheduled (upcoming) broadcast,
    which has no viewer count, or be served without its canonical link; this is checked first for that reason.
    "" when none is live or no channel is set; API errors (quota, key) are raised."""
    channel = str(config.get("youtube_channel_id", "") or "").strip()
    if not channel:
        return ""
    page = await _get_page("playlistItems", {"part": "contentDetails", "playlistId": await _uploads_playlist(channel),
                                             "maxResults": LIVE_SCAN})
    ids = [i["contentDetails"]["videoId"] for i in page.get("items", []) if i.get("contentDetails", {}).get("videoId")]
    if not ids:
        return ""
    for v in await _get("videos", {"part": "snippet", "id": ",".join(ids)}):
        if v.get("snippet", {}).get("liveBroadcastContent") == "live":
            return v["id"]
    return ""


async def live_viewers(now: "float | None" = None) -> "int | None":
    """Concurrent viewers on the live broadcast; 0 when not live; None without a key."""
    if not _key():
        return None
    vid = await _live_video_id(time.time() if now is None else now)
    if not vid:
        return 0
    items = await _get("videos", {"part": "liveStreamingDetails", "id": vid})
    details = items[0].get("liveStreamingDetails", {}) if items else {}
    # Absent when the broadcast is scheduled or over.
    return int(details.get("concurrentViewers", 0) or 0)


def duration_seconds(iso: str) -> "int | None":
    """Seconds in an ISO-8601 duration ("PT1M30S"); None when it isn't one."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", iso or "")
    if not m:
        return None
    days, hours, minutes, seconds = (int(x or 0) for x in m.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _is_short(v: dict) -> bool:
    seconds = duration_seconds(v.get("contentDetails", {}).get("duration", ""))
    return (bool(seconds) and seconds <= SHORT_MAX_SECONDS
            and v.get("status", {}).get("privacyStatus") == "public"
            and v.get("snippet", {}).get("liveBroadcastContent") == "none")


def _short_item(v: dict) -> dict:
    snippet, stats = v["snippet"], v.get("statistics", {})
    thumbs = snippet.get("thumbnails", {})
    return {
        "id": v["id"],
        "title": snippet.get("title", ""),
        "thumbnail": next((thumbs[k]["url"] for k in ("maxres", "high", "medium") if k in thumbs), ""),
        "views": int(stats.get("viewCount", 0) or 0),
        "likes": int(stats.get("likeCount", 0) or 0),  # absent when likes are hidden
        "published_at": snippet.get("publishedAt", ""),
        "url": f"https://www.youtube.com/shorts/{v['id']}",
    }


async def _uploads_playlist(channel: str) -> str:
    global _uploads
    if _uploads[0] != channel:
        items = await _get("channels", {"part": "contentDetails", "id": channel})
        if not items:
            raise YouTubeError("YouTube channel not found")
        _uploads = (channel, items[0]["contentDetails"]["relatedPlaylists"]["uploads"])
    return _uploads[1]


async def _fetch_shorts(channel: str) -> list:
    # ponytail: about 1 + 4 + 4 quota units per refresh; only the newest 200 uploads can rank.
    params = {"part": "contentDetails", "playlistId": await _uploads_playlist(channel), "maxResults": 50}
    found = []
    for _ in range(UPLOAD_PAGES):
        page = await _get_page("playlistItems", params)
        ids = [i["contentDetails"]["videoId"] for i in page.get("items", [])]
        if ids:
            videos = await _get("videos", {"part": "contentDetails,statistics,snippet,status", "id": ",".join(ids)})
            found += [_short_item(v) for v in videos if _is_short(v)]
        if not page.get("nextPageToken"):
            break
        params = {**params, "pageToken": page["nextPageToken"]}
    return sorted(found, key=lambda s: s["views"] + 20 * s["likes"], reverse=True)


async def top_shorts(limit: int = 4, now: "float | None" = None) -> list:
    """The channel's best public Shorts by views + 20 * likes. Serves the last good list when YouTube fails."""
    global _shorts, _shorts_failing
    channel = str(config.get("youtube_channel_id", "") or "").strip()
    if not _key() or not channel:
        return []
    async with _shorts_lock:
        now = time.monotonic() if now is None else now
        cached_channel, due, shorts = _shorts
        if cached_channel != channel:
            due, shorts = now, []
        if now >= due:
            try:
                shorts = await _fetch_shorts(channel)
                due, _shorts_failing = now + TOP_SHORTS_TTL, False
            except Exception as e:
                if not _shorts_failing:  # once per outage
                    log.warning(f"Top Shorts refresh failed: {type(e).__name__} {e if isinstance(e, YouTubeError) else ''}")
                due, _shorts_failing = now + TOP_SHORTS_RETRY_SECONDS, True
            _shorts = (channel, due, shorts)
    return shorts[:limit]
