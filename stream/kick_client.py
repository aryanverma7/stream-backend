"""
Kick's official public API, read for one number: how many are watching.

App token by client credentials (no user login), cached until shortly before
it expires. live_viewers() never raises: None means unknown (not set up, or
Kick did not answer), 0 means offline, and an outage is logged once.
"""
import time

import aiohttp

from core.config import config
from core.logger import get_logger

log = get_logger("Kick")

TOKEN_URL = "https://id.kick.com/oauth/token"
CHANNELS_URL = "https://api.kick.com/public/v1/channels"
TIMEOUT = aiohttp.ClientTimeout(total=15)
# Followers are not in the official API. kick.com's own site API has them, needs no login, and is not documented:
# it can change or refuse a server (Cloudflare), in which case the count is simply unknown.
FOLLOWERS_URL = "https://kick.com/api/v2/channels/{slug}"
FOLLOWERS_EVERY_SECONDS = 600
_BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                                  "(KHTML, like Gecko) Version/15.6 Safari/605.1.15",
                    "Accept": "application/json"}
_followers: tuple = (0.0, None)  # (monotonic time asked, count or None)
_followers_failing = False

_token: "str | None" = None
_token_expiry: float = 0
_failing = False


class KickError(Exception):
    pass


def _setting(key: str) -> str:
    return str(config.get(key, "") or "").strip()


async def _app_token(session) -> str:
    global _token, _token_expiry
    if _token and time.time() < _token_expiry:
        return _token
    async with session.post(TOKEN_URL, data={
        "grant_type": "client_credentials",
        "client_id": _setting("kick_client_id"),
        "client_secret": _setting("kick_client_secret"),
    }) as resp:
        if resp.status >= 400:
            raise KickError(f"token request failed: HTTP {resp.status}")
        data = await resp.json()
    token, expiry = data["access_token"], time.time() + int(data["expires_in"]) - 60
    _token, _token_expiry = token, expiry
    return token


async def _fetch_viewers() -> int:
    global _token
    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        token = await _app_token(session)
        async with session.get(CHANNELS_URL, params={"slug": _setting("kick_channel").lower()},
                               headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status == 401:
                _token = None  # revoked or rotated: fetch a fresh one next time
            if resp.status >= 400:
                raise KickError(f"channel request failed: HTTP {resp.status}")
            data = await resp.json()
    channels = data.get("data")
    if not channels:
        raise KickError("channel not found")
    stream = channels[0].get("stream") or {}
    return int(stream["viewer_count"]) if stream.get("is_live") else 0


async def live_viewers() -> "int | None":
    global _failing
    if not all(_setting(k) for k in ("kick_channel", "kick_client_id", "kick_client_secret")):
        return None
    try:
        viewers = await _fetch_viewers()
    except Exception as e:
        if not _failing:
            log.warning(f"Kick viewers unavailable: {type(e).__name__} {e if isinstance(e, KickError) else ''}")
        _failing = True
        return None
    _failing = False
    return viewers


def _followers_from(data: dict) -> int:
    """kick.com's v2 channel carries the count as followersCount; followers_count is there too but can be null."""
    for key in ("followersCount", "followers_count"):
        value = data.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
            return int(value)
    raise KickError("no follower count in kick.com's answer")


async def follower_count(now: "float | None" = None) -> "int | None":
    """Kick followers, asked at most every FOLLOWERS_EVERY_SECONDS. Never raises: None means unknown (no channel set,
    or kick.com refused). A failure keeps the last count until the next ask."""
    global _followers, _followers_failing
    slug = _setting("kick_channel").lower()
    if not slug:
        return None
    now = time.monotonic() if now is None else now
    at, count = _followers
    if at and now - at < FOLLOWERS_EVERY_SECONDS:
        return count
    try:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
            async with session.get(FOLLOWERS_URL.format(slug=slug), headers=_BROWSER_HEADERS) as resp:
                if resp.status >= 400:
                    raise KickError(f"HTTP {resp.status}")
                data = await resp.json(content_type=None)
        fresh = _followers_from(data)
    except Exception as e:
        if not _followers_failing:
            log.warning(f"Kick followers unavailable: {type(e).__name__} {e if isinstance(e, KickError) else ''}")
        _followers_failing = True
        _followers = (now, count)  # keep the last count; ask again next interval, not every tick
        return count
    _followers_failing = False
    _followers = (now, fresh)
    return fresh
