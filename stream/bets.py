"""
Bets: viewers stake points on how something on stream turns out.

Built for Deadlock first (win the match, win the lane, die before 10:00)
but nothing here knows which game is on - a bet is a question and two to
four one-word options, and `bet_presets` in config holds the ready-made
ones, GTA 6's included.

Pari-mutuel, the way channel-point predictions work: every stake goes in
one pot, and when the result is called the pot is split between the
viewers who picked it, in proportion to what each staked. Nobody is ever
paid from thin air, so the streamer's own points economy cannot be farmed.

Lifecycle, driven from chat by the streamer or a listed mod (see
minigames_common.is_controller) or from the admin dashboard:

    !bet open <preset>                      open a preset, e.g. !bet open win
    !bet open Question? | opt1 | opt2       open a custom one (2-4 options)
    !bet <option> <amount>                  a viewer stakes, e.g. !bet yes 500
    !bet lock                               stop taking bets early
                                            (the window also locks itself)
    !bet result <option>                    call it; winners are paid
    !bet +1 / !bet -1                       counted bets ("deaths over 2.5"):
                                            bump the count; passing the
                                            line settles it as over
    !bet finish                             counted bets: it's over, settle
                                            on the count
    !bet cancel                             call it off; everyone is refunded
                                            (also automatic after
                                            bet_auto_cancel_minutes)
    !bet                                    what is open and how it stands

If nobody picked the winning option, everyone gets their stake back rather
than the pot vanishing.
"""
import asyncio
import re
import secrets
import time

from core.config import config
from core.logger import get_logger
from stream import minigames_common as common
from stream.points import NEEDS_BALANCE_MESSAGE, NeedsBalance, UnknownUser, UnusableName, no_wallet_reply, try_spend
from stream.streamerbot_client import parse_chat_message
from stream.widget_hub import widget_hub

log = get_logger("Bets")

TAG = "bets"
STATE_KEY = "bets_state"

DEFAULT_WINDOW_SECONDS = 90
DEFAULT_MIN_STAKE = 10
DEFAULT_MAX_STAKE = 5000
# A bet nobody calls is cancelled and refunded after this long, so a
# forgotten one never keeps viewers' points.
DEFAULT_AUTO_CANCEL_MINUTES = 45
# Viewers opening bets (bet_viewer_open): the opener backs it with a stake
# of at least this, and the next viewer bet waits this long after the last.
DEFAULT_VIEWER_OPEN_MIN_STAKE = 100
DEFAULT_VIEWER_OPEN_COOLDOWN_SECONDS = 300
MAX_OPTIONS = 4
MAX_QUESTION_LENGTH = 100
# An option starts with a letter, so "!bet 1 100" can only ever mean the
# first option, and is never one of the words the !bet command itself uses.
OPTION_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")
SUBCOMMANDS = {"open", "lock", "result", "cancel", "finish", "+1", "-1"}

DEFAULT_PRESETS = {
    # Deadlock
    # "game" is matched against the Twitch category, so a viewer cannot open a
    # GTA bet during Deadlock (when the category is known; see viewer_open).
    "win": {"question": "Do we win this match?", "options": ["yes", "no"], "game": "Deadlock",
            "auto": {"victory": "yes", "defeat": "no"}},
    "lane": {"question": "Do we win lane?", "options": ["yes", "no"], "game": "Deadlock"},
    "die10": {"question": "Do I die before 10:00?", "options": ["yes", "no"], "game": "Deadlock",
              "counter": {"label": "Deaths", "line": 0.5, "over": "yes", "under": "no"}},
    # GTA 6
    # "auto" maps what game_ocr spots on screen to what the bet does: an
    # option settles it, "+1" bumps the counter, "finish" settles on the count.
    # deaths ignores "failed": dying in a mission shows WASTED and then the
    # Failed screen, and the count runs across retries until the pass.
    "deaths": {"question": "Deaths this mission: over or under 2.5?", "options": ["over", "under"],
               "game": "Grand Theft Auto",
               "counter": {"label": "Deaths", "line": 2.5, "over": "over", "under": "under"},
               "auto": {"wasted": "+1", "passed": "finish"}},
    "firsttry": {"question": "Does this mission pass first try?", "options": ["yes", "no"],
                 "game": "Grand Theft Auto",
                 "auto": {"passed": "yes", "failed": "no"}},
    "wanted": {"question": "Survive 2 minutes at 5 stars?", "options": ["yes", "no"],
               "game": "Grand Theft Auto",
               "auto": {"wasted": "no", "busted": "no"}},
}


class BetState:
    def __init__(self):
        self.id: "str | None" = None
        self.phase: "str | None" = None  # None | "open" | "locked"
        self.question = ""
        self.options: list[str] = []
        # "platform:username" -> {"username", "platform", "option", "amount"}
        self.stakes: dict[str, dict] = {}
        # A counted bet ("deaths over/under 2.5"): the streamer taps +1 and
        # the bet settles itself - "over" the moment the count passes the
        # line, "under" when they tap finish. None for an ordinary bet.
        self.counter: "dict | None" = None  # {"label", "line", "over", "under", "value"}
        # What screen events settle this bet (see DEFAULT_PRESETS' "auto"); None for none.
        self.auto: "dict | None" = None
        self.opened_at = 0.0
        self.closes_at = 0.0
        self.close_task: "asyncio.Task | None" = None
        self.expire_task: "asyncio.Task | None" = None
        self.last_result: "dict | None" = None
        self.payout_task: "asyncio.Task | None" = None
        # When a viewer last opened a bet, or any bet last ended: the viewer cooldown counts from the later.
        self.last_viewer_open_at = 0.0


_state = BetState()
_lock = asyncio.Lock()


def _now() -> float:
    return time.time()


def option_problem(options: "list[str]") -> "str | None":
    """Why these options cannot make a bet, or None."""
    if not 2 <= len(options) <= MAX_OPTIONS:
        return f"A bet needs 2 to {MAX_OPTIONS} options"
    if len(set(options)) != len(options):
        return "Each option has to be different"
    for o in options:
        if not OPTION_RE.match(o):
            return f"Options are one word starting with a letter (letters, digits, - or _): {o!r} isn't"
        if o in SUBCOMMANDS:
            return f"{o!r} is a !bet command word - pick another option"
    return None


def presets() -> dict:
    """
    config's bet_presets, with any entry that could not make a working bet
    left out (and logged), names lowercased; the built-in ones when none.
    """
    custom = config.get("bet_presets", None)
    if not isinstance(custom, dict) or not custom:
        return DEFAULT_PRESETS
    good = {}
    for name, preset in custom.items():
        if not isinstance(preset, dict) or not isinstance(preset.get("options"), list):
            log.warning(f"bet_presets: {name!r} needs a question and an options list - skipped")
            continue
        options = [str(o).lower() for o in preset["options"]]
        question = str(preset.get("question") or "").strip()
        problem = option_problem(options) or (None if question else "no question")
        if problem:
            log.warning(f"bet_presets: {name!r} skipped - {problem}")
            continue
        good[str(name).lower()] = {**preset, "question": question, "options": options}
    return good or DEFAULT_PRESETS


def _window() -> int:
    return int(config.get("bet_window_seconds", DEFAULT_WINDOW_SECONDS))


def _limits() -> "tuple[int, int]":
    return int(config.get("bet_min_stake", DEFAULT_MIN_STAKE)), int(config.get("bet_max_stake", DEFAULT_MAX_STAKE))


def enabled() -> bool:
    return bool(config.get("bets_enabled", True))


def pools() -> dict:
    out = {opt: {"total": 0, "count": 0} for opt in _state.options}
    for stake in _state.stakes.values():
        pool = out.setdefault(stake["option"], {"total": 0, "count": 0})
        pool["total"] += stake["amount"]
        pool["count"] += 1
    return out


def compute_payouts(stakes: "list[dict]", winner: str) -> "list[dict]":
    """
    Who gets what when `winner` is called. Pure, so the arithmetic is
    tested on its own.

    Each winner gets floor(stake x pot / winning pool): their own stake
    back plus a share of the losers' stakes in proportion to it. With no
    winners at all, every stake is refunded instead.
    """
    pot = sum(s["amount"] for s in stakes)
    winning = [s for s in stakes if s["option"] == winner]
    winning_pool = sum(s["amount"] for s in winning)
    if winning_pool <= 0:
        return [{**s, "payout": s["amount"], "refund": True} for s in stakes]
    return [{**s, "payout": (s["amount"] * pot) // winning_pool, "refund": False} for s in winning]


def _persist() -> None:
    if _state.phase is None:
        common.save_state(STATE_KEY, None)
        return
    common.save_state(STATE_KEY, {
        "id": _state.id, "phase": _state.phase, "question": _state.question,
        "options": _state.options, "stakes": _state.stakes, "counter": _state.counter, "auto": _state.auto,
    })


def _snapshot() -> dict:
    return {
        "id": _state.id,
        "phase": _state.phase,
        "question": _state.question,
        "options": _state.options,
        "counter": _state.counter,
        "auto": _state.auto,
        "pools": pools(),
        "seconds_left": max(0, round(_state.closes_at - _now())) if _state.phase == "open" else 0,
    }


async def _broadcast(kind: str, **extra) -> None:
    await widget_hub.broadcast({"type": kind, **_snapshot(), **extra}, tag=TAG)


def _current_task() -> "asyncio.Task | None":
    try:
        return asyncio.current_task()
    except RuntimeError:  # no running loop
        return None


def _clear() -> None:
    for task in (_state.close_task, _state.expire_task):
        if task and not task.done() and task is not _current_task():
            task.cancel()
    _state.close_task = None
    _state.expire_task = None
    _state.id = None
    _state.phase = None
    _state.question = ""
    _state.options = []
    _state.stakes = {}
    _state.counter = None
    _state.auto = None
    _persist()


def clean_counter(counter, options: "list[str]") -> "dict | None":
    """A preset's counter, checked against its options, or None when it has none or a broken one."""
    if not isinstance(counter, dict):
        return None
    try:
        line = float(counter.get("line"))
    except (TypeError, ValueError, OverflowError):
        return None
    over, under = str(counter.get("over", "")).lower(), str(counter.get("under", "")).lower()
    if over not in options or under not in options or over == under:
        return None
    return {"label": str(counter.get("label") or "Count")[:20], "line": line, "over": over, "under": under, "value": 0}


def preset_counter(name: str) -> "dict | None":
    preset = presets().get((name or "").lower())
    if not preset:
        return None
    return clean_counter(preset.get("counter"), [str(o).lower() for o in preset.get("options", [])])


AUTO_EVENTS = {"wasted", "busted", "failed", "passed", "victory", "defeat"}


def clean_auto(auto, options: "list[str]", has_counter: bool) -> "dict | None":
    """A preset's auto mapping with anything that could not work dropped, or None."""
    if not isinstance(auto, dict):
        return None
    out = {}
    for event, action in auto.items():
        event, action = str(event).lower(), str(action).lower()
        if event in AUTO_EVENTS and (action in options or (has_counter and action in ("+1", "finish"))):
            out[event] = action
    return out or None


def preset_auto(name: str) -> "dict | None":
    preset = presets().get((name or "").lower())
    if not preset:
        return None
    return clean_auto(preset.get("auto"), preset["options"], preset_counter(name) is not None)


def parse_open_args(args: str) -> "tuple[str, list[str]] | str":
    """
    "win" (a preset) or "Question? | opt1 | opt2" -> (question, options),
    or an error string to show whoever typed it.
    """
    args = (args or "").strip()
    if not args:
        return f"Pick a preset ({', '.join(presets())}) or write: !bet open Question? | yes | no"
    if "|" not in args:
        preset = presets().get(args.lower())
        if not preset:
            return f"No preset called {args!r}. Presets: {', '.join(presets())}"
        return str(preset["question"]), [str(o).lower() for o in preset["options"]]
    parts = [p.strip() for p in args.split("|")]
    question, options = parts[0], [p.lower() for p in parts[1:] if p]
    if not question:
        return "The question goes before the first |"
    if len(question) > MAX_QUESTION_LENGTH:
        return f"Keep the question under {MAX_QUESTION_LENGTH} characters"
    problem = option_problem(options)
    if problem:
        return problem
    return question, options


async def open_bet(question: str, options: "list[str]", opened_by: str = "dashboard",
                   window: "int | None" = None, counter: "dict | None" = None, auto: "dict | None" = None) -> dict:
    if not enabled():
        return {"ok": False, "reason": "Bets are switched off"}
    if _state.phase is not None:
        return {"ok": False, "reason": "A bet is already running - call it with !bet result <option> or !bet cancel"}
    _state.id = secrets.token_hex(4)
    _state.phase = "open"
    _state.question = question
    _state.options = list(options)
    _state.stakes = {}
    _state.counter = dict(counter) if counter else None
    _state.auto = dict(auto) if auto else None
    _state.opened_at = _now()
    seconds = int(window if window is not None else _window())
    _state.closes_at = _state.opened_at + seconds
    _state.close_task = asyncio.create_task(_lock_after(seconds, _state.id))
    minutes = float(config.get("bet_auto_cancel_minutes", DEFAULT_AUTO_CANCEL_MINUTES) or 0)
    if minutes > 0:
        _state.expire_task = asyncio.create_task(_cancel_after(minutes * 60, _state.id))
    _persist()
    log.info(f"Bet {_state.id} opened by {opened_by}: {question!r} {options}")
    await _broadcast("bet_opened")
    example = f"!bet {options[0]} 100"
    await common.announce(
        f"BET OPEN for {seconds}s: {question} Options: {', '.join(options)}. Type {example} to bet."
    )
    return {"ok": True, "bet": _snapshot()}


async def _lock_after(seconds: float, bet_id: str) -> None:
    await asyncio.sleep(seconds)
    if _state.id == bet_id and _state.phase == "open":
        await lock_bet()


async def _cancel_after(seconds: float, bet_id: str) -> None:
    await asyncio.sleep(seconds)
    if _state.id == bet_id and _state.phase is not None:
        log.info(f"Bet {bet_id} was never called - cancelling and refunding")
        await cancel_bet("nobody called it in time")


async def lock_bet() -> dict:
    if _state.phase != "open":
        return {"ok": False, "reason": "No bet is taking stakes right now"}
    _state.phase = "locked"
    if _state.close_task and _state.close_task is not asyncio.current_task():
        _state.close_task.cancel()
    _state.close_task = None
    _persist()
    await _broadcast("bet_locked")
    standing = ", ".join(f"{o} {p['total']} ({p['count']})" for o, p in pools().items())
    await common.announce(f"Bets are locked: {standing}. Result soon.")
    return {"ok": True, "bet": _snapshot()}


def _stake_problem(key: str, option: str, amount: int) -> "str | None":
    low, high = _limits()
    existing = _state.stakes.get(key)
    if existing and existing["option"] != option:
        return f"You already bet on {existing['option']} - one side per bet"
    already = existing["amount"] if existing else 0
    if amount <= 0:
        return "Bet a positive number of points"
    if amount < low and not existing:
        return f"Minimum bet is {low}"
    if already + amount > high:
        return f"Max is {high} per bet (you have {already} on it)"
    return None


async def place_bet(username: str, option: str, amount: int, platform: str = "twitch") -> dict:
    refusal = no_wallet_reply(platform, "bet")
    if refusal:
        return {"ok": False, "reason": refusal}
    if _state.phase != "open":
        return {"ok": False, "reason": "Bets are locked" if _state.phase == "locked" else "No bet is open right now"}
    option = option.lower()
    if option.isdigit() and 1 <= int(option) <= len(_state.options):
        option = _state.options[int(option) - 1]
    if option not in _state.options:
        return {"ok": False, "reason": f"Pick one of: {', '.join(_state.options)}"}
    key = f"{(platform or 'twitch').lower()}:{username.lower()}"
    problem = _stake_problem(key, option, amount)
    if problem:
        return {"ok": False, "reason": problem}
    unreachable = common.unreachable_wallet(platform)
    if unreachable:
        return {"ok": False, "reason": unreachable}

    bet_id = _state.id
    async with _lock:
        try:
            paid, balance = await try_spend(username, amount, platform=platform, refundable=True)
        except NeedsBalance:
            return {"ok": False, "reason": NEEDS_BALANCE_MESSAGE}
        except UnusableName:
            return {"ok": False, "reason": common.UNUSABLE_NAME_MESSAGE}
        except UnknownUser:
            return {"ok": False, "reason": common.unknown_user_message()}
        except Exception as e:
            log.warning(f"{username} tried to bet {amount} but the spend failed: {e}")
            return {"ok": False, "reason": "Couldn't take your points right now - try again in a moment"}
        if not paid:
            return {"ok": False, "reason": common.too_poor(amount, balance)}
        # Everything is checked again now the points are taken: the spend
        # awaited a chat round-trip, and this viewer's other !bet lines,
        # a lock or a result may have landed meanwhile.
        if _state.phase != "open" or _state.id != bet_id:
            common.settle([{"username": username, "platform": platform, "amount": amount,
                            "why": "bet locked before the stake landed"}])
            return {"ok": False, "reason": "Bets locked before yours landed - your points are back"}
        problem = _stake_problem(key, option, amount)
        if problem:
            common.settle([{"username": username, "platform": platform, "amount": amount, "why": problem}])
            return {"ok": False, "reason": f"{problem} - your points are back"}
        stake = _state.stakes.setdefault(key, {"username": username, "platform": platform, "option": option, "amount": 0})
        stake["amount"] += amount
        _persist()

    await _broadcast("bet_updated", last={"username": username, "option": option, "amount": amount})
    log.info(f"{username} ({platform}) bet {amount} on {option} (now {stake['amount']})")
    return {"ok": True, "option": option, "total": stake["amount"]}


async def bump_counter(delta: int = 1) -> dict:
    """+1 (or -1) on a counted bet. Passing the line settles it as "over" on the spot."""
    if _state.phase is None or not _state.counter:
        return {"ok": False, "reason": "No counted bet is running"}
    c = _state.counter
    c["value"] = max(0, c["value"] + int(delta))
    _persist()
    if c["value"] > c["line"]:
        return await resolve_bet(c["over"])
    await _broadcast("bet_updated")
    return {"ok": True, "bet": _snapshot()}


def auto_events() -> set:
    """The screen events the running bet settles from (empty when none)."""
    return set(_state.auto or {}) if _state.phase is not None else set()


def wants_events() -> bool:
    """Whether the running bet settles from screen events - what tells the PC agent to watch."""
    return _state.phase is not None and bool(_state.auto)


async def auto_event(event: str) -> "dict | None":
    """
    game_ocr spotted `event` on screen. Does what the running bet's auto
    mapping says, or returns None when it says nothing about this event.
    """
    if _state.phase is None or not _state.auto:
        return None
    action = _state.auto.get(event)
    if action is None:
        return None
    log.info(f"Screen event {event!r} -> {action!r} on bet {_state.id}")
    if action == "+1":
        return await bump_counter(1)
    if action == "finish":
        return await finish_counter()
    return await resolve_bet(action)


async def finish_counter() -> dict:
    """The thing being counted is over (mission done, 10:00 reached): settle on the count."""
    if _state.phase is None or not _state.counter:
        return {"ok": False, "reason": "No counted bet is running"}
    c = _state.counter
    return await resolve_bet(c["over"] if c["value"] > c["line"] else c["under"])


async def resolve_bet(winner: str) -> dict:
    if _state.phase is None:
        return {"ok": False, "reason": "No bet is running"}
    winner = (winner or "").lower()
    if winner.isdigit() and 1 <= int(winner) <= len(_state.options):
        winner = _state.options[int(winner) - 1]
    if winner not in _state.options:
        return {"ok": False, "reason": f"The result has to be one of: {', '.join(_state.options)}"}
    stakes = list(_state.stakes.values())
    payouts = compute_payouts(stakes, winner)
    pot = sum(s["amount"] for s in stakes)
    refunded = bool(payouts) and payouts[0]["refund"]
    result = {
        "id": _state.id, "question": _state.question, "options": _state.options, "winner": winner,
        "pot": pot, "pools": pools(), "refunded": refunded, "counter": _state.counter,
        "winners": [] if refunded else sorted(
            ({"username": p["username"], "platform": p["platform"], "staked": p["amount"], "payout": p["payout"]}
             for p in payouts), key=lambda p: -p["payout"]),
        "ended_at": _now(),
    }
    _state.last_result = result
    snapshot = _snapshot()
    # From here to settle() there is no await: a second !bet result or a
    # cancel arriving meanwhile finds no bet, so nobody is paid twice.
    _clear()
    _state.payout_task = _settle(payouts, result["id"])
    await widget_hub.broadcast({"type": "bet_resolved", **snapshot, "winner": winner, "pot": pot, "refunded": refunded,
                                "top": [{"username": w["username"], "payout": w["payout"]} for w in result["winners"][:3]]},
                               tag=TAG)

    if not stakes:
        await common.announce(f"Result: {winner.upper()}. Nobody bet this time.")
    elif refunded:
        await common.announce(f"Result: {winner.upper()}. Nobody picked it, so every stake is refunded.")
    else:
        top = result["winners"][0]
        await common.announce(
            f"Result: {winner.upper()}! {len(result['winners'])} winner(s) split {pot} points. "
            f"Biggest win: {top['username']} +{top['payout']}."
        )
    log.info(f"Bet {result['id']} resolved: {winner}, pot {pot}, {len(payouts)} payment(s)")
    return {"ok": True, "result": result}


async def cancel_bet(reason: str = "cancelled") -> dict:
    if _state.phase is None:
        return {"ok": False, "reason": "No bet is running"}
    stakes = list(_state.stakes.values())
    bet_id = _state.id
    snapshot = _snapshot()
    _clear()  # before any await - see resolve_bet
    _state.payout_task = _settle([{**s, "payout": s["amount"], "refund": True} for s in stakes], bet_id)
    await widget_hub.broadcast({"type": "bet_cancelled", **snapshot}, tag=TAG)
    await common.announce("Bet cancelled - every stake is being refunded.")
    log.info(f"Bet {bet_id} cancelled ({reason}), refunding {len(stakes)} stake(s)")
    return {"ok": True}


def _settle(payouts: "list[dict]", bet_id: str) -> asyncio.Task:
    """Writes every payment down as owed, then pays them in the background (minigames_common.settle)."""
    return common.settle([
        {"username": p["username"], "platform": p["platform"], "amount": p["payout"],
         "why": f"bet {bet_id} {'refund' if p['refund'] else 'winnings'}"}
        for p in payouts
    ])


def recover_on_startup() -> None:
    """
    A bet a restart interrupted: its stakes become refunds owed, which
    minigames_common.recover_owed pays once chat is back. Stakes are held
    for a whole match, so this is not rare.
    """
    saved = common.load_state(STATE_KEY)
    common.save_state(STATE_KEY, None)
    if not saved or not saved.get("stakes"):
        return
    stakes = list(saved["stakes"].values())
    log.warning(f"Bet {saved.get('id')} was interrupted by a restart - refunding {len(stakes)} stake(s)")
    common.owe([{"username": s["username"], "platform": s["platform"], "amount": s["amount"],
                 "why": f"bet {saved.get('id')} interrupted by a restart"} for s in stakes])


def status() -> dict:
    result = None
    if _state.last_result:
        result = dict(_state.last_result)
        result["age_seconds"] = round(_now() - result.pop("ended_at"), 1)
    active = None
    if _state.phase:
        active = {**_snapshot(), "stakes": sorted(_state.stakes.values(), key=lambda s: -s["amount"])}
    return {"enabled": enabled(), "active": active, "last_result": result, "presets": presets()}


def _status_line() -> str:
    if _state.phase is None:
        if config.get("bet_viewer_open", True):
            return f"No bet running. Start one: !bet open <{'/'.join(presets())}> <side> <amount>"
        return f"No bet running. Presets: {', '.join(presets())}"
    standing = ", ".join(f"{o} {p['total']}" for o, p in pools().items())
    if _state.counter:
        c = _state.counter
        standing += f" | {c['label']}: {c['value']} (line {c['line']:g})"
    if _state.phase == "open":
        return (f"{_state.question} {standing}. {max(0, round(_state.closes_at - _now()))}s left - "
                f"!bet <{'/'.join(_state.options)}> <amount>")
    return f"{_state.question} Locked: {standing}. Waiting on the result."


def _current_game() -> str:
    """The Twitch category while live, lowercased, or "" when unknown (the poll only runs with Discord announcements on)."""
    try:
        from stream import discord_live
        return str(discord_live.live_state().get("game") or "").lower()
    except Exception:
        return ""


def viewer_open_problem(name: str) -> "str | None":
    """Why a viewer may not open preset `name` right now, or None."""
    if not config.get("bet_viewer_open", True):
        return "Only the streamer or a mod can open bets"
    all_presets = presets()
    allowed = config.get("bet_viewer_presets", None)
    names = [n for n in all_presets if not isinstance(allowed, list) or n in [str(a).lower() for a in allowed]]
    if name not in all_presets or name not in names:
        return f"Open one of these: {', '.join(names)}" if names else "Viewers can't open bets right now"
    game, playing = str(all_presets[name].get("game") or "").lower(), _current_game()
    if game and playing and game not in playing:
        return f"That bet is for {all_presets[name]['game']} - pick one for what's on stream"
    cooldown = int(config.get("bet_viewer_open_cooldown_seconds", DEFAULT_VIEWER_OPEN_COOLDOWN_SECONDS))
    last_end = (_state.last_result or {}).get("ended_at", 0.0)
    wait = cooldown - (_now() - max(_state.last_viewer_open_at, last_end))
    if _state.phase is None and wait > 0:
        return f"Next viewer bet in {int(wait) + 1}s"
    return None


async def viewer_open(username: str, platform: str, args: str) -> "str | None":
    """
    `!bet open <preset> <option> <amount>` from a viewer: opens a preset bet
    backed by their own stake. Returns the chat reply, or None when it opened.
    """
    words = args.lower().split()
    name = words[0] if words else ""
    problem = viewer_open_problem(name)
    if problem:
        return problem
    if _state.phase is not None:
        return "A bet is already running - !bet to see it"
    preset = presets()[name]
    min_stake = max(_limits()[0], int(config.get("bet_viewer_open_min_stake", DEFAULT_VIEWER_OPEN_MIN_STAKE)))
    usage = f"Open it with your own bet: !bet open {name} <{'/'.join(preset['options'])}> <amount, at least {min_stake}>"
    if len(words) < 3 or words[1] not in preset["options"] or not words[2].isdigit():
        return usage
    if int(words[2]) < min_stake:
        return f"Opening a bet takes at least {min_stake} on your side"
    result = await open_bet(preset["question"], preset["options"], opened_by=username,
                            counter=preset_counter(name), auto=preset_auto(name))
    if not result["ok"]:
        return result["reason"]
    before, _state.last_viewer_open_at = _state.last_viewer_open_at, _now()
    staked = await place_bet(username, words[1], int(words[2]), platform=platform)
    if not staked["ok"]:
        # Nobody else is in yet (or they are, and the bet stands for them).
        if not _state.stakes:
            await cancel_bet(f"{username}'s opening bet didn't go through")
            # A viewer who could not pay must not start everyone's cooldown.
            _state.last_viewer_open_at = before
        return staked["reason"]
    return None


async def handle_chat_command(event: dict) -> None:
    chat = parse_chat_message(event)
    if chat is None:
        return
    text, username, platform = chat["text"].strip(), chat["username"], chat["platform"]
    if not username or not text.lower().startswith("!bet") or (len(text) > 4 and not text[4].isspace()):
        return
    if not enabled():
        return
    parts = text.split(maxsplit=2)
    sub = parts[1].lower() if len(parts) > 1 else ""
    reply = None

    controller = common.is_controller(username, platform, chat.get("user_id"))
    if sub == "open" and not controller:
        reply = await viewer_open(username, platform, parts[2] if len(parts) > 2 else "")
    elif sub in ("open", "lock", "result", "cancel", "+1", "-1", "finish"):
        if not controller:
            reply = "Only the streamer or a mod can do that"
        elif sub == "open":
            parsed = parse_open_args(parts[2] if len(parts) > 2 else "")
            if isinstance(parsed, str):
                reply = parsed
            else:
                name = (parts[2] if len(parts) > 2 else "").strip()
                result = await open_bet(*parsed, opened_by=username, counter=preset_counter(name),
                                        auto=preset_auto(name))
                reply = None if result["ok"] else result["reason"]
        elif sub == "lock":
            result = await lock_bet()
            reply = None if result["ok"] else result["reason"]
        elif sub in ("+1", "-1"):
            result = await bump_counter(int(sub))
            reply = None if result["ok"] else result["reason"]
        elif sub == "finish":
            result = await finish_counter()
            reply = None if result["ok"] else result["reason"]
        elif sub == "result":
            result = await resolve_bet(parts[2].split()[0] if len(parts) > 2 else "")
            reply = None if result["ok"] else result["reason"]
        else:
            result = await cancel_bet(f"by {username}")
            reply = None if result["ok"] else result["reason"]
    elif not sub:
        reply = _status_line()
    else:
        raw_amount = parts[2].split()[0] if len(parts) > 2 else ""
        if not raw_amount.isdigit():
            reply = f"Bet like this: !bet {sub} 100"
        else:
            result = await place_bet(username, sub, int(raw_amount), platform=platform)
            # A stake that lands stays quiet: the overlay shows it, and a chat
            # line per bet would bury the channel in the first ten seconds.
            reply = None if result["ok"] else result["reason"]

    if reply:
        await common.reply_in_chat(platform, f"@{username} {reply}")
