"""
What the viewer mini games (bets.py, dares.py) share with each other and
with the roulette: who may run them, how they talk in chat, and how their
state survives a backend restart.

Both games hold viewers' points for minutes at a time - a bet's stakes for
a whole Deadlock match, a dare's price until the streamer answers it - so
unlike the roulette's 25-second window, a restart in the middle is not a
rounding error. Their state is written to the meta table on every change,
and anything still owed when the process comes back is refunded.
"""
import asyncio
import json

from core import db
from core.config import config
from core.logger import get_logger
from stream import roulette
from stream.points import grant_points
from stream.streamerbot_client import streamerbot

log = get_logger("MiniGames")

# The chat helpers are the roulette's, so a mini game reply obeys the same
# roulette_chat_replies_enabled switch and the announcements reach the
# same chats.
reply_in_chat = roulette._reply_in_chat
announce = roulette._announce
too_poor = roulette._too_poor
unknown_user_message = roulette._unknown_user_message
unreachable_wallet = roulette._unreachable_wallet
UNUSABLE_NAME_MESSAGE = roulette.UNUSABLE_NAME_MESSAGE

# How long startup recovery waits for Streamer.bot before refunding: a
# refund is a chat line, and chat is not there yet when main() starts.
RECOVERY_CONNECT_WAIT_SECONDS = 120


def _normalized(entries) -> set:
    return {(n if ":" in n else f"twitch:{n}") for n in (str(x).lower() for x in (entries or []))}


def is_controller(username: str, platform: str = "twitch", user_id: "str | None" = None) -> bool:
    """
    Who may open and settle bets and answer dares from chat.

    The streamer (the roulette's !agent allowlist, which defaults to the
    channel owner) plus `minigame_controller_users`, for mods. A bare name
    is a Twitch login (unique, so safe to match on).

    YouTube is matched on the channel id only ("youtube:UC..."), never on a
    name: a YouTube chat name is a display name anyone can copy, and these
    controls move points. Without an id, nobody on YouTube is a controller.
    """
    platform = (platform or "twitch").lower()
    entries = _normalized(config.get("minigame_controller_users", []))
    if platform == "youtube":
        return bool(user_id) and f"youtube:{str(user_id).lower()}" in entries
    if f"{platform}:{(username or '').lower()}" in entries:
        return True
    return roulette._agent_command_is_allowed(username, platform)


def save_state(key: str, state: "dict | None") -> None:
    """Writes a game's restart-relevant state, or clears it. Never raises: losing this is not worth a crash."""
    try:
        if state is None:
            db.meta_delete(key)
        else:
            db.meta_set(key, json.dumps(state))
    except Exception:
        log.exception(f"Could not save {key}")


def load_state(key: str) -> "dict | None":
    try:
        raw = db.meta_get(key)
        return json.loads(raw) if raw else None
    except Exception:
        log.exception(f"Could not read {key}")
        return None


# Tasks the event loop only holds weakly: kept here so one cannot be
# collected halfway through paying people.
_tasks: set = set()


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


# Points owed to viewers (bet winnings, refunds) are written down BEFORE
# any is sent and crossed off one by one, so a restart halfway through a
# 40-winner payout finishes the job instead of forgetting it.
OWED_KEY = "minigame_payments_owed"
_owed_lock = asyncio.Lock()


def owed() -> "list[dict]":
    return (load_state(OWED_KEY) or {}).get("payments", [])


def _save_owed(payments: "list[dict]") -> None:
    save_state(OWED_KEY, {"payments": payments} if payments else None)


def owe(payments: "list[dict]") -> None:
    """Records payments ({username, platform, amount, why}) as owed. Synchronous, so callers do it before any await."""
    payments = [p for p in payments if int(p.get("amount", 0)) > 0]
    if payments:
        _save_owed(owed() + payments)


async def pay_owed() -> None:
    """Pays everything owed, one !addpoints at a time (Cloudbot's replies are matched by order)."""
    async with _owed_lock:
        while True:
            pending = owed()
            if not pending:
                return
            p = pending[0]
            await pay(p["username"], int(p["amount"]), p["platform"], p.get("why", ""))
            # Crossed off paid or not: a failed one is logged for a human
            # (pay() says so), and retrying it forever would block the rest.
            remaining = owed()
            if remaining and remaining[0] == p:
                remaining.pop(0)
            _save_owed(remaining)


def settle(payments: "list[dict]") -> asyncio.Task:
    """owe() then pay in the background."""
    owe(payments)
    return spawn(pay_owed())


async def recover_owed() -> None:
    """At startup: pays whatever a restart left owed, once chat is back."""
    if not owed():
        return
    if not await wait_for_chat():
        log.error(f"Streamer.bot never connected; still owed (kept for the next start): {owed()}")
        return
    await pay_owed()


async def pay(username: str, amount: int, platform: str, why: str) -> bool:
    """
    Gives points (a payout or a refund). Best effort: a failure is logged
    at error level with the amount, because it is the one case a human
    has to put right by hand.
    """
    if amount <= 0:
        return True
    try:
        await grant_points(username, amount, platform=platform)
        log.info(f"Paid {amount} points to {username} ({platform}) - {why}")
        return True
    except Exception:
        log.exception(
            f"PAYMENT FAILED: {username} ({platform}) is owed {amount} points ({why}) "
            f"and they could not be given. Give them back by hand."
        )
        return False


async def wait_for_chat(timeout: float = RECOVERY_CONNECT_WAIT_SECONDS) -> bool:
    """True once Streamer.bot is connected, False if it never was within `timeout`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not streamerbot.is_connected():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(1)
    return True
