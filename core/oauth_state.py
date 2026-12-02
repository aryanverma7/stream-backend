"""
Ties an OAuth `state` to the browser that started the flow, with a short-lived signed cookie. Without it a
state issued to one browser is accepted from any other, so someone could finish their own login in yours.

Nothing is stored here, so requests to an open login route cannot fill or evict anything. The signing key is
per process: a restart mid-login means starting over.
"""
import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time

from aiohttp import web

MAX_AGE_SECONDS = 600
_KEY = secrets.token_bytes(32)


def cookie_name(flow: str) -> str:
    # __Host-: the browser refuses this name from any other (sub)domain, so nobody can plant one.
    return f"__Host-oauth_{flow}"


def _sign(flow: str, body: str) -> str:
    return hmac.new(_KEY, f"{flow}:{body}".encode(), hashlib.sha256).hexdigest()


def seal(flow: str, state: str, data: str = "", now: float | None = None) -> str:
    now = time.time() if now is None else now
    body = base64.urlsafe_b64encode(json.dumps([state, data, now]).encode()).decode().rstrip("=")
    return f"{body}.{_sign(flow, body)}"


def attach(response: web.StreamResponse, flow: str, state: str, data: str = "") -> web.StreamResponse:
    response.set_cookie(cookie_name(flow), seal(flow, state, data), max_age=MAX_AGE_SECONDS, path="/",
                        secure=True, httponly=True, samesite="Lax")
    return response


def check(request: web.Request, flow: str, now: float | None = None) -> str | None:
    """The data saved when this browser started the flow; None unless ?state= is the one its cookie holds."""
    now = time.time() if now is None else now
    body, _, signature = request.cookies.get(cookie_name(flow), "").partition(".")
    if not hmac.compare_digest(signature.encode(), _sign(flow, body).encode()):
        return None
    try:
        state, data, created = json.loads(base64.urlsafe_b64decode(body + "=="))
    except (ValueError, binascii.Error):
        return None
    if not 0 <= now - created <= MAX_AGE_SECONDS:
        return None
    return data if hmac.compare_digest(state.encode(), request.query.get("state", "").encode()) else None


def clear(response: web.StreamResponse, flow: str) -> None:
    response.del_cookie(cookie_name(flow), path="/", secure=True, httponly=True, samesite="Lax")
