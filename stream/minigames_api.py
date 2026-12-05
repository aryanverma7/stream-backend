"""
HTTP and overlay plumbing for bets and dares.

/api/minigames, /api/bets/* and /api/dares/* are admin routes (auth.py
gates every /api/ path that is not /api/public/), so the dashboard can do
everything chat can. The dare voice is the one public route: the overlay
is an OBS local file with no login, and the WAV it fetches is named by an
unguessable token that only lives as long as the dare.

/api/desk/* is the same controls for the iPad desk panel, which cannot do
the GitHub login (Safari 10). It is exempt from the session check in
auth.py and checks its own `X-Desk-Key` against `desk_control_key`
instead; with no key configured every desk call is refused.
"""
import asyncio
import hashlib
import hmac
import time

from aiohttp import web

from core.config import config
from core.config_schema import GAMES, current_game
from core.logger import get_logger
from stream import bets, dares
from stream import minigames_common as common
from stream.widget_hub import client_address, widget_hub

log = get_logger("MiniGames")

REBROADCAST_SECONDS = 5
_task: "asyncio.Task | None" = None


async def _json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _reply(result: dict) -> web.Response:
    return web.json_response(result, status=200 if result.get("ok") else 409)


async def get_minigames(request: web.Request) -> web.Response:
    from stream import game_ocr  # imports bets; kept local so this module's import order stays simple

    return web.json_response({"bets": bets.status(), "dares": dares.status(), "game_ocr": game_ocr.status(),
                              "game": current_game()}, headers={"Cache-Control": "no-store"})


async def get_game(request: web.Request) -> web.Response:
    return web.json_response({"game": current_game()}, headers={"Cache-Control": "no-store"})


async def set_game(request: web.Request) -> web.Response:
    game = (await _json(request)).get("game")
    if game not in GAMES:
        return web.json_response({"ok": False, "reason": f"game must be one of {', '.join(GAMES)}"}, status=400)
    config.set("current_game", game)
    config.save()
    log.info(f"Current game set to {game}")
    return web.json_response({"game": game})


async def open_bet(request: web.Request) -> web.Response:
    body = await _json(request)
    counter = auto = None
    if body.get("preset"):
        parsed = bets.parse_open_args(str(body["preset"]))
        counter = bets.preset_counter(str(body["preset"]))
        auto = bets.preset_auto(str(body["preset"]))
    else:
        question = str(body.get("question", "")).strip()
        options = body.get("options")
        # Checked here rather than left to the "Q | a | b" parser: with no
        # options the question would be looked up as a preset name, and a
        # "|" inside it would be split into options.
        if not isinstance(options, list) or not 2 <= len(options) <= bets.MAX_OPTIONS:
            return web.json_response({"ok": False, "reason": f"A custom bet needs 2 to {bets.MAX_OPTIONS} options"},
                                     status=400)
        if "|" in question or any("|" in str(o) for o in options):
            return web.json_response({"ok": False, "reason": "No | in the question or options"}, status=400)
        parsed = bets.parse_open_args(" | ".join([question] + [str(o) for o in options]))
    if isinstance(parsed, str):
        return web.json_response({"ok": False, "reason": parsed}, status=400)
    window = body.get("window_seconds")
    window = int(window) if isinstance(window, (int, float)) and 10 <= window <= 3600 else None
    return _reply(await bets.open_bet(*parsed, opened_by="dashboard", window=window, counter=counter, auto=auto))


async def bump_counter(request: web.Request) -> web.Response:
    delta = (await _json(request)).get("delta", 1)
    if delta not in (1, -1):
        return web.json_response({"ok": False, "reason": "delta is 1 or -1"}, status=400)
    return _reply(await bets.bump_counter(delta))


async def finish_counter(request: web.Request) -> web.Response:
    return _reply(await bets.finish_counter())


async def lock_bet(request: web.Request) -> web.Response:
    return _reply(await bets.lock_bet())


async def resolve_bet(request: web.Request) -> web.Response:
    return _reply(await bets.resolve_bet(str((await _json(request)).get("winner", ""))))


async def cancel_bet(request: web.Request) -> web.Response:
    return _reply(await bets.cancel_bet("from the dashboard"))


async def dare_action(request: web.Request) -> web.Response:
    action = request.match_info["action"]
    if action == "accept":
        return _reply(await dares.accept_dare())
    if action in ("decline", "skip"):
        return _reply(await dares.decline_dare("skipped" if action == "skip" else "declined"))
    if action in ("done", "failed"):
        return _reply(await dares.finish_dare(action == "done"))
    return web.json_response({"ok": False, "reason": "unknown action"}, status=404)


def _desk_allowed(request: web.Request) -> bool:
    expected = str(config.get("desk_control_key", "") or "")
    given = request.headers.get("X-Desk-Key", "")
    return len(expected) >= 12 and hmac.compare_digest(given.encode(), expected.encode())


WRONG_KEY_LIMIT = 10
WRONG_KEY_WINDOW_SECONDS = 600
MAX_TRACKED_ADDRESSES = 1000
_clock = time.monotonic
# address -> {sha256 of a wrong key: when first sent}. DISTINCT keys are counted: the desk polls every
# 2 s with its saved key, and a stale one after the key is changed is one mistake, not a guess per poll.
_wrong_keys: "dict[str, dict[str, float]]" = {}


def _recent(address: str, now: float) -> int:
    keys = _wrong_keys.get(address)
    return sum(1 for t in keys.values() if now - t < WRONG_KEY_WINDOW_SECONDS) if keys else 0


def _note_wrong_key(address: str, key: str) -> None:
    now = _clock()
    if address not in _wrong_keys and len(_wrong_keys) >= MAX_TRACKED_ADDRESSES:
        for a in [a for a in _wrong_keys if not _recent(a, now)]:
            del _wrong_keys[a]
        while len(_wrong_keys) >= MAX_TRACKED_ADDRESSES:  # still full: forget the address added first
            del _wrong_keys[next(iter(_wrong_keys))]
    keys = _wrong_keys.setdefault(address, {})
    for k in [k for k, t in keys.items() if now - t >= WRONG_KEY_WINDOW_SECONDS]:
        del keys[k]  # at most WRONG_KEY_LIMIT live entries remain: the lockout check runs first
    keys.setdefault(hashlib.sha256(key.encode()).hexdigest(), now)


def _desk(handler):
    async def guarded(request: web.Request) -> web.Response:
        address = client_address(request)
        if _recent(address, _clock()) >= WRONG_KEY_LIMIT:
            return web.json_response({"ok": False, "reason": "too many wrong keys, wait"}, status=429)
        if not _desk_allowed(request):
            # A missing key (or none configured) is not a guess: the panel polls before a key is entered.
            if request.headers.get("X-Desk-Key") and len(str(config.get("desk_control_key", "") or "")) >= 12:
                _note_wrong_key(address, request.headers["X-Desk-Key"])
            return web.json_response({"ok": False, "reason": "desk key missing or wrong"}, status=403)
        return await handler(request)
    return guarded


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/minigames", get_minigames)
    app.router.add_get("/api/game", get_game)
    app.router.add_post("/api/game", set_game)
    app.router.add_post("/api/bets/open", open_bet)
    app.router.add_post("/api/bets/lock", lock_bet)
    app.router.add_post("/api/bets/resolve", resolve_bet)
    app.router.add_post("/api/bets/cancel", cancel_bet)
    app.router.add_post("/api/bets/counter", bump_counter)
    app.router.add_post("/api/bets/finish", finish_counter)
    app.router.add_post("/api/dares/{action}", dare_action)
    app.router.add_get("/api/public/dare-audio/{token}.wav", dares.handle_audio)
    app.router.add_get("/api/desk/minigames", _desk(get_minigames))
    app.router.add_get("/api/desk/game", _desk(get_game))
    app.router.add_post("/api/desk/game", _desk(set_game))
    app.router.add_post("/api/desk/bets/open", _desk(open_bet))
    app.router.add_post("/api/desk/bets/lock", _desk(lock_bet))
    app.router.add_post("/api/desk/bets/resolve", _desk(resolve_bet))
    app.router.add_post("/api/desk/bets/cancel", _desk(cancel_bet))
    app.router.add_post("/api/desk/bets/counter", _desk(bump_counter))
    app.router.add_post("/api/desk/bets/finish", _desk(finish_counter))
    app.router.add_post("/api/desk/dares/{action}", _desk(dare_action))


async def _rebroadcast_loop() -> None:
    """
    Re-tells connected overlays what is up, so one reloaded mid-bet or
    mid-dare catches up. Never carries the dare's audio: a reload must not
    replay the voice.
    """
    while True:
        try:
            await asyncio.sleep(REBROADCAST_SECONDS)
            if widget_hub.connected_count(bets.TAG):
                await widget_hub.broadcast({"type": "bet_state", **bets._snapshot()}, tag=bets.TAG)
            if widget_hub.connected_count(dares.TAG):
                await widget_hub.broadcast({"type": "dare_state", "dare": dares._public(dares._state.dare)},
                                           tag=dares.TAG)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Mini game rebroadcast failed")


async def start() -> None:
    """Starts the overlay rebroadcast and refunds anything a restart interrupted."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_rebroadcast_loop())
    # Interrupted stakes and dares become refunds owed, then everything
    # owed (including payouts a restart cut short) is paid once chat is up.
    bets.recover_on_startup()
    dares.recover_on_startup()
    common.spawn(common.recover_owed())
