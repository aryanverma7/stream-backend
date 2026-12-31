"""YouTube Shorts: the owner's login, posting one reel, and the calls post_stats.py makes.

Pages this was written from (read 2026-12-30):
- login and refresh: https://developers.google.com/youtube/v3/guides/auth/server-side-web-apps and
  https://developers.google.com/identity/protocols/oauth2 (a consent screen in "Testing" ends the login after 7 days)
- upload, going on, asking a session: https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol
- https://developers.google.com/youtube/v3/docs/videos/insert and https://developers.google.com/youtube/v3/docs/videos
- state after the upload: https://developers.google.com/youtube/v3/docs/videos/list
- cover (youtube.upload is enough; a Short only once processed): https://developers.google.com/youtube/v3/docs/thumbnails/set
- the channel's name: https://developers.google.com/youtube/v3/docs/channels/list
- errors: https://developers.google.com/youtube/v3/docs/errors

A post's `data`: {} -> {"session": address, "at": bytes there} -> {"video": id, "since": time}. The video is public from the
moment its last byte is taken, so from "video" on only YouTube refusing the video itself makes the post fail.
"""
from __future__ import annotations

import asyncio
import re
import time

import aiohttp
from aiohttp import web

from core.config import config
from reel_review import post_common as pc
from reel_review import posting
from reel_review.posting import Step

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3"
SCOPES = tuple(f"https://www.googleapis.com/auth/{s}" for s in ("youtube.upload", "youtube.readonly", "yt-analytics.readonly"))
GAMING = "20"  # the category's id
CHUNK = 256 * 1024
PROCESSING_S = 2 * 3600
# 300 MB on a slow line takes long: the whole is bounded loosely, the wait for an answer closely.
UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=2 * 3600, sock_connect=30, sock_read=180)

_token, _token_until = "", 0.0
_token_lock = asyncio.Lock()


# --- the login ---------------------------------------------------------------------------------

def forget_token() -> None:
    global _token
    _token = ""


async def login(request):
    return pc.start_login("youtube", AUTH_URL, "gdrive_client_id", {
        "scope": " ".join(SCOPES), "access_type": "offline",
        "prompt": "consent select_account"})  # without a fresh consent Google leaves out the refresh token


async def callback(request):
    code, refusal = pc.login_code(request, "youtube")
    if refusal is not None:
        return refusal
    try:
        status, _, got = await pc.send("POST", TOKEN_URL, data={
            "code": code, "client_id": config.get("gdrive_client_id", ""), "client_secret": config.get("gdrive_client_secret", ""),
            "redirect_uri": pc.redirect_uri("youtube"), "grant_type": "authorization_code"})
        if status != 200 or not got.get("refresh_token") or not got.get("access_token"):
            return pc.problem(f"Google refused the login ({pc.safe(got.get('error', status))}). Run the connect again.")
        if set(SCOPES) - set(str(got.get("scope", "")).split()):
            return pc.problem("Run the connect again and tick every box Google shows: one was left out.")
        status, _, found = await pc.send("GET", f"{API}/channels", params={"part": "snippet", "mine": "true"},
                                         headers={"Authorization": f"Bearer {got['access_token']}"})
    except pc.NoAnswer:
        return pc.problem("Could not reach Google. Run the connect again.", 502)
    if status != 200:
        return pc.problem("Google would not say which channel this is. Is the YouTube Data API switched on? "
                          "See docs/POSTING_SETUP.md.")
    if not found.get("items"):
        return pc.problem("This Google account has no YouTube channel. Run the connect again and pick the right one.")
    forget_token()
    pc.save_login("youtube", "youtube_refresh_token", got["refresh_token"], found["items"][0]["snippet"]["title"])
    raise web.HTTPFound("/reels")


async def access_token() -> str:
    global _token, _token_until
    async with _token_lock:
        if _token and time.time() < _token_until:
            return _token
        refresh = config.get("youtube_refresh_token", "")
        if not refresh:
            raise pc.LoginLost
        status, _, got = await pc.send("POST", TOKEN_URL, data={
            "client_id": config.get("gdrive_client_id", ""), "client_secret": config.get("gdrive_client_secret", ""),
            "refresh_token": refresh, "grant_type": "refresh_token"})
        if status in (400, 401):
            raise pc.LoginLost
        if status != 200 or not got.get("access_token"):
            raise pc.NoAnswer(f"HTTP {status}")
        _token, _token_until = got["access_token"], time.time() + int(got.get("expires_in", 3600)) - 300
        if got.get("refresh_token") and config.get("youtube_refresh_token", "") == refresh:
            config.set("youtube_refresh_token", got["refresh_token"])
            config.save()
        return _token


def _check(status: int, got: dict) -> None:
    """Raises for every answer that is not a success; a 401 is the caller's."""
    if status < 300:
        return
    if status >= 500:
        raise pc.NoAnswer(f"HTTP {status}")
    error = got["error"] if isinstance(got.get("error"), dict) else {}
    reason = (error.get("errors") or [{}])[0].get("reason") or status
    if status == 429 or reason in ("rateLimitExceeded", "userRateLimitExceeded"):
        raise pc.Limited
    raise pc.Refused(f"{re.sub('<[^>]*>', '', str(error.get('message', '')))} ({reason})", reason)


async def call(method: str, url: str, headers: dict | None = None, **kw) -> tuple[dict, dict]:
    """One call with the login, its token renewed once when refused. Answers headers and JSON."""
    for _ in range(2):
        bearer = {"Authorization": f"Bearer {await access_token()}"}
        status, rh, got = await pc.send(method, url, headers=bearer | (headers or {}), **kw)
        if status != 401:
            _check(status, got)
            return rh, got
        forget_token()
    raise pc.LoginLost


async def check() -> str:
    """The channel's name, asked with a fresh token: the one in memory can outlive a login that was taken back."""
    forget_token()
    try:
        _, got = await call("GET", f"{API}/channels", params={"part": "snippet", "mine": "true"})
    except pc.Refused as e:
        # A used-up quota is no lost login, and a bare status (an int) is not a refusal in YouTube's own words.
        if isinstance(e.code, int) or e.code in ("quotaExceeded", "dailyLimitExceeded"):
            raise pc.NoAnswer("no usable answer") from None
        raise
    if not got:
        raise pc.NoAnswer("no JSON")
    if not got.get("items"):
        raise pc.Refused("this Google account has no YouTube channel")
    return got["items"][0]["snippet"]["title"]


# --- one post ----------------------------------------------------------------------------------

async def step(job: dict, ask: bool) -> Step:
    data = dict(job["data"])
    count = data.pop("limited", 0)
    if "video" in data:
        return await _finish(job, data)  # reads, and the cover, which may be set twice: asking and doing are the same
    if "session" not in data and ask:
        return Step("running")  # at most an empty session was opened
    # Once every byte is there the video may be public, whatever YouTube answers next.
    end = "unsure" if ask or data.get("at", 0) >= job["size"] else "failed"
    try:
        return await (_send(job, data, ask) if "session" in data else _start(job))
    except pc.LoginLost:
        pc.tell_login_lost("youtube", time.time())
        return Step(end, data, error="The YouTube login stopped working. Connect YouTube again first.")
    except pc.Limited:
        if ask:
            raise
        return pc.limited(data, count, "YouTube", end)
    except pc.Refused as e:
        return Step(end, data, error=f"YouTube refused it: {e}")


async def _start(job: dict) -> Step:
    rh, _ = await call("POST", f"{UPLOAD_API}/videos", params={"uploadType": "resumable", "part": "snippet,status"}, headers={
        "X-Upload-Content-Length": str(job["size"]), "X-Upload-Content-Type": "video/mp4"}, json={
        "snippet": {"title": job["title"], "description": job["text"], "categoryId": GAMING},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": job["ai_made"]}})
    if not rh.get("Location"):
        raise pc.NoAnswer("no session")
    return Step("running", {"session": rh["Location"], "at": 0})


async def _chunks(path, start: int):
    with open(path, "rb") as f:
        f.seek(start)
        while chunk := f.read(CHUNK):
            await posting.pace(len(chunk))
            yield chunk


async def _send(job: dict, data: dict, ask: bool) -> Step:
    """Sends the rest of the file, or only asks the session how far it is."""
    size, at = job["size"], data["at"]
    query = ask or at >= size
    headers = {"Authorization": f"Bearer {await access_token()}"}
    if query:
        headers |= {"Content-Length": "0", "Content-Range": f"bytes */{size}"}
    else:
        headers |= {"Content-Length": str(size - at), "Content-Type": "video/mp4", "Content-Range": f"bytes {at}-{size - 1}/{size}"}
    status, rh, got = await pc.send("PUT", data["session"], timeout=UPLOAD_TIMEOUT, headers=headers,
                                    data=b"" if query else _chunks(job["file"], at))
    if status in (200, 201):
        if not got.get("id"):
            raise pc.NoAnswer("no id")
        return Step("running", {"video": got["id"], "since": time.time()}, wait_s=30, remote_id=got["id"])
    if status == 308:
        there = re.fullmatch(r"bytes=0-(\d+)", rh.get("Range", ""))
        now_at = int(there[1]) + 1 if there else 0
        return Step("running", {"session": data["session"], "at": now_at}, wait_s=0 if ask or now_at > at else 60)
    if status == 401:
        forget_token()
        if ask:
            raise pc.NoAnswer("HTTP 401")
        if data.get("denied"):
            raise pc.LoginLost
        return Step("running", data | {"denied": True})
    if query and status in (404, 410):
        return Step("unsure", data, error="YouTube no longer knows this upload.")
    _check(status, got)
    raise pc.NoAnswer(f"HTTP {status}")


async def _cover(job: dict, video: str) -> str | None:
    """A warning when YouTube refuses the cover."""
    raw = job["cover"].read_bytes()
    await posting.pace(len(raw))
    try:
        await call("POST", f"{UPLOAD_API}/thumbnails/set", params={"videoId": video, "uploadType": "media"}, data=raw,
                   headers={"Content-Type": "image/jpeg"}, timeout=UPLOAD_TIMEOUT)
    except pc.Limited:
        return "YouTube took no cover: too many were set lately. Set it in YouTube Studio."
    except pc.Refused as e:
        return f"YouTube refused the cover: {e}"
    return None


async def _finish(job: dict, data: dict) -> Step:
    video, no_cover = data["video"], "The video is posted, but without its cover"
    link = {"remote_id": video, "url": f"https://www.youtube.com/shorts/{video}"}
    try:
        _, got = await call("GET", f"{API}/videos", params={"part": "status,processingDetails", "id": video})
        item = (got.get("items") or [{}])[0]
        status, processing = item.get("status", {}), item.get("processingDetails", {})
        if status.get("uploadStatus") in ("rejected", "failed") or processing.get("processingStatus") == "failed":
            why = status.get("rejectionReason") or status.get("failureReason") or processing.get("processingFailureReason")
            return Step("failed", data, error=f"YouTube did not accept the video ({pc.safe(why or 'no reason given')}).", **link)
        # "terminated" is not "failed": nothing more is said about the processing, and the video may well be public.
        if processing.get("processingStatus") in ("succeeded", "terminated"):
            warning = await _cover(job, video)
            if status.get("privacyStatus", "public") != "public":
                warning = " ".join(filter(None, ("The video is not public. Change that in YouTube Studio.", warning)))
            return Step("done", warning=warning, **link)
    except pc.LoginLost:
        pc.tell_login_lost("youtube", time.time())
        return Step("done", warning=f"{no_cover}: the YouTube login stopped working.", **link)
    except pc.Refused as e:
        return Step("done", warning=f"{no_cover}: {e}", **link)
    except (pc.NoAnswer, pc.Limited, OSError):
        pass
    if time.time() - data["since"] > PROCESSING_S:
        return Step("done", warning=f"{no_cover}: YouTube was not ready for it. Set it in YouTube Studio.", **link)
    return Step("running", data, wait_s=60, remote_id=video)


def register_routes(app: web.Application) -> None:
    app.router.add_get("/auth/youtube/login", login)
    app.router.add_get("/auth/youtube/callback", callback)
