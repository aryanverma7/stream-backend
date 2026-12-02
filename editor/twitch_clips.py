"""
"From Twitch" clips: the editor cut these straight from a stream VOD on Twitch or YouTube, so the project has no
VOD on Drive, only a link to its source. The link is stored in one normalised form.
"""
import re
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from core import db
from core.logger import get_logger
from editor import deletions
from editor import editor_service as svc
from editor import editor_store as es
from stream import twitch_client
from stream import youtube_client

log = get_logger("TwitchClips")

BAD_LINK = "Paste the Twitch or YouTube VOD link the clip came from"
NAME_MAX = 120
_TWITCH_HOSTS = ("twitch.tv", "www.twitch.tv", "m.twitch.tv")
_YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com")
_TWITCH_PATH = re.compile(r"/videos/([0-9]{1,20})/?")
_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}")


def parse_source(url) -> "tuple[str, str, str]":
    """(site, video id, normalised URL); ValueError(BAD_LINK) for anything else. A missing scheme is fine."""
    try:
        text = url.strip()
        u = urlsplit(text if "://" in text else f"https://{text}")
        if u.scheme not in ("http", "https"):
            raise ValueError
        host = u.netloc.lower()
        if host in _TWITCH_HOSTS:
            vid = _TWITCH_PATH.fullmatch(u.path)[1]
            return "twitch", vid, f"https://www.twitch.tv/videos/{vid}"
        if host == "youtu.be":
            vid = u.path.strip("/")
        elif host in _YOUTUBE_HOSTS and u.path.rstrip("/") == "/watch":
            vid = parse_qs(u.query)["v"][0]
        elif host in _YOUTUBE_HOSTS and u.path.startswith("/live/"):
            vid = u.path[len("/live/"):].rstrip("/")
        else:
            raise ValueError
        if not _YOUTUBE_ID.fullmatch(vid):
            raise ValueError
        return "youtube", vid, f"https://www.youtube.com/watch?v={vid}"
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError(BAD_LINK) from None


async def lookup(site, vid) -> "tuple[str | None, str | None]":
    """Best effort (title, local stream date); (None, None) when the site does not answer or knows no such video."""
    try:
        if site == "twitch":
            v = await twitch_client.video(vid)
        else:
            v = await youtube_client.video(vid)
        if not v:
            return None, None
        if site == "twitch":
            title, at = v["title"], v["created_at"]
        else:
            title = v["snippet"]["title"]
            at = (v.get("liveStreamingDetails") or {}).get("actualStartTime") or v["snippet"]["publishedAt"]
        return title, datetime.fromisoformat(at).astimezone().date().isoformat()
    except Exception as e:
        log.warning("%s video lookup failed: %s", site, type(e).__name__)
        return None, None


async def create(name, source_url, stream_date, game, actor) -> dict:
    """The project and its one edit. stream_date None means: take it from the source video."""
    if len(name) > NAME_MAX:
        raise ValueError(f"The name can be at most {NAME_MAX} characters")
    site, vid, url = parse_source(source_url)
    title, found = await lookup(site, vid)
    stream_date = stream_date or found
    if not stream_date:
        raise ValueError("Could not look up that VOD: stream_date is required")
    now = time.time()
    es._c()
    with db.transaction():
        pid = es.create_twitch_project(name, stream_date, url, title, now)
        edit = es.create_edit(pid, name, now)
        if game is not None:
            es.update_edit(edit["id"], game=game, now=now)
        es.record_event(actor, "project_created", f"New clip from Twitch: {name}", project_id=pid,
                        edit_id=edit["id"], now=now)
    try:
        await svc.ensure_project_folder(pid)
    except Exception as e:  # the first upload makes it; failing here would make a retry a duplicate project
        log.warning("no Drive folder yet for project %s: %s", pid, type(e).__name__)
    return {"project": es.get_project(pid), "edit": es.get_edit(edit["id"])}


async def set_source(project_id, source_url) -> None:
    p = es.get_project(project_id)
    if p["kind"] != "twitch":
        raise ValueError("Only a clip from Twitch has a source link")
    site, vid, url = parse_source(source_url)
    title, _ = await lookup(site, vid)
    if title is None and url == p["source_url"]:
        title = p["source_title"]
    deletions.ensure_project_not_deleting(project_id)  # after the await, right before the write
    es.set_project_source(project_id, url, title)
