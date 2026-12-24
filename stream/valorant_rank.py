"""
`!rank` - the streamer's current rank and RR, in chat.

The rank overlay already reads this from HenrikDev's unofficial Valorant
API, and this is the same call from the backend so a viewer watching on a
phone, or with the overlay cropped out of their view, can still ask.

**The credentials move to config.json here.** `rank_session_tracker.html`
carries its Henrik key in plaintext in a file that gets copied to the OBS
machine by hand; this module reads `henrik_api_key` instead, so the one
place a secret has to live is the file that already holds every other
secret. The widget is unchanged - fixing that is a separate job, and
duplicating the key was never the part worth fixing first.

**Cached, because chat asks in bursts.** One person asking prompts three
more, and HenrikDev is a free community API with its own rate limits that
this project has no claim on. A 60-second cache means a room full of
people asking at once costs one request - and a rank cannot change in
under a match anyway, so nothing is lost.

**A failure answers rather than going quiet.** An unreachable API, a
missing key and a mistyped Riot ID are three different fixes, and a
command that silently does nothing looks identical to a bot that is down.
"""
import asyncio
import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import aiohttp
from aiohttp import web

from core.config import config
from core.logger import get_logger

log = get_logger("Rank")

API_BASE = "https://api.henrikdev.xyz/valorant"

DEFAULT_CACHE_SECONDS = 60
DEFAULT_TIMEOUT_SECONDS = 8

_cached: "dict | None" = None
_cached_at: float = 0.0


class RankUnavailable(Exception):
    """Could not be read. Its own type so the chat reply can say which kind of problem it is."""


def _cache_seconds() -> float:
    try:
        return float(config.get("rank_cache_seconds", DEFAULT_CACHE_SECONDS))
    except (TypeError, ValueError):
        return float(DEFAULT_CACHE_SECONDS)


def is_configured() -> bool:
    return bool(
        config.get("henrik_api_key", "")
        and config.get("riot_name", "")
        and config.get("riot_tag", "")
    )


def forget_cache() -> None:
    """Exists for the tests."""
    global _cached, _cached_at
    _cached = None
    _cached_at = 0.0


def describe(rank: dict) -> str:
    """
    "Diamond 2 - 47 RR". The tier name already carries the number, so
    nothing here re-derives it from the tier id.
    """
    tier = rank.get("tier") or "Unranked"
    rr = rank.get("rr")
    return f"{tier} - {rr} RR" if rr is not None else str(tier)


async def _fetch() -> dict:
    region = config.get("riot_region", "ap")
    platform = config.get("riot_platform", "pc")
    name = config.get("riot_name", "")
    tag = config.get("riot_tag", "")
    url = f"{API_BASE}/v3/mmr/{region}/{platform}/{name}/{tag}"

    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers={"Authorization": config.get("henrik_api_key", "")}) as resp:
                if resp.status == 404:
                    raise RankUnavailable(
                        "that Riot ID doesn't exist - check riot_name and riot_tag in config"
                    )
                if resp.status in (401, 403):
                    raise RankUnavailable("the Henrik API key was refused")
                if resp.status == 429:
                    raise RankUnavailable("rank lookups are being rate-limited right now")
                if resp.status != 200:
                    raise RankUnavailable(f"the rank API answered {resp.status}")
                body = await resp.json()
    except RankUnavailable:
        raise
    except Exception as e:
        raise RankUnavailable(f"couldn't reach the rank API ({e})") from e

    current = (body.get("data") or {}).get("current") or {}
    tier = (current.get("tier") or {}).get("name")
    if not tier:
        raise RankUnavailable("the rank API answered but had no rank in it")
    return {"tier": tier, "rr": current.get("rr")}


async def current_rank() -> dict:
    """The cached rank, fetching it if the cache is cold or stale."""
    global _cached, _cached_at

    if not is_configured():
        raise RankUnavailable("rank lookups aren't set up - set henrik_api_key, riot_name and riot_tag")

    if _cached is not None and (time.time() - _cached_at) < _cache_seconds():
        return _cached

    rank = await _fetch()
    _cached = rank
    _cached_at = time.time()
    return rank


async def handle_chat_command(event: dict) -> None:
    """Registered via streamerbot.on_event() from main.py, like the other feature handlers."""
    from stream.streamerbot_client import parse_chat_message, streamerbot

    chat = parse_chat_message(event)
    if chat is None:
        return
    text = (chat["text"] or "").strip()
    username = chat["username"]
    if not text.startswith("!") or not username:
        return
    words = text[1:].split()
    if not words or words[0].lower() not in ("rank", "rr", "elo"):  # a bare "!" has no command word
        return

    try:
        rank = await current_rank()
        reply = f"@{username} {config.get('riot_name', 'currently')} is {describe(rank)}"
    except RankUnavailable as e:
        # Said out loud rather than swallowed: a command that does nothing
        # is indistinguishable from a bot that is down, and these three
        # failures have three different fixes.
        log.warning(f"!rank failed: {e}")
        reply = f"@{username} can't read the rank right now - {e}"

    if config.get("roulette_chat_replies_enabled", True):
        await streamerbot.send_chat_message(reply, platform=chat["platform"] or "twitch")


# --- GET /api/rank, for the rank overlay ---

OVERLAY_CACHE_SECONDS = 60
OVERLAY_FAILURE_CACHE_SECONDS = 20
OVERLAY_STALE_SECONDS = 600
OVERLAY_TIMEOUT_SECONDS = 15
OVERLAY_MATCHES = 10
LOOKUPS_PER_REFRESH = 3
RESULT_WINDOW = timedelta(hours=24)

_clock = time.monotonic  # tests replace it
_lock = asyncio.Lock()
_overlay: dict = {}


def forget_overlay() -> None:
    _overlay.clear()
    _overlay.update(account=None, answer=None, answered_at=0.0, next_try=0.0, results={})


forget_overlay()


def _account() -> tuple:
    return tuple(str(config.get(key, default) or default) for key, default in (
        ("riot_region", "ap"), ("riot_platform", "pc"), ("riot_name", ""), ("riot_tag", "")))


async def _get_data(session: aiohttp.ClientSession, *path: str):
    """The `data` of one HenrikDev answer. Errors carry no URL: it holds the Riot ID."""
    url = "/".join([API_BASE, *(quote(part, safe="") for part in path)])
    try:
        async with session.get(url, headers={"Authorization": config.get("henrik_api_key", "")}) as resp:
            if resp.status != 200:
                raise RankUnavailable(f"{path[1]} answered {resp.status}")
            return (await resp.json())["data"]
    except RankUnavailable:
        raise
    except Exception as e:
        raise RankUnavailable(f"{path[1]} failed ({type(e).__name__})") from None


def _result(match: dict, name: str, tag: str) -> str:
    """win/loss/draw from a v4 match; last_change alone cannot tell a draw from a loss."""
    me = (name.casefold(), tag.casefold())
    team = next(p["team_id"] for p in match["players"]
                if (str(p.get("name")).casefold(), str(p.get("tag")).casefold()) == me)
    won = {t["team_id"]: t["won"] for t in match["teams"]}
    if won[team]:
        return "win"
    return "loss" if any(won.values()) else "draw"


def _public_id(match_id: str) -> str:
    """Stable and opaque: anyone can look a real match id up and read the Riot ID in it."""
    key = str(config.get("henrik_api_key", ""))
    return hmac.new(key.encode(), match_id.encode(), hashlib.sha256).hexdigest()[:16]


def _is_recent(match: dict) -> bool:
    try:
        started = datetime.fromisoformat(match["date"])
    except (KeyError, TypeError, ValueError):
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - started < RESULT_WINDOW


async def _refresh(account: tuple) -> dict:
    region, platform, name, tag = account
    known = _overlay["results"]

    async def look_up(session, match_id):
        try:
            known[match_id] = _result(await _get_data(session, "v4", "match", region, match_id), name, tag)
        except RankUnavailable as e:
            log.warning(f"Rank overlay: match result not read: {e}")
        except Exception as e:  # an unexpected shape; the match stays out until it can be read
            log.warning(f"Rank overlay: match result not understood ({type(e).__name__})")

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=OVERLAY_TIMEOUT_SECONDS)) as session:
        data = await _get_data(session, "v2", "mmr-history", region, platform, name, tag)
        try:
            history = data["history"][:OVERLAY_MATCHES]
            current = history[0]
            answer = {"tier_id": current["tier"]["id"], "tier": current["tier"]["name"], "rr": current["rr"]}
            wanted = [m["match_id"] for m in history if m["match_id"] not in known and _is_recent(m)]
        except (KeyError, IndexError, TypeError) as e:
            raise RankUnavailable(f"mmr-history had no rank in it ({type(e).__name__})") from None
        await asyncio.gather(*(look_up(session, i) for i in wanted[:LOOKUPS_PER_REFRESH]))

    for match_id in known.keys() - {m["match_id"] for m in history}:
        del known[match_id]
    answer["matches"] = [
        {"id": _public_id(m["match_id"]), "started_at": m.get("date"), "result": known[m["match_id"]],
         "rr_change": m.get("last_change")}
        for m in history if m["match_id"] in known
    ]
    return answer


async def overlay_rank() -> "dict | None":
    """The overlay's answer, or None. One refresh at a time and per minute, however many callers."""
    async with _lock:
        account = _account()
        if _overlay["account"] != account:  # another Riot ID: the old results are not its results
            forget_overlay()
            _overlay["account"] = account
        if _clock() >= _overlay["next_try"]:
            try:
                answer = await _refresh(account)
                _overlay.update(answer=answer, answered_at=_clock(), next_try=_clock() + OVERLAY_CACHE_SECONDS)
            except RankUnavailable as e:
                log.warning(f"Rank overlay refresh failed: {e}")
                _overlay["next_try"] = _clock() + OVERLAY_FAILURE_CACHE_SECONDS
        if _overlay["answer"] is not None and _clock() - _overlay["answered_at"] < OVERLAY_STALE_SECONDS:
            return _overlay["answer"]
        return None


async def get_rank(request: web.Request) -> web.Response:
    """GET /api/rank. Public (OPEN_PATHS), so a failure says nothing about the key or the account."""
    # OBS loads the overlay as a local file (origin "null").
    headers = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
    if not is_configured():
        log.warning("Rank overlay: henrik_api_key, riot_name or riot_tag is not set")
        return web.json_response({"error": "rank is not set up"}, status=503, headers=headers)
    answer = await overlay_rank()
    if answer is None:
        return web.json_response({"error": "rank is unavailable right now"}, status=503, headers=headers)
    return web.json_response(answer, headers=headers)
