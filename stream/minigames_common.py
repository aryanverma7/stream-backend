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


def is_controller(username: str, platform: str = "twitch") -> bool:
    """
    Who may open and settle bets and answer dares from chat.

    The streamer (the roulette's !agent allowlist, which defaults to the
    channel owner) plus `minigame_controller_users`, for mods. Entries use
    the roulette's "platform:name" form; a bare name is a Twitch login.
    """
    me = f"{(platform or 'twitch').lower()}:{(username or '').lower()}"
    if me in _normalized(config.get("minigame_controller_users", [])):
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
