"""Instagram Reels: the owner's login (Instagram API with Unified Login), posting one reel, and the calls post_stats.py makes.

Pages this was written from (read 2026-12-30), all under https://developers.facebook.com/documentation/instagram-platform/ :
- login, code exchange, the account's id and name: instagram-api-with-unified-login/get-started
- the token and when it ends: instagram-api-with-unified-login/authentication , and
  https://developers.facebook.com/documentation/facebook-login/facebook-login-for-business
- permissions: instagram-api-with-unified-login/permissions , https://developers.facebook.com/docs/graph-api/reference/user/permissions
- posting, the token in the Authorization header: content-publishing
- the container: instagram-graph-api/reference/ig-user/media (cover_url, thumb_offset, is_ai_generated) and
  instagram-graph-api/reference/ig-container (status_code)
- sending the video, and going on after a break (read 2026-12-31):
  https://developers.facebook.com/docs/instagram-platform/content-publishing/resumable-uploads
- instagram-graph-api/reference/ig-user/media_publish , reference/instagram-media (permalink, timestamp)
- errors: instagram-graph-api/reference/error-codes , and https://developers.facebook.com/docs/graph-api/guides/error-handling ,
  https://developers.facebook.com/docs/graph-api/overview/rate-limiting

A post's `data`: {} -> {"container", "uri", "at": bytes there} -> {"container", "since"} -> the same with "go" (it is ready: the
next call publishes) and "first" (when publishing was first tried) -> {"media": id}. "lost": a publish call's answer was lost
once, so nothing is certain any more. "cut": the upload broke off, so Instagram is asked how much it has; "breaks": how often in
a row without getting further. "again": the second container, with the same cover. "no_cover": the third, with a frame of the
video instead of the cover.
"""
from __future__ import annotations

import re
import time
from datetime import datetime

from aiohttp import web

from core import db, scheduler
from core.config import config
from reel_review import post_common as pc
from reel_review import posting
from reel_review.posting import Step

AUTH_URL = "https://www.facebook.com/dialog/oauth"
GRAPH = "https://graph.facebook.com"
UPLOAD = "https://rupload.facebook.com/"  # its last slash ends the host, so no other host can start like this
PERMISSIONS = ("instagram_basic", "instagram_content_publish", "instagram_manage_insights")  # set in the Meta app's configuration
PROCESSING_S = 2 * 3600
WARN_S = 7 * 86400
_SHORTCODE = re.compile(r"instagram\.com/(?:[\w.]+/)?(?:reels?|p)/([\w-]+)")


# --- the login ---------------------------------------------------------------------------------

async def login(request):
    if not config.get("instagram_config_id", ""):
        return pc.problem("instagram_config_id must be set in Settings first")
    # prompt: without it Meta goes on as whoever is signed in to Facebook in this browser, and never offers Instagram's login.
    return pc.start_login("instagram", AUTH_URL, "instagram_app_id", {
        "config_id": config.get("instagram_config_id"), "prompt": "login"})


async def _left_out(token: str = "") -> list[str] | None:
    """Permissions the owner or the configuration left out. Meta does not say that this list works for this kind of token, so
    only one that holds the permission the account was just read with is believed; None: not known."""
    got = await call("GET", "me/permissions", token)
    granted = {p.get("permission") for p in got.get("data") or [] if p.get("status") == "granted"}
    return [p for p in PERMISSIONS if p not in granted] if PERMISSIONS[0] in granted else None


async def _missing(token: str) -> list[str]:
    """For the login: what cannot be known is not held against it."""
    try:
        return await _left_out(token) or []
    except (pc.NoAnswer, pc.Limited, pc.LoginLost, pc.Refused):
        return []


async def callback(request):
    code, refusal = pc.login_code(request, "instagram")
    if refusal is not None:
        return refusal
    try:
        # Meta's page has this as a GET with the secret in the address. It reads a POST body as well (tried 2026-12-30).
        _, _, got = await pc.send("POST", _url("oauth/access_token"), data={
            "client_id": config.get("instagram_app_id", ""), "client_secret": config.get("instagram_app_secret", ""),
            "redirect_uri": pc.redirect_uri("instagram"), "code": code})
        token = got.get("access_token")
        if not token:
            return pc.problem("Meta refused the login. Check the Meta app ID and secret in Settings and run the connect again.")
        shared = await call("GET", "me/assigned_instagram_accounts", token, params={"fields": "id,username"})
        accounts = [a for a in shared.get("data") or [] if a.get("id")]
        if not accounts:
            return pc.problem("No Instagram account was shared. Check that it is a professional account (Creator or Business) and "
                              "belongs to the business portfolio you pick, then run the connect again and select it.")
        if len(accounts) > 1:
            return pc.problem(f"{len(accounts)} Instagram accounts were shared. Run the connect again and select only the one the "
                              "reels should go to.")
        if missing := await _missing(token):
            return pc.problem(f"Permission missing: {', '.join(missing)}. Add it to the configuration in the Meta app, then run the "
                              "connect again and allow everything.")
    except (pc.NoAnswer, pc.Limited):
        return pc.problem("Could not reach Instagram. Run the connect again.", 502)
    except (pc.LoginLost, pc.Refused) as e:
        return pc.problem("Meta would not say which Instagram account this is. Check that the configuration in the Meta app has "
                          f"the permission instagram_basic, then run the connect again. {e}".strip())
    db.meta_set("instagram_user_id", str(accounts[0]["id"]))
    lasts = float(got.get("expires_in") or 0)  # nothing: it never expires
    db.meta_set("instagram_token_ends", str(time.time() + lasts if lasts else 0))
    pc.save_login("instagram", "instagram_access_token", token, str(accounts[0].get("username", "")))
    raise web.HTTPFound("/reels")


def warn_of_the_end(now: float) -> None:
    """A login that expires (the configuration in the Meta app decides) cannot be renewed without the owner, who hears of it a
    week ahead, once a day. Meta's call for a new token needs one more permission and the token outside the header."""
    ends = float(db.meta_get("instagram_token_ends", "0"))
    if ends and now > ends - WARN_S and config.get("instagram_access_token", ""):
        pc.tell_login_lost("instagram", now, ends)


# --- calls -------------------------------------------------------------------------------------

def _url(path: str) -> str:
    return f"{GRAPH}/{config.get('instagram_api_version', '') or 'v27.0'}/{path}"


def _check(status: int, got: dict) -> None:
    error = got["error"] if isinstance(got.get("error"), dict) else {}
    if status < 300 and not error:
        return
    code, sub = error.get("code"), error.get("error_subcode")
    if status == 401 or code == 190:
        raise pc.LoginLost
    if sub != 2207051 and (status == 429 or code in (4, 17, 32, 613, 80002)):  # 2207051: taken for spam, also code 4
        raise pc.Limited
    if status >= 500 or error.get("is_transient") or code in (1, 2, -1, -2):
        raise pc.NoAnswer(f"HTTP {status}")
    raise pc.Refused(f"{error.get('error_user_msg') or error.get('message') or ''} ({sub or code or status})", sub or code)


async def call(method: str, path: str, token: str = "", **kw) -> dict:
    token = token or config.get("instagram_access_token", "")
    if not token:
        raise pc.LoginLost
    status, _, got = await pc.send(method, _url(path), headers={"Authorization": f"Bearer {token}"}, **kw)
    _check(status, got)
    return got


def _account() -> str:
    account = db.meta_get("instagram_user_id")
    if not account:
        raise pc.LoginLost
    return account


async def check() -> str:
    """The account's username, once every permission is known to be there."""
    try:
        name = (await call("GET", _account(), params={"fields": "username"})).get("username")
    except pc.Refused as e:
        if e.code is None:  # not Meta's own words: a redirect, or some other page
            raise pc.NoAnswer("no usable answer") from None
        raise
    if not name:
        raise pc.NoAnswer("no name")
    try:
        missing = await _left_out()
    except pc.Refused:  # the account was read, so the login lives: only the list is not given
        missing = None
    if missing is None:
        raise pc.NoAnswer("no list of permissions")
    if missing:
        raise pc.Refused(f"permission missing: {', '.join(missing)}")
    return name


async def _media() -> list[dict]:
    got = await call("GET", f"{_account()}/media", params={"fields": "id,permalink,timestamp,media_type", "limit": "50"})
    return got.get("data") or []


async def media_id(url: str) -> str | None:
    """The id behind a link the owner pasted."""
    wanted = _SHORTCODE.search(url)
    for m in await _media() if wanted else []:
        found = _SHORTCODE.search(m.get("permalink", ""))
        if found and found[1] == wanted[1]:
            return m["id"]
    return None


# --- one post ----------------------------------------------------------------------------------

async def step(job: dict, ask: bool) -> Step:
    data = dict(job["data"])
    count = data.pop("limited", 0)
    if "media" in data:
        return await _link(data["media"])
    if ask and not data.get("go"):
        # At most a container was made or a part of the video sent, which nobody sees.
        return Step("running", data | {"cut": True} if "uri" in data else data)
    end = "unsure" if ask or data.get("lost") else "failed"
    try:
        if ask:
            return await _look(data | {"lost": True}, True)
        if data.get("go"):
            return await _publish(data)
        if "uri" in data:
            return await (_how_far(job, data, count) if data.get("cut") else _send(job, data))
        return await (_look(data, False) if "container" in data else _create(job, data))
    except pc.NoAnswer:
        if "uri" not in data:
            raise
        breaks = data.get("breaks", 0) + 1  # counted here, not in posting.py: nothing can be public yet, so never "unsure"
        if breaks >= posting.MAX_TRIES:
            return Step("failed", data, error="The upload to Instagram kept breaking off.")
        return Step("running", data | {"cut": True, "breaks": breaks}, wait_s=scheduler.backoff_seconds(breaks))
    except pc.LoginLost:
        pc.tell_login_lost("instagram", time.time())
        return Step(end, data, error="The Instagram login stopped working. Connect Instagram again first.")
    except pc.Limited:
        if ask:
            raise
        return pc.limited(data, count, "Instagram", end)
    except pc.Refused as e:
        error = f"Instagram refused it: {e}"
        return _again(data, error) if "uri" in data or "container" not in data else Step(end, data, error=error)


def _again(data: dict, error: str) -> Step:
    """A new container. It may have been the video or the cover: the same cover once more, then a frame of the video."""
    if data.get("no_cover") or data.get("lost"):
        return Step("failed", data, error=error)
    return Step("running", {"no_cover": True} if data.get("again") else {"again": True})


def _unusable(got: dict) -> str:
    why = re.search(r"\b2207\d{3}\b", str(got.get("status", "")))
    return f"Instagram could not use the video (error {why[0] if why else 'unknown'})."


async def _create(job: dict, data: dict) -> Step:
    body = {"media_type": "REELS", "upload_type": "resumable", "caption": job["text"]}  # share_to_feed is not supported here
    if job["ai_made"]:
        body["is_ai_generated"] = True
    if data.get("no_cover"):
        body["thumb_offset"] = round(job["cover_s"] * 1000)
    else:
        body["cover_url"] = posting.media_url(job["post_id"], "instagram")
    got = await call("POST", f"{_account()}/media", json=body)
    if not got.get("id") or not got.get("uri"):
        raise pc.NoAnswer("no id or no address")
    return Step("running", data | {"container": got["id"], "uri": got["uri"], "at": 0})


def _sent(data: dict) -> Step:
    kept = {k: v for k, v in data.items() if k not in ("uri", "at", "cut", "breaks")}
    return Step("running", kept | {"since": time.time()}, wait_s=30)


async def _send(job: dict, data: dict) -> Step:
    """Sends the rest of the video."""
    token = config.get("instagram_access_token", "")
    if not token:
        raise pc.LoginLost
    if not str(data["uri"]).startswith(UPLOAD):
        raise pc.Refused("the address for the upload is not Meta's")
    size, at = job["size"], data["at"]
    data["cut"] = True  # whatever goes wrong from here on, a part may have arrived
    status, _, got = await pc.send("POST", data["uri"], timeout=pc.UPLOAD_TIMEOUT, data=pc.chunks(job["file"], at), headers={
        "Authorization": f"OAuth {token}", "offset": str(at), "file_size": str(size), "Content-Length": str(size - at),
        "Content-Type": "application/octet-stream"})
    info = got.get("debug_info")
    _check(status, {"error": {"message": info.get("message"), "is_transient": info.get("retriable")}}
           if isinstance(info, dict) else got)
    if got.get("success") is not True:
        raise pc.NoAnswer("no success")
    return _sent(data)


async def _how_far(job: dict, data: dict, limited: int) -> Step:
    """After a break: how much of the video Instagram has. Only getting further starts the counts of what went wrong again."""
    got = await call("GET", data["container"], params={"fields": "status_code,status,video_status"})
    if got.get("status_code") in ("ERROR", "EXPIRED"):
        return _again(data, _unusable(got))
    phase = (got.get("video_status") or {}).get("uploading_phase") or {}
    there = int(phase.get("bytes_transferred") or 0)
    if phase.get("status") == "complete" or there >= job["size"]:
        return _sent(data)
    if there > data["at"]:
        data.pop("breaks", None)
    elif limited:
        data["limited"] = limited
    data.pop("cut")
    return Step("running", data | {"at": there})


async def _look(data: dict, ask: bool) -> Step:
    """Where the container is. After a lost publish call it is looked at twice, a minute apart, before publishing again: the
    call may still be on its way."""
    got = await call("GET", data["container"], params={"fields": "status_code,status"})
    status, late = got.get("status_code"), time.time() - data["since"] > PROCESSING_S
    end = "unsure" if data.get("lost") else "failed"
    data.pop("go", None)
    if status == "PUBLISHED":
        return await _found(data)
    if status in ("FINISHED", "IN_PROGRESS") and ask:
        return Step("running", data, wait_s=60)
    if status == "FINISHED" and not late:
        return Step("running", {"first": time.time()} | data | {"go": True})
    if status in ("FINISHED", "IN_PROGRESS"):
        return Step(end, data, error="Instagram did not finish with the video within 2 hours.") if late \
            else Step("running", data, wait_s=60)
    if status == "EXPIRED":
        return Step("failed", data, error="Instagram's copy of the video expired before it was published.")
    if status == "ERROR":
        return _again(data, _unusable(got))
    raise pc.NoAnswer("no status")


def _warning(data: dict) -> str | None:
    return ("Instagram did not take the cover, so the reel shows that moment of the video instead."
            if data.get("no_cover") else None)


async def _publish(data: dict) -> Step:
    try:
        got = await call("POST", f"{_account()}/media_publish", json={"creation_id": data["container"]})
    except pc.Refused as e:
        if e.code not in (2207027, 2207008):  # not ready yet, or not known yet
            raise
        data.pop("go")
        return Step("running", data, wait_s=60)
    if not got.get("id"):
        raise pc.NoAnswer("no id")
    return Step("running", {"media": got["id"]}, remote_id=got["id"], warning=_warning(data))


async def _link(media: str) -> Step:
    """Published; its address is only nice to have."""
    try:
        url = (await call("GET", media, params={"fields": "permalink"})).get("permalink")
    except (pc.NoAnswer, pc.Limited, pc.LoginLost, pc.Refused):
        url = None
    return Step("done", remote_id=media, url=url)


async def _found(data: dict) -> Step:
    """Published, but the answer with its id was lost: the one video put up since then."""
    try:
        new = [m for m in await _media() if m.get("media_type") == "VIDEO"
               and datetime.fromisoformat(m["timestamp"]).timestamp() >= data["first"] - 120]
    except (pc.NoAnswer, pc.Limited, pc.LoginLost, pc.Refused, KeyError, ValueError):
        new = []
    if len(new) == 1:
        return Step("done", remote_id=new[0]["id"], url=new[0].get("permalink"), warning=_warning(data))
    return Step("done", warning=" ".join(filter(None, (
        _warning(data), "It is posted, but Instagram did not say which reel it is, so it gets no statistics."))))


def register_routes(app: web.Application) -> None:
    app.router.add_get("/auth/instagram/login", login)
    app.router.add_get("/auth/instagram/callback", callback)
