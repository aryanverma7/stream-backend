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
