"""
Public-facing routes - deliberately kept SEPARATE from dashboard_api.py.
Everything in dashboard_api.py is meant to be behind the GitHub OAuth gate;
everything here is meant to be open to any visitor, so keeping them in
different files makes it obvious at a glance which routes need which
treatment, rather than having to check each route's registration one by one.

Covers:
  - GET /api/public/clips - lists locally-uploaded highlight clips
  - GET /api/public/shorts - the channel's best YouTube Shorts
  - GET /clips/{filename} - serves the actual video file bytes

Clips are manually dropped into the `clips/` folder by the streamer (per
their own stated workflow - "I'll upload them to the Mac Mini sometime
later") - no Twitch API integration, no automated pulling. This endpoint
just reflects whatever's actually sitting in that folder.
"""
import asyncio
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from core.config import config
from core.logger import get_logger
from stream import youtube_client
from stream.twitch_client import is_channel_live

# Deliberately restated rather than imported from dashboard_api, where the
# reasoning behind it is written out in full. Importing it from there would
# drag this module's dependencies through the whole admin API - including
# credit_ocr, and therefore Pillow and pytesseract - to share one integer.
# See dashboard_api.UPSTREAM_FAILED_STATUS: not a 5xx, because the
# Cloudflare tunnel replaces those with its own HTML error page.
UPSTREAM_FAILED_STATUS = 424

log = get_logger("PublicAPI")

CLIPS_DIR = Path(__file__).parent.parent / "clips"
CLIPS_DIR.mkdir(exist_ok=True)

ALLOWED_EXTENSIONS = {".mp4", ".webm", ".mov"}

# Anyone can hit these routes, so each visit must not become a Twitch or YouTube call.
CACHE_OK_SECONDS = 60
CACHE_FAILED_SECONDS = 15
_clock = time.monotonic  # tests replace it
_cache: dict = {}  # route name -> (key, expires_at, status, body)


async def _cached(name, key, compute) -> web.Response:
    """Answer from memory while the last answer for the same config inputs is fresh."""
    now = _clock()
    hit = _cache.get(name)
    if hit and hit[0] == key and now < hit[1]:
        return web.json_response(hit[3], status=hit[2])
    status, body = await compute()
    _cache[name] = (key, now + (CACHE_OK_SECONDS if status == 200 else CACHE_FAILED_SECONDS), status, body)
    return web.json_response(body, status=status)


async def list_clips(request: web.Request) -> web.Response:
    clips = []
    for file in sorted(CLIPS_DIR.iterdir()):
        if file.suffix.lower() in ALLOWED_EXTENSIONS:
            clips.append({
                "filename": file.name,
                "url": f"/clips/{file.name}",
                "title": file.stem.replace("_", " ").replace("-", " "),
            })
    return web.json_response({"clips": clips})


async def live_status(request: web.Request) -> web.Response:
    # BUG FIX: this previously read "streamlabs_channel" - a Streamlabs-
    # specific key meant for the Loyalty Points REST calls, not Twitch.
    # That meant this always sent an empty user_login to Twitch's API
    # unless the two channel names happened to be manually kept in sync,
    # which they weren't - a copy-paste mix-up between two platforms'
    # config keys, not a missing value on the user's end.
    channel = config.get("twitch_channel", "")

    async def compute():
        try:
            return 200, {"live": await is_channel_live(channel)}
        except Exception as e:
            # Never str(e) on a public route: an upstream error can carry request details.
            log.warning(f"Live status check failed: {type(e).__name__} {getattr(e, 'status', '')}")
            return UPSTREAM_FAILED_STATUS, {"error": "Twitch live check failed"}
    return await _cached("live-status", channel, compute)


def video_id(raw: str) -> str:
    """Accepts a bare id or whatever got pasted: "v=ID", a watch/youtu.be/shorts link."""
    raw = str(raw).strip()
    if "v=" in raw:
        raw = raw.split("v=", 1)[1]
    return raw.split("&", 1)[0].split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


async def _oembed(session, vid):
    """Title and thumbnail from YouTube's public oEmbed endpoint: no API key, no quota."""
    url = f"https://www.youtube.com/watch?v={vid}"
    try:
        async with session.get("https://www.youtube.com/oembed", params={"format": "json", "url": url}) as resp:
            resp.raise_for_status()
            d = await resp.json()
        return {"id": vid, "title": d["title"], "thumbnail": d["thumbnail_url"], "url": url}
    except Exception as e:  # deleted/private video or a blip: skip that one, show the rest
        log.warning(f"YouTube oEmbed failed for {vid}: {type(e).__name__} {getattr(e, 'status', '')}")
        return None


async def list_videos(request: web.Request) -> web.Response:
    video_ids = [v for v in (video_id(x) for x in config.get("youtube_video_ids", []) or []) if v]
    if not video_ids:
        return web.json_response({"videos": []})

    async def compute():
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            found = await asyncio.gather(*(_oembed(session, v) for v in video_ids))
        videos = [v for v in found if v]
        if not videos:
            return UPSTREAM_FAILED_STATUS, {"error": "YouTube did not answer for any of the videos"}
        return 200, {"videos": videos}
    return await _cached("videos", tuple(video_ids), compute)


async def list_shorts(request: web.Request) -> web.Response:
    # youtube_client keeps its own cache, so a visit is not a YouTube call.
    return web.json_response({"shorts": await youtube_client.top_shorts()},
                             headers={"Cache-Control": "public, max-age=600"})


async def site_config(request: web.Request) -> web.Response:
    return web.json_response(config.public_safe())


def register_public_routes(app: web.Application):
    from stream import commands, valorant_rank

    app.router.add_get("/api/commands", commands.list_commands)
    app.router.add_get("/api/rank", valorant_rank.get_rank)
    app.router.add_get("/api/public/clips", list_clips)
    app.router.add_get("/api/public/live-status", live_status)
    app.router.add_get("/api/public/videos", list_videos)
    app.router.add_get("/api/public/shorts", list_shorts)
    app.router.add_get("/api/public/site-config", site_config)
    app.router.add_static("/clips", CLIPS_DIR, show_index=False)
