"""What posting to YouTube and to Instagram share: one HTTP call, its four ways to go wrong, and the login round trip.

No exception in here carries an address or a header: a message can end up in a log or on the page.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from datetime import datetime
from urllib.parse import quote, urlencode

import aiohttp
from aiohttp import web

from core import db, oauth_state
from core.config import config
from core.logger import get_logger
from editor import notify_outbox
from reel_review import posting

log = get_logger("ReelPosting")

TIMEOUT = aiohttp.ClientTimeout(total=60)
LIMITED_WAIT_S, LIMITED_MOST = 15 * 60, 7  # together less than the 2 hours Instagram's links to the files live
_MAX_PENDING = 32
_pending: dict[str, dict] = {"youtube": {}, "instagram": {}}  # states as an ordered set, the oldest dropped first


class NoAnswer(Exception):
    """Nothing came back, or a passing fault at their end: whether the call took effect is unknown."""


class LoginLost(Exception):
    """Not connected, or the platform refuses the saved login."""


class Limited(Exception):
    """Refused for now: too many calls."""


class Refused(Exception):
    """A definite no. The text is safe to show."""

    def __init__(self, text: str, code=None):
        super().__init__(safe(text))
        self.code = code


def safe(text) -> str:
    """A platform's own words without links (Instagram repeats the one it could not fetch) and token-like strings."""
    return re.sub(r"[\w.%-]{30,}", "[...]", re.sub(r"\w+://\S+", "[link]", str(text)))[:200]


async def send(method: str, url: str, timeout: aiohttp.ClientTimeout = TIMEOUT, **kw) -> tuple[int, dict, dict]:
    """Status, headers and the JSON object of the answer ({} when it is none)."""
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # YouTube's 308 means "go on", not "go elsewhere".
            async with session.request(method, url, allow_redirects=False, **kw) as resp:
                raw, status, headers = await resp.read(), resp.status, resp.headers
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
        failed = type(e).__name__
    else:
        failed = None
    if failed:  # raised out here, so that not even its __context__ holds aiohttp's exception with the address
        raise NoAnswer(failed)
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    return status, headers, data if isinstance(data, dict) else {}


def limited(data: dict, count: int, name: str, end: str = "failed") -> posting.Step:
    """Waits and does the same call again; `count` is how often that happened in a row."""
    if count >= LIMITED_MOST:
        return posting.Step(end, data, error=f"{name} keeps saying there were too many calls.")
    return posting.Step("running", data | {"limited": count + 1}, wait_s=LIMITED_WAIT_S)


def tell_login_lost(platform: str, now: float, ends: float = 0) -> None:
    """At most one DM a day. `ends`: when a login that still works will stop."""
    day = datetime.fromtimestamp(now, posting.IST).date()
    what = f"ends on {datetime.fromtimestamp(ends, posting.IST):%d %B}" if ends > now else "stopped working"
    notify_outbox.enqueue("streamer", f"The {posting.NAMES[platform]} login for posting reels {what}. Connect it "
                          f"again: {_base()}/auth/{platform}/login", f"posting_login:{platform}:{day}", now=now)


# --- the login ---------------------------------------------------------------------------------

def _base() -> str:
    return str(config.get("public_base_url", "") or "").rstrip("/")


def redirect_uri(platform: str) -> str:
    return f"{_base()}/auth/{platform}/callback"


def problem(text: str, status: int = 400) -> web.Response:
    return web.json_response({"error": text}, status=status)


def start_login(platform: str, url: str, id_key: str, params: dict) -> web.StreamResponse:
    if not config.get(id_key, "") or not _base():
        return problem(f"{id_key} and public_base_url must be set in Settings first")
    state, pending = secrets.token_urlsafe(24), _pending[platform]
    if len(pending) >= _MAX_PENDING:
        pending.pop(next(iter(pending)))
    pending[state] = None
    query = urlencode({"client_id": config.get(id_key), "redirect_uri": redirect_uri(platform), "response_type": "code",
                       "state": state, **params}, quote_via=quote)
    raise oauth_state.attach(web.HTTPFound(f"{url}?{query}"), platform, state)


def login_code(request, platform: str) -> tuple[str, web.Response | None]:
    """The code of a callback, or the answer that refuses it."""
    code, state = request.query.get("code"), request.query.get("state")
    if request.query.get("error"):
        return "", problem(f"{posting.NAMES[platform]} was not connected: {safe(request.query['error'])}")
    if not code:
        return "", problem("Missing code parameter")
    if state not in _pending[platform] or oauth_state.check(request, platform) is None:
        return "", problem("Invalid or expired state parameter")
    del _pending[platform][state]
    return code, None


def save_login(platform: str, token_key: str, token: str, name: str) -> None:
    config.set(token_key, token)
    config.save()
    db.meta_set(f"{platform}_posting_name", name)
    log.info("%s connected for posting reels", posting.NAMES[platform])
