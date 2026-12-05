"""
Dares: a viewer pays a lot of points to dare the streamer to do something
("win a 1v1 against Haze"), the dare is read aloud on stream, and the
streamer decides.

    !dare <text>        a viewer submits one (costs dare_cost)
    !dare accept        streamer/mod: take it on - the points are kept
    !dare decline       streamer/mod: turn it down - the viewer is refunded
    !dare done | failed streamer/mod: say how the accepted dare went
    !dare skip          streamer/mod: same as decline, and stops the voice
    !dare               what is up right now

One dare at a time. A dare nobody answers within dare_decision_seconds is
declined and refunded on its own, and an accepted one drops off the
overlay after dare_accepted_max_minutes if nobody marks it.

Reading viewer text out loud on stream is the risky part, so a dare is
only spoken after it passes the checks here: a length limit, no links,
and none of dare_blocked_words. The voice is the Mac mini's own `say`,
rendered to a WAV that the dare overlay fetches and plays, so the audio
goes through OBS like any other browser source. Where `say` does not
exist the overlay gets the text alone and shows it without a voice.
"""
import asyncio
import os
import re
import secrets
import shutil
import tempfile
import time

from aiohttp import web

from core.config import config
from core.logger import get_logger
from stream import minigames_common as common
from stream.points import NEEDS_BALANCE_MESSAGE, NeedsBalance, UnknownUser, UnusableName, no_wallet_reply, try_spend
from stream.streamerbot_client import parse_chat_message
from stream.widget_hub import widget_hub

log = get_logger("Dares")

TAG = "dares"
STATE_KEY = "dare_state"

DEFAULT_COST = 5000
DEFAULT_MAX_LENGTH = 120
DEFAULT_DECISION_SECONDS = 180
DEFAULT_COOLDOWN_SECONDS = 120
DEFAULT_ACCEPTED_MAX_MINUTES = 30
TTS_TIMEOUT_SECONDS = 15

_LINK_RE = re.compile(r"(https?://|www\.|\b[a-z0-9-]+\.(com|net|org|gg|tv|io|ly|me|xyz|co)\b)", re.I)


class DareState:
    def __init__(self):
        self.dare: "dict | None" = None  # id, username, platform, text, cost, phase, created_at
        self.audio: "bytes | None" = None
        self.audio_token: "str | None" = None
        self.timer: "asyncio.Task | None" = None
        self.last_finished_at = 0.0
        self.last_result: "dict | None" = None


_state = DareState()
_lock = asyncio.Lock()


def _now() -> float:
    return time.time()


def enabled() -> bool:
    return bool(config.get("dares_enabled", True))


def cost() -> int:
    return int(config.get("dare_cost", DEFAULT_COST))


def clean_text(text: str) -> str:
    return " ".join((text or "").split())


def check_text(text: str) -> "str | None":
    """Why this dare cannot be read on stream, or None when it can."""
    if not text:
        return "Write the dare after the command, e.g. !dare win a 1v1 against Haze"
    limit = int(config.get("dare_max_length", DEFAULT_MAX_LENGTH))
    if len(text) > limit:
        return f"Keep dares under {limit} characters"
    if _LINK_RE.search(text):
        return "No links in dares"
    # macOS `say` obeys embedded commands written in double brackets
    # ([[inpt PHON]] spells words by sound, [[slnc 99999]] goes quiet,
    # [[rate 1]] drags), which would walk straight past the word filter.
    if "[" in text or "]" in text or "{" in text or "}" in text:
        return "No brackets in dares"
    lowered = text.lower()
    words = set(re.findall(r"[a-z0-9']+", lowered))
    for blocked in config.get("dare_blocked_words", []) or []:
        b = str(blocked).lower().strip()
        if b and (b in words or (" " in b and b in lowered)):
            return "That dare can't be read on stream - nothing was charged"
    return None


def _persist() -> None:
    d = _state.dare
    common.save_state(STATE_KEY, dict(d) if d else None)


def _public(d: "dict | None") -> "dict | None":
    if not d:
        return None
    out = {k: d[k] for k in ("id", "username", "platform", "text", "cost", "phase")}
    if d["phase"] == "pending":
        out["seconds_left"] = max(0, round(d["decide_by"] - _now()))
    return out


async def _broadcast(kind: str, dare: "dict | None" = None, **extra) -> None:
    await widget_hub.broadcast({"type": kind, "dare": _public(dare if dare is not None else _state.dare), **extra},
                               tag=TAG)


def _cancel_timer() -> None:
    if _state.timer and not _state.timer.done() and _state.timer is not asyncio.current_task():
        _state.timer.cancel()
    _state.timer = None


def _finish(outcome: str) -> None:
    d = _state.dare
    if d:
        _state.last_result = {**_public(d), "outcome": outcome, "ended_at": _now()}
    _cancel_timer()
    _state.dare = None
    _state.audio = None
    _state.audio_token = None
    _state.last_finished_at = _now()
    _persist()


async def synthesize(text: str) -> "bytes | None":
    """The Mac's `say` voice as WAV bytes, or None where it is unavailable or fails."""
    if not config.get("dare_tts_enabled", True) or shutil.which("say") is None:
        return None
    with tempfile.TemporaryDirectory(prefix="dare-tts-") as tmp:
        src, out = os.path.join(tmp, "dare.txt"), os.path.join(tmp, "dare.wav")
        # Read from a file rather than argv, so text starting with "-" can
        # never be taken for an option.
        with open(src, "w", encoding="utf-8") as f:
            f.write(text)
        args = ["say", "-f", src, "-o", out, "--file-format=WAVE", "--data-format=LEI16@22050"]
        voice = str(config.get("dare_tts_voice", "") or "").strip()
        if voice:
            args[1:1] = ["-v", voice]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(proc.communicate(), TTS_TIMEOUT_SECONDS)
        except Exception as e:
            log.warning(f"Text-to-speech failed: {type(e).__name__} {e}")
            if proc is not None and proc.returncode is None:
                proc.kill()  # wait_for only stops waiting; `say` itself would keep running
                await proc.wait()
            return None
        if proc.returncode != 0 or not os.path.exists(out):
            log.warning(f"`say` exited {proc.returncode}: {err.decode(errors='replace')[:200]}")
            return None
        with open(out, "rb") as f:
            return f.read()


async def submit_dare(username: str, text: str, platform: str = "twitch") -> dict:
    refusal = no_wallet_reply(platform, "dare")
    if refusal:
        return {"ok": False, "reason": refusal}
    if not enabled():
        return {"ok": False, "reason": "Dares are switched off"}
    text = clean_text(text)
    problem = check_text(text)
    if problem:
        return {"ok": False, "reason": problem}
    if _state.dare is not None:
        return {"ok": False, "reason": "A dare is already up - wait for it to be answered"}
    wait = int(config.get("dare_cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)) - (_now() - _state.last_finished_at)
    if wait > 0:
        return {"ok": False, "reason": f"Next dare in {int(wait) + 1}s"}
    unreachable = common.unreachable_wallet(platform)
    if unreachable:
        return {"ok": False, "reason": unreachable}

    price = cost()
    async with _lock:
        if _state.dare is not None:
            return {"ok": False, "reason": "A dare is already up - wait for it to be answered"}
        try:
            paid, balance = await try_spend(username, price, platform=platform, refundable=True)
        except NeedsBalance:
            return {"ok": False, "reason": NEEDS_BALANCE_MESSAGE}
        except UnusableName:
            return {"ok": False, "reason": common.UNUSABLE_NAME_MESSAGE}
        except UnknownUser:
            return {"ok": False, "reason": common.unknown_user_message()}
        except Exception as e:
            log.warning(f"{username} tried to dare but the spend failed: {e}")
            return {"ok": False, "reason": "Couldn't take your points right now - try again in a moment"}
        if not paid:
            return {"ok": False, "reason": common.too_poor(price, balance)}
        if _state.dare is not None:
            common.settle([{"username": username, "platform": platform, "amount": price,
                            "why": "another dare landed first"}])
            return {"ok": False, "reason": "Another dare landed first - your points are back"}
        decision = int(config.get("dare_decision_seconds", DEFAULT_DECISION_SECONDS))
        _state.dare = {
            "id": secrets.token_hex(4), "username": username, "platform": platform, "text": text,
            "cost": price, "phase": "pending", "created_at": _now(), "decide_by": _now() + decision,
        }
        _persist()
        dare_id = _state.dare["id"]
        _state.timer = asyncio.create_task(_expire_after(decision, dare_id, "pending"))

    # The text was refused with brackets (check_text); a name is not checked, and a YouTube
    # display name can carry `say`'s [[...]] commands, so they are dropped from it here.
    spoken = f"{re.sub(r'[\[\]{}]', '', username)} dares you: {text}"
    audio = await synthesize(spoken)
    if not _state.dare or _state.dare["id"] != dare_id or _state.dare["phase"] != "pending":
        # Answered (or skipped) while the voice was rendering: chat and the
        # overlay have already been told how it ended.
        return {"ok": True, "id": dare_id}
    audio_url = None
    if audio:
        _state.audio, _state.audio_token = audio, secrets.token_urlsafe(12)
        audio_url = f"/api/public/dare-audio/{_state.audio_token}.wav"
    log.info(f"Dare {dare_id} from {username} ({platform}) for {price}: {text!r} (voice: {bool(audio_url)})")
    await _broadcast("dare_new", audio_url=audio_url, speak=spoken)
    await common.announce(f"NEW DARE from {username} ({price} points): {text}")
    return {"ok": True, "id": dare_id}


async def _expire_after(seconds: float, dare_id: str, phase: str) -> None:
    await asyncio.sleep(seconds)
    d = _state.dare
    if not d or d["id"] != dare_id or d["phase"] != phase:
        return
    if phase == "pending":
        await decline_dare("timeout")
    else:
        _finish("expired")
        await _broadcast("dare_cleared", dare=d)


async def accept_dare() -> dict:
    d = _state.dare
    if not d or d["phase"] != "pending":
        return {"ok": False, "reason": "No dare is waiting for an answer"}
    d["phase"] = "accepted"
    _cancel_timer()
    minutes = float(config.get("dare_accepted_max_minutes", DEFAULT_ACCEPTED_MAX_MINUTES))
    _state.timer = asyncio.create_task(_expire_after(minutes * 60, d["id"], "accepted"))
    _persist()
    await _broadcast("dare_accepted")
    await common.announce(f"DARE ACCEPTED: {d['text']} (from {d['username']})")
    return {"ok": True}


async def decline_dare(why: str = "declined") -> dict:
    d = _state.dare
    if not d or d["phase"] != "pending":
        return {"ok": False, "reason": "No dare is waiting for an answer"}
    username, platform, price = d["username"], d["platform"], d["cost"]
    # No await until the dare is gone and the refund written down, so a
    # timeout and a tap landing together refund once.
    _finish(why)
    common.settle([{"username": username, "platform": platform, "amount": price, "why": f"dare {why}"}])
    await _broadcast("dare_declined", dare=d, why=why)
    said = "wasn't answered in time" if why == "timeout" else "was declined"
    await common.reply_in_chat(platform, f"@{username} your dare {said} - your {price} points are back")
    return {"ok": True}


async def finish_dare(success: bool) -> dict:
    d = _state.dare
    if not d or d["phase"] != "accepted":
        return {"ok": False, "reason": "No accepted dare to finish"}
    outcome = "done" if success else "failed"
    _finish(outcome)
    await _broadcast("dare_finished", dare=d, outcome=outcome)
    await common.announce(f"Dare {'COMPLETED' if success else 'FAILED'}: {d['text']}")
    return {"ok": True}


def recover_on_startup() -> None:
    """
    A dare waiting for an answer when the process stopped becomes a refund
    owed (paid by minigames_common.recover_owed); an accepted one is dropped.
    """
    saved = common.load_state(STATE_KEY)
    common.save_state(STATE_KEY, None)
    if not saved or saved.get("phase") != "pending":
        return
    log.warning(f"Dare {saved.get('id')} was interrupted by a restart - refunding {saved.get('username')}")
    common.owe([{"username": saved["username"], "platform": saved["platform"], "amount": int(saved["cost"]),
                 "why": "dare interrupted by a restart"}])


def status() -> dict:
    result = None
    if _state.last_result:
        result = dict(_state.last_result)
        result["age_seconds"] = round(_now() - result.pop("ended_at"), 1)
    return {"enabled": enabled(), "cost": cost(), "current": _public(_state.dare), "last_result": result}


async def handle_audio(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "")
    if not _state.audio or not _state.audio_token or not secrets.compare_digest(token, _state.audio_token):
        return web.Response(status=404)
    return web.Response(body=_state.audio, content_type="audio/wav", headers={"Cache-Control": "no-store"})


def _status_line() -> str:
    d = _state.dare
    if not d:
        return f"Dare the streamer: !dare <what> ({cost()} points). Refunded if declined."
    if d["phase"] == "pending":
        return f"Waiting on an answer: {d['text']} (from {d['username']})"
    return f"Dare in progress: {d['text']} (from {d['username']})"


CONTROL = {"accept", "decline", "skip", "done", "failed", "fail"}


async def handle_chat_command(event: dict) -> None:
    chat = parse_chat_message(event)
    if chat is None:
        return
    text, username, platform = chat["text"].strip(), chat["username"], chat["platform"]
    if not username or not text.lower().startswith("!dare") or (len(text) > 5 and not text[5].isspace()):
        return
    if not enabled():
        return
    rest = text[5:].strip()
    sub = rest.lower()
    reply = None
    if not rest:
        reply = _status_line()
    elif sub in CONTROL and common.is_controller(username, platform, chat.get("user_id")):
        if sub == "accept":
            result = await accept_dare()
        elif sub in ("decline", "skip"):
            result = await decline_dare("skipped" if sub == "skip" else "declined")
        else:
            result = await finish_dare(sub == "done")
        reply = None if result["ok"] else result["reason"]
    elif sub in CONTROL:
        reply = "Only the streamer or a mod can answer dares"
    else:
        result = await submit_dare(username, rest, platform=platform)
        reply = None if result["ok"] else result["reason"]
    if reply:
        await common.reply_in_chat(platform, f"@{username} {reply}")
