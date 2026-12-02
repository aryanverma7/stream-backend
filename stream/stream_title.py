"""
The stream title for the starting-soon overlay (tag "title").

The overlay is a local file in OBS with no credential, so the backend asks
Twitch (the YouTube title is set to the same text) and broadcasts it. Like the
break screen it is re-sent on a timer rather than on change, so a Browser Source
reload is back within one interval, and like the Spotify poller it asks nothing
while no overlay is connected. A failed lookup sends nothing: the overlay keeps
showing whatever it had (its own CONFIG text at first).
"""
import asyncio

from core.config import config
from core.logger import get_logger
from stream import twitch_client
from stream.streamerbot_client import streamerbot
from stream.widget_hub import widget_hub

log = get_logger("StreamTitle")

INTERVAL_SECONDS = 30
TAG = "title"

_task: "asyncio.Task | None" = None


# Kick: the go-live in OBS sets Twitch and YouTube only, so the Twitch title and game are
# copied to Kick by a Streamer.bot action (its Kick "Set Channel Title" / "Set Channel
# Category" sub-actions use %title% and %game%), named in kick_title_sync_action.
_kick_sent: "tuple | None" = None


async def tick() -> None:
    global _kick_sent
    channel = config.get("twitch_channel", "")
    action = str(config.get("kick_title_sync_action", "") or "").strip()
    overlay = widget_hub.connected_count(TAG) > 0
    if not channel or not (overlay or action):
        return
    info = await twitch_client.channel_info(channel) or {}
    title, game = info.get("title") or "", info.get("game_name") or ""
    if title and overlay:
        await widget_hub.broadcast({"type": "stream_title", "title": title}, tag=TAG)
    # Sent on change only, and again after a restart (the first tick); a send while
    # Streamer.bot is down is retried next tick.
    if action and title and (title, game) != _kick_sent:
        if await streamerbot.do_action(action, {"title": title, "game": game}):
            _kick_sent = (title, game)
            log.info(f"Kick title sync: {title!r} / {game!r}")


async def _loop() -> None:
    while True:
        try:
            await tick()
        except Exception as e:
            log.warning(f"Stream title lookup failed: {e}")
        await asyncio.sleep(INTERVAL_SECONDS)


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
