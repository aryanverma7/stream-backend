"""
The desk panel's music controls and AI usage (Claude, Antigravity), behind the
same X-Desk-Key as the bet and dare buttons (minigames_api._desk).

AI usage is sent by the PC's duo, kept in memory and in `meta` (so it
survives a restart) and read only through the keyed GET. The widget tag
"claude" is public, so it only says that something changed.
Its age is measured on this machine's clock alone, never the PC's.
"""
import asyncio
import json
import time

from aiohttp import web

from core import db
from core.logger import get_logger
from stream import spotify
from stream.minigames_api import _desk, _json
from stream.widget_hub import widget_hub

log = get_logger("Desk")

QUEUE_SHOWN = 3
NO_STORE = {"Cache-Control": "no-store"}


def _error(reason: str, status: int) -> web.Response:
    return web.json_response({"ok": False, "reason": reason}, status=status, headers=NO_STORE)


def _spotify_error(e: Exception) -> web.Response:
    if isinstance(e, spotify.SpotifyNoDevice):
        return _error("No active device: open Spotify and press play there once", 409)
    return _error(str(e), 409)


_SPOTIFY_ERRORS = (spotify.SpotifyUnavailable, spotify.SpotifyNotConfigured)


async def spotify_control(request: web.Request) -> web.Response:
    action = request.match_info["action"]
    try:
        await spotify.control(action)
    except _SPOTIFY_ERRORS as e:
        return _spotify_error(e)
    await spotify.broadcast_after_control(action)
    return web.json_response({"ok": True})


async def spotify_volume(request: web.Request) -> web.Response:
    delta = (await _json(request)).get("delta")
    if type(delta) is not int or not -100 <= delta <= 100:
        return _error("delta is a whole number from -100 to 100", 400)
    try:
        volume = await spotify.change_volume(delta)
    except _SPOTIFY_ERRORS as e:
        return _spotify_error(e)
    await spotify.broadcast_after_control("volume")
    return web.json_response({"ok": True, "volume": volume})


async def spotify_queue(request: web.Request) -> web.Response:
    try:
        items = await spotify.queue()
    except _SPOTIFY_ERRORS as e:
        return _spotify_error(e)
    return web.json_response({"ok": True, "queue": [
        {"title": str(i.get("name") or ""),
         "artists": ", ".join(a.get("name", "") for a in i.get("artists") or [] if a.get("name")),
         "requested_by": spotify.requester_of(i.get("uri", ""))} for i in items[:QUEUE_SHOWN]]}, headers=NO_STORE)


# ---------- Claude usage ----------

USAGE_TAG = "claude"
USAGE_META = "desk_claude_usage"
USAGE_MAX_BYTES = 8192
MAX_EPOCH = 4102444800  # 2100: anything later is not a time
MAX_USD = 100000
MAX_REQUESTS = 1000000

_usage: "dict | None" = None  # {"received_at": epoch, "usage": the validated body}


class BadUsage(ValueError):
    pass


def _obj(value, keys: tuple, name: str) -> dict:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise BadUsage(f"{name} must be an object with exactly {', '.join(keys)}")
    return value


def _num(value, top: float, name: str):
    # The comparison is False for NaN; bool is an int in Python, so it is refused by name.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= top:
        raise BadUsage(f"{name} must be a number from 0 to {top}")
    return value


def _time_or_null(value, name: str):
    return None if value is None else _num(value, MAX_EPOCH, name)


def _bool(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise BadUsage(f"{name} must be true or false")
    return value


def _gemini(value) -> None:
    g = _obj(value, ("requests_today", "day_resets_at", "today_usd", "month_usd", "left_usd", "credit_usd",
                     "refresh_at", "blocked_at"), "gemini")
    _num(g["requests_today"], MAX_REQUESTS, "gemini.requests_today")
    for key in ("today_usd", "month_usd"):
        _num(g[key], MAX_USD, f"gemini.{key}")
    for key in ("left_usd", "credit_usd"):  # null until the owner enters a balance
        if g[key] is not None:
            _num(g[key], MAX_USD, f"gemini.{key}")
    for key in ("day_resets_at", "refresh_at", "blocked_at"):
        _time_or_null(g[key], f"gemini.{key}")


def _whole(value, top: int, name: str) -> None:
    if type(value) is not int or not 0 <= value <= top:
        raise BadUsage(f"{name} must be a whole number from 0 to {top}")


def _gemini_chat(value) -> None:
    c = _obj(value, ("checks_5h", "checks_week", "used_5h_pct", "used_week_pct", "set_at"), "gemini_chat")
    for key in ("checks_5h", "checks_week"):
        _whole(c[key], MAX_REQUESTS, f"gemini_chat.{key}")
    for key in ("used_5h_pct", "used_week_pct"):  # null until the owner types it in, and again once it is too old
        if c[key] is not None:
            _whole(c[key], 100, f"gemini_chat.{key}")
    _time_or_null(c["set_at"], "gemini_chat.set_at")


def _forecast(value, name: str) -> None:
    if value is not None:
        f = _obj(value, ("runs_out_at", "lasts"), name)
        _time_or_null(f["runs_out_at"], f"{name}.runs_out_at")
        _bool(f["lasts"], f"{name}.lasts")


def _antigravity(value) -> None:
    keys = ("used_5h_pct", "used_week_pct", "reset_5h_at", "reset_week_at", "at")
    if isinstance(value, dict) and "forecast" in value:  # an older duo does not send it
        keys += ("forecast",)
    a = _obj(value, keys, "antigravity")
    _forecast(a.get("forecast"), "antigravity.forecast")
    for key in ("used_5h_pct", "used_week_pct"):
        if a[key] is not None:
            _whole(a[key], 100, f"antigravity.{key}")
    for key in ("reset_5h_at", "reset_week_at", "at"):
        _time_or_null(a[key], f"antigravity.{key}")


def validate_usage(body) -> dict:
    """The body, checked field by field. A window or forecast may be null (not known, e.g. signed out)."""
    keys = ("sent_at", "roles", "mode")
    if isinstance(body, dict):  # optional; an older duo still sends the two gemini ones, which the panel no longer shows
        keys += tuple(k for k in ("antigravity", "gemini", "gemini_chat") if k in body)
    body = _obj(body, keys, "body")
    if body["mode"] not in ("solo", "team"):
        raise BadUsage("mode must be solo or team")
    _num(body["sent_at"], MAX_EPOCH, "sent_at")
    roles = body["roles"]
    if not isinstance(roles, dict) or "primary" not in roles or not set(roles) <= {"primary", "secondary"}:
        raise BadUsage("roles must hold primary, and at most secondary beside it")
    for role, r in roles.items():
        _obj(r, ("five_hour", "seven_day", "forecast", "signed_out"), role)
        for window in ("five_hour", "seven_day"):
            if r[window] is not None:
                w = _obj(r[window], ("used", "resets_at"), f"{role}.{window}")
                _num(w["used"], 100, f"{role}.{window}.used")
                _time_or_null(w["resets_at"], f"{role}.{window}.resets_at")
        _forecast(r["forecast"], f"{role}.forecast")
        _bool(r["signed_out"], f"{role}.signed_out")
    if body.get("antigravity") is not None:
        _antigravity(body["antigravity"])
    if body.get("gemini") is not None:
        _gemini(body["gemini"])
    if body.get("gemini_chat") is not None:
        _gemini_chat(body["gemini_chat"])
    return body


def usage_payload(now: "float | None" = None) -> "dict | None":
    global _usage
    if _usage is None:
        try:
            _usage = json.loads(db.meta_get(USAGE_META) or "null")
        except ValueError:
            log.warning("Stored Claude usage is unreadable; waiting for the next report")
    if _usage is None:
        return None
    now = time.time() if now is None else now
    return {"type": "claude_usage", "age_seconds": max(0, now - _usage["received_at"]), **_usage["usage"]}


async def post_usage(request: web.Request) -> web.Response:
    global _usage
    try:
        await request.content.readexactly(USAGE_MAX_BYTES + 1)
        return _error("too large", 413)
    except asyncio.IncompleteReadError as e:
        raw = e.partial
    try:
        usage = validate_usage(json.loads(raw))
    except BadUsage as e:
        return _error(str(e), 400)
    except (ValueError, RecursionError):
        return _error("not JSON", 400)
    _usage = {"received_at": time.time(), "usage": usage}
    db.meta_set(USAGE_META, json.dumps(_usage))
    await widget_hub.broadcast({"type": "claude_usage_changed"}, tag=USAGE_TAG)
    return web.json_response({"ok": True})


async def get_usage(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "usage": usage_payload()}, headers=NO_STORE)


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/desk/spotify/{action:play|pause|next|previous}", _desk(spotify_control))
    app.router.add_post("/api/desk/spotify/volume", _desk(spotify_volume))
    app.router.add_get("/api/desk/spotify/queue", _desk(spotify_queue))
    app.router.add_post("/api/desk/claude-usage", _desk(post_usage))
    app.router.add_get("/api/desk/claude-usage", _desk(get_usage))
