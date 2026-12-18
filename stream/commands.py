"""
The one list of viewer chat commands that work right now.

`!help` answers from it and `GET /api/commands` serves it to the OBS screens, so chat and stream
cannot disagree about what exists. A command is listed only while it can answer: a listed command
that replies "not set up" is worse than one nobody knew about. Behaviour stays in each module.
"""
import time

from aiohttp import web

from core.config import config
from core.config_schema import current_game
from stream import bets, dares, spotify, valorant_rank
from stream.points import no_wallet_reply

HELP_ALIASES = ["commands", "command"]


def available(game: "str | None" = None, platform: "str | None" = None) -> list:
    """[{cmd, aliases, what}] for the commands that work now. `platform` None = any platform
    (the screens), so !points is listed; a platform with no wallet drops it."""
    from stream import roulette  # roulette imports this module inside its handler

    game = game or current_game()
    out = []
    if spotify.is_configured() and spotify.requests_enabled():
        out.append({"cmd": "song", "aliases": ["sr", "songrequest", "request"],
                    "what": f"!song <name or link> ({spotify.request_cost()} points) queues a track"})
        out.append({"cmd": "queue", "aliases": ["songqueue", "songs"], "what": "!queue shows the next songs"})
    if valorant_rank.is_configured():
        out.append({"cmd": "rank", "aliases": ["rr", "elo"], "what": "!rank shows my current Valorant rank"})
    if bets.enabled():
        out.append({"cmd": "bet", "aliases": [],
                    "what": "!bet shows the open bet; !bet <option> <amount> joins it; "
                            "!bet open <preset> <option> <amount> starts one"})
    if dares.enabled():
        out.append({"cmd": "dare", "aliases": [],
                    "what": f"!dare <what> ({dares.cost()} points) dares me - refunded if I decline"})
    if game == "valorant":
        cost = config.get("roulette_trigger_cost", roulette.DEFAULT_TRIGGER_COST)
        out.append({"cmd": "roulette", "aliases": [],
                    "what": f"!roulette ({cost} points) opens a vote for next round's forced buy - "
                            "vote with !<weapon> while it's open"})
    if platform is None or no_wallet_reply(platform, "points") is None:
        out.append({"cmd": "points", "aliases": [], "what": "!points shows your points balance"})
    return out


def help_reply(text: str, platform: "str | None" = None) -> str:
    """Answers `!help` / `!help <command>`. Never starts with "!": the bot reads its own replies."""
    from stream import roulette

    commands = available(platform=platform)
    words = text.split()
    if len(words) < 2:
        names = " ".join(f"!{c['cmd']}" for c in commands)
        return f"Commands: {names} · !help <command> for details"
    name = words[1].lstrip("!").lower()[:25]
    if name == "help" or name in HELP_ALIASES:
        return "Help: !help lists the commands; !help <command> explains one"
    for c in commands:
        if name == c["cmd"] or name in c["aliases"]:
            if c["cmd"] == "roulette":
                return f"Help: {c['what']}. Weapons: {', '.join(roulette.WEAPONS)}."
            return f"Help: {c['what']}"
    return f"No command !{name}; try !help"


CACHE_SECONDS = 30
_clock = time.monotonic  # tests replace it
_cache: list = [None, 0.0]  # body, expires_at


async def list_commands(request: web.Request) -> web.Response:
    """GET /api/commands -> {game, commands}. Public (OPEN_PATHS): only names and descriptions."""
    now = _clock()
    if _cache[0] is None or now >= _cache[1]:
        game = current_game()
        _cache[:] = [{"game": game, "commands": available(game)}, now + CACHE_SECONDS]
    # OBS loads the screens as local files (origin "null"); the list is public, so any origin may read it.
    return web.json_response(_cache[0], headers={"Access-Control-Allow-Origin": "*"})
