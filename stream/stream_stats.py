"""
Viewer counts and the follower goal for the overlays on tag "stats"
(viewer-count and follower-goal in the widgets repo).

Every INTERVAL_SECONDS while one of them is connected, one payload:
  {"type": "stream_stats",
   "twitch":  {"viewers": n, "followers": n},
   "youtube": {"viewers": n, "subscribers": n},
   "kick":    {"viewers": n, "followers": n},
   "kick_viewers": n,   (the same viewers, for older readers)
   "goal":    {"title": str, "target": n},
   "growth":  {"twitch"|"youtube"|"kick": {"change_today": n, "since": epoch} or null}}   (follower_history)
Any number is null when it could not be read (not connected, no key, an
error), so a widget can tell "0 watching" from "unknown". Like the break
screen it is re-sent every time, so a reloaded Browser Source is back within
one interval, and like the Spotify poller nothing is asked while no overlay
is connected. The goal is set on the admin Settings page (Follower goal).
"""
import asyncio
import time

from core.config import config
from core.logger import get_logger
from stream import follower_history, kick_client, twitch_client, youtube_client
from stream.widget_hub import widget_hub

log = get_logger("StreamStats")

INTERVAL_SECONDS = 30
TAG = "stats"
# A failed fetch shows the last good value this long before "unknown": one bad answer (a blip, a 5xx) must not
# blank the overlay, and the next success replaces it.
LAST_GOOD_SECONDS = 600
# YouTube rounds subscribers to 3 significant figures; asking every 30 s only spends API quota.
SUBSCRIBERS_EVERY_SECONDS = 900
_last_good: dict = {}  # name -> (monotonic time, value)

_task: "asyncio.Task | None" = None


async def _try(fn, *args):
    try:
        return True, await fn(*args)
    except Exception as e:
        log.warning(f"{fn.__name__} failed: {e}")
        return False, None


async def _kept(name: str, fn, every: float = 0, now: "float | None" = None):
    """fn()'s value, fetched at most every `every` s; on failure the last good value for LAST_GOOD_SECONDS, then None."""
    now = time.monotonic() if now is None else now
    at, value = _last_good.get(name, (None, None))
    if at is not None and every and now - at < every:
        return value
    ok, fresh = await _try(fn)
    if ok:
        _last_good[name] = (now, fresh)
        return fresh
    # Kept for LAST_GOOD_SECONDS past when it would have been asked again, so a value cached for `every` s does
    # not drop straight to unknown on the first failed refresh.
    return value if at is not None and now - at < max(every, 0) + LAST_GOOD_SECONDS else None


def goal() -> dict:
    try:
        target = max(0, int(config.get("follower_goal_target", 0) or 0))
    except (TypeError, ValueError):
        target = 0
    return {"title": str(config.get("follower_goal_title", "") or ""), "target": target}


async def snapshot() -> dict:
    channel = str(config.get("twitch_channel", "") or "")
    twitch_viewers = followers = None
    if channel:
        ok, info = await _try(twitch_client.stream_info, channel)
        twitch_viewers = int((info or {}).get("viewer_count", 0)) if ok else None
        _, followers = await _try(twitch_client.follower_total, channel)
    yt_viewers = await _kept("yt_viewers", youtube_client.live_viewers)
    subscribers = await _kept("yt_subscribers", youtube_client.subscriber_count, every=SUBSCRIBERS_EVERY_SECONDS)
    kick_viewers = await kick_client.live_viewers()
    return {
        "type": "stream_stats",
        "twitch": {"viewers": twitch_viewers, "followers": followers},
        "youtube": {"viewers": yt_viewers, "subscribers": subscribers},
        "kick": {"viewers": kick_viewers, "followers": await kick_client.follower_count()},
        "kick_viewers": kick_viewers,
        "goal": goal(),
    }


async def tick() -> None:
    if widget_hub.connected_count(TAG) == 0:
        return
    snap = await snapshot()
    try:
        snap["growth"] = follower_history.update(snap)
    except Exception:  # a database fault must not take the viewer counts down with it
        log.exception("Follower history failed")
        snap["growth"] = dict.fromkeys(follower_history.PLATFORMS)
    await widget_hub.broadcast(snap, tag=TAG)


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception:
            log.exception("Stats broadcast failed")
        await asyncio.sleep(INTERVAL_SECONDS)


_refreshing: set = set()


def refresh_soon() -> None:
    """One extra broadcast now (the Settings page changed the goal). Never raises."""
    async def once():
        try:
            await tick()
        except Exception:
            log.exception("Stats broadcast failed")
    task = asyncio.ensure_future(once())
    _refreshing.add(task)
    task.add_done_callback(_refreshing.discard)


async def start() -> None:
    """Safe to call twice."""
    global _task
    if _task and not _task.done():
        return
    _task = asyncio.create_task(_loop())


async def stop() -> None:
    global _task
    if _task:
        _task.cancel()
        _task = None
