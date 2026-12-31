"""Routes of auto-posting (docs/REELS.md, "Auto-posting"): the owner's under /api/reels (admin only), the pipeline's under
/api/reels-agent (X-Reels-Secret), and /api/reels-media/<token>, which Instagram fetches from."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import re
import time
from pathlib import Path

from aiohttp import web
from PIL import Image

from core import db
from core.config import config
from reel_review import post_common, post_instagram, post_youtube, posting
from reel_review.reels_api import _BAD_BODY, _KEY, _Fail, _agent, _body, _errors, _json, _person, _reel, _sync, _versions

MAX_COVER_BYTES = 8_000_000
MAX_SCREENSHOT_BYTES = 10_000_000
MAX_SCREENSHOTS = 8
MAX_FILE_BYTES = 300_000_000
MAX_PART_BYTES = 50 * 1024 * 1024
CHUNK = 256 * 1024
_SHA = re.compile(r"[0-9a-f]{64}")
_receiving: set[tuple[str, int]] = set()


def _newest(request):
    """The reel's newest version, which must be the one in the address."""
    key = request.match_info["key"]
    _reel(key)
    v = _versions(key)[0]
    if v["version"] != int(request.match_info["n"]):
        raise _Fail(409, "This is not the newest version of the reel", kind="new_version", version=v["version"])
    return key, v


# --- the owner ---------------------------------------------------------------------------------

@_person("admin")
async def get_posting(request, s):
    return _json(posting.overview(time.time()))


@_person("admin")
async def set_enabled(request, s):
    on = (await _body(request)).get("enabled")
    if not isinstance(on, bool):
        raise _Fail(400, "enabled must be true or false")
    if on and not posting.connected():
        raise _Fail(409, "Connect YouTube and Instagram first", kind="not_connected")
    config.set("posting_enabled", on)
    config.save()
    return _json({"enabled": on})


@_person("admin")
async def check_account(request, s):
    platform = request.match_info["platform"]
    return _json(await post_common.check(platform, (post_youtube if platform == "youtube" else post_instagram).check))


def _line(value, what: str) -> str:
    if not isinstance(value, str):
        raise _Fail(400, f"{what} must be text")
    return value.encode("utf-8", "replace").decode().replace("\0", "").replace("\r\n", "\n").strip()


@_person("admin")
async def set_texts(request, s):
    body, t = await _body(request), posting.texts()
    if not body.keys() & t.keys():
        raise _Fail(400, "Send description, hashtags or default_hashtags")
    if "description" in body:
        t["description"] = _line(body["description"], "The description")
    if "default_hashtags" in body:
        t["default_hashtags"] = posting.clean_tags(body["default_hashtags"])
    if "hashtags" in body:
        if not isinstance(body["hashtags"], dict):
            raise _Fail(400, "hashtags must be one list per game")
        t["hashtags"] = {_line(game, "A game"): posting.clean_tags(tags) for game, tags in body["hashtags"].items()}
        if any(not 0 < len(game) <= 40 for game in t["hashtags"]):
            raise _Fail(400, "A game's name is 1 to 40 characters")
        if len({game.casefold() for game in t["hashtags"]}) < len(body["hashtags"]):
            raise _Fail(400, "Each game can have one list")
    # The longest title allowed as well: a title saved later must still fit.
    posting.check_texts(["x" * 100, *posting.titles()], t["description"], posting.tag_lists(t))
    db.meta_set("reel_posting_texts", json.dumps(t, ensure_ascii=False))
    return _json(t)


@_person("admin")
async def get_reel(request, s):
    return _json(posting.reel_view(_reel(request.match_info["key"])))


def _title(body: dict) -> str:
    title = _line(body.get("title"), "The title")
    if posting.units(title) > 100:
        raise _Fail(400, "The title is over 100 characters")
    if re.search(r"[\x00-\x1f\x7f\u2028\u2029]", title):
        raise _Fail(400, "The title must be one line")
    t = posting.texts()
    posting.check_texts([title], t["description"], posting.tag_lists(t))
    return title


@_person("admin")
async def patch_reel(request, s):
    body, key, fields = await _body(request), request.match_info["key"], {}
    _reel(key)
    if "title" in body:
        fields["title"] = _title(body)
    for name in ("ai_made", "held"):
        if name in body:
            if not isinstance(body[name], bool):
                raise _Fail(400, f"{name} must be true or false")
            fields[name] = int(body[name])
    if not fields:
        raise _Fail(400, "Send title, ai_made or held")
    posting.set_fields(key, fields)
    return _json(posting.reel_view(_reel(key)))


@_person("admin")
async def cover_image(request, s):
    path = posting.cover_path(request.match_info["key"], request.match_info["id"])  # both match strict patterns
    if not path.is_file():
        raise _Fail(404, "This cover does not exist")
    return web.FileResponse(path, headers={"Content-Type": "image/jpeg", "Cache-Control": "private, max-age=86400"})


@_person("admin")
async def posted(request, s):
    url = (await _body(request)).get("url")
    if url is not None and (not isinstance(url, str) or len(url) > 300 or not re.fullmatch(
            r"https://(www\.|m\.)?(youtube\.com|youtu\.be|instagram\.com)/[!-~]+", url)):
        raise _Fail(400, "Paste the reel's https link on YouTube or Instagram")
    post_id = int(request.match_info["id"])
    posting.mark_posted(post_id, request.match_info["platform"], url)
    return _json(posting.post(post_id))


@_person("admin")
async def retry(request, s):
    post_id = int(request.match_info["id"])
    posting.retry(post_id, request.match_info["platform"], time.time())
    return _json(posting.post(post_id))


@_person("admin")
async def owner_statistics(request, s):
    return _json({"posts": posting.posts(snapshots=True)})


# --- covers ------------------------------------------------------------------------------------

def _is_cover(raw: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(raw), formats=["JPEG"]) as im:
            if im.size != (1080, 1920) or im.mode != "RGB":
                return False
            im.load()  # a file cut short fails here
            return True
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return False


def _number(request, name: str, most: float) -> float:
    try:
        value = float(request.query.get(name, ""))
    except ValueError:
        value = math.nan
    if not 0 <= value <= most:  # nan too
        raise _Fail(400, f"{name} must be a number from 0 to {most:g}")
    return round(value, 3)


async def _picture(request, most: int, what: str) -> bytes:
    raw = bytearray()
    try:
        async for chunk in request.content.iter_chunked(CHUNK):
            raw += chunk
            if len(raw) >= most:
                raise _Fail(413, f"{what} is over {most // 1_000_000} MB")
    except _BAD_BODY:
        raise _Fail(400, f"{what} did not arrive whole") from None
    return bytes(raw)


def _save(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        f.write(raw)
        _sync(f)
    os.replace(tmp, path)


async def _set_cover(request, by: str) -> web.Response:
    _newest(request)
    if request.content_type != "image/jpeg":
        raise _Fail(400, "The cover must be sent as image/jpeg")
    raw = await _picture(request, MAX_COVER_BYTES, "The cover")
    if not await asyncio.to_thread(_is_cover, raw):
        raise _Fail(400, "The cover must be a JPEG of 1080x1920")
    key, v = _newest(request)  # again: a new version may have come meanwhile. No await from here on
    s, x = min(_number(request, "s", v["duration_s"] + 1), v["duration_s"]), _number(request, "x", 1)
    old = posting._c().execute("SELECT * FROM reel_posting WHERE reel_key=?", (key,)).fetchone()
    if by != "owner" and old and old["cover_version"] == v["version"] and old["cover_by"] == "owner":
        return _json({"changed": False, "cover": posting.cover_view(key, old)})
    cover_id = hashlib.sha256(raw).hexdigest()[:16]
    _save(posting.cover_path(key, cover_id), raw)
    posting.set_fields(key, {"cover_version": v["version"], "cover_s": s, "cover_x": x, "cover_by": by, "cover_id": cover_id})
    if old:
        posting.drop_cover(key, old["cover_id"])
    return _json({"changed": True, "cover": posting.reel_view(_reel(key))["cover"]})


@_person("admin")
async def owner_cover(request, s):
    return await _set_cover(request, "owner")


@_agent
async def agent_cover(request):
    return await _set_cover(request, "antigravity")


# --- screenshots of the apps' statistics, for what no API gives --------------------------------

def _image_type(raw: bytes) -> str | None:
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as im:
            if im.width * im.height > 50_000_000:  # a small file can unpack to gigabytes
                return None
            im.load()
            return f"image/{im.format.lower()}"
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return None


def _shot(request):
    post_id, shot_id = int(request.match_info["id"]), request.match_info["shot"]
    row = posting._c().execute("SELECT * FROM reel_screenshots WHERE post_id=? AND id=?", (post_id, shot_id)).fetchone()
    if row is None:
        raise _Fail(404, "This screenshot does not exist")
    return row


@_person("admin")
async def add_screenshot(request, s):
    post_id, platform = int(request.match_info["id"]), request.match_info["platform"]
    if posting.post(post_id)["platforms"][platform]["state"] != "done":
        raise _Fail(409, "This reel is not posted there", kind="state")
    raw = await _picture(request, MAX_SCREENSHOT_BYTES, "The screenshot")
    kind = await asyncio.to_thread(_image_type, raw)
    if kind is None:
        raise _Fail(400, "A screenshot must be a PNG, JPEG or WebP picture")
    # From here on no await, so two at once cannot both be the eighth. The same picture again changes nothing.
    shot_id, there = hashlib.sha256(raw).hexdigest()[:16], posting.screenshots(post_id)
    if shot_id not in {x["id"] for x in there}:
        if len(there) >= MAX_SCREENSHOTS:
            raise _Fail(409, f"A reel can have {MAX_SCREENSHOTS} screenshots. Remove one first", kind="full")
        _save(posting.screenshot_path(post_id, shot_id), raw)
        posting._c().execute("INSERT INTO reel_screenshots (post_id, id, platform, type, added_at) VALUES (?,?,?,?,?)",
                             (post_id, shot_id, platform, kind, time.time()))
    return _json({"screenshots": posting.screenshots(post_id)})


@_person("admin")
async def remove_screenshot(request, s):
    row = _shot(request)
    posting._c().execute("DELETE FROM reel_screenshots WHERE post_id=? AND id=?", (row["post_id"], row["id"]))
    posting.screenshot_path(row["post_id"], row["id"]).unlink(missing_ok=True)
    return _json({"screenshots": posting.screenshots(row["post_id"])})


def _send_shot(request) -> web.FileResponse:
    row = _shot(request)
    path = posting.screenshot_path(row["post_id"], row["id"])
    if not path.is_file():
        raise _Fail(404, "This screenshot does not exist")
    return web.FileResponse(path, headers={"Content-Type": row["type"], "Cache-Control": "private, max-age=86400"})


@_person("admin")
async def owner_screenshot(request, s):
    return _send_shot(request)


@_agent
async def agent_screenshot(request):
    return _send_shot(request)


@_agent
async def read_screenshot(request):
    """What the pipeline read off the picture. Kept with the picture, never among the platforms' own numbers."""
    values = (await _body(request)).get("values")
    if not isinstance(values, dict):
        raise _Fail(400, "values must be an object")
    try:
        text = json.dumps(values, allow_nan=False)
    except ValueError:
        raise _Fail(400, "values must not hold NaN or Infinity") from None
    row = _shot(request)
    posting._c().execute('UPDATE reel_screenshots SET "read"=?, read_at=? WHERE post_id=? AND id=?',
                         (text, time.time(), row["post_id"], row["id"]))
    return _json({"screenshots": posting.screenshots(row["post_id"])})


# --- the pipeline ------------------------------------------------------------------------------

@_agent
async def agent_posting(request):
    return _json({"texts": posting.texts(), "reels": posting.waiting(), "owner_titles": posting.owner_titles()})


@_agent
async def suggest_title(request):
    body, key = await _body(request), request.match_info["key"]
    _reel(key)
    posting.set_fields(key, {"suggested_title": _title(body)})
    return _json(posting.reel_view(_reel(key)))


@_agent
async def agent_statistics(request):
    return _json({"posts": posting.posts(snapshots=True)})


def _not_receiving(key: str, version: int) -> None:
    if (key, version) in _receiving:
        raise _Fail(409, "Another part of this file is still coming in", kind="busy")


@_agent
async def start_file(request):
    body = await _body(request)
    sha, size = body.get("sha256"), body.get("size")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise _Fail(400, "sha256 must be 64 lowercase hex characters")
    if type(size) is not int or not 0 < size <= MAX_FILE_BYTES:
        raise _Fail(400, "size must be bytes, more than 0 and at most 300 MB")
    key, v = _newest(request)
    n = v["version"]
    row, path = posting.file_row(key, n), posting.file_path(key, n, sha)
    if row and (row["sha256"], row["size"]) == (sha, size) and path.is_file():
        return _json({"received": row["received"], "done": row["done_at"] is not None})
    if posting.running(key):
        raise _Fail(409, "This reel is being posted right now", kind="posting")
    if posting.all_done(key):
        raise _Fail(409, "This reel is posted; it needs no file any more", kind="posted")
    _not_receiving(key, n)
    path.parent.mkdir(parents=True, exist_ok=True)
    if row:
        posting.file_path(key, n, row["sha256"]).unlink(missing_ok=True)
    path.write_bytes(b"")
    posting._c().execute("INSERT OR REPLACE INTO reel_files (reel_key, version, sha256, size) VALUES (?,?,?,?)",
                         (key, n, sha, size))
    return _json({"received": 0, "done": False})


async def _write_part(request, path: Path, offset: int, size: int) -> None:
    got = 0
    with open(path, "r+b") as f:
        f.truncate(offset)  # what an earlier part left before it broke off
        f.seek(offset)
        try:
            async for chunk in request.content.iter_chunked(CHUNK):
                got += len(chunk)
                if got > size:
                    break
                f.write(chunk)
        except _BAD_BODY:
            got = -1
        if got != size:
            raise _Fail(400, "The part did not arrive whole")
        await asyncio.to_thread(_sync, f)


def _file_problem(path: Path, sha: str) -> str | None:
    with open(path, "rb") as f:
        head = f.read(12)
        f.seek(0)
        if hashlib.file_digest(f, "sha256").hexdigest() != sha:
            return "The file arrived wrong. Send it again"
    return None if head[4:8] == b"ftyp" and head[8:12] != b"qt  " else "The file is not an mp4"


@_agent
async def put_part(request):
    size, sha = request.content_length, request.query.get("sha256", "")
    if size is None:
        raise _Fail(411, "Content-Length is missing")
    if not 0 < size <= MAX_PART_BYTES:
        raise _Fail(413 if size else 400, "A part is more than 0 and at most 50 MB")
    key, v = _newest(request)
    n = v["version"]
    row, path = posting.file_row(key, n), posting.file_path(key, n, sha)
    if not _SHA.fullmatch(sha) or row is None or row["sha256"] != sha or not path.is_file():
        raise _Fail(409, "Start this file first", kind="start")
    offset = row["received"]
    if request.query.get("offset") != str(offset) or row["done_at"] is not None:
        raise _Fail(409, "The file goes on at another place", kind="offset", received=offset)
    if offset + size > row["size"]:
        raise _Fail(400, "The part goes past the end of the file")
    _not_receiving(key, n)
    _receiving.add((key, n))
    try:
        await _write_part(request, path, offset, size)
        received, problem = offset + size, None
        done = received == row["size"]
        if done:
            problem = await asyncio.to_thread(_file_problem, path, sha)
        saved = posting._c().execute(
            "UPDATE reel_files SET received=?, done_at=? WHERE reel_key=? AND version=? AND sha256=? AND received=?",
            (0 if problem else received, time.time() if done and not problem else None, key, n, sha, offset)).rowcount
    finally:
        _receiving.discard((key, n))
    if not saved:  # the reel was deleted, or got a new version, while the part came in
        raise _Fail(409, "Start this file first", kind="start")
    if problem:
        raise _Fail(400, problem, kind="sha256")
    return _json({"received": received, "done": done})


# --- the open route ----------------------------------------------------------------------------

@_errors
async def media(request):
    """Written out here, not a FileResponse, so it can slow down when the stream goes live."""
    found = posting.media_file(request.match_info["token"], time.time())
    if found is None or not found[0].is_file():
        raise _Fail(404, "Not found")
    path, kind = found
    size, ranged = path.stat().st_size, "Range" in request.headers
    try:
        start, stop, _ = request.http_range.indices(size)
    except ValueError:
        start, stop = size, size
    if ranged and start >= stop:
        return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    resp = web.StreamResponse(status=206 if ranged else 200, headers={
        "Content-Type": kind, "Accept-Ranges": "bytes", "Cache-Control": "no-store", "Content-Length": str(stop - start)})
    if ranged:
        resp.headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    await resp.prepare(request)
    if request.method != "HEAD":
        with open(path, "rb") as f:
            f.seek(start)
            while start < stop and (chunk := f.read(min(64 * 1024, stop - start))):
                await posting.pace(len(chunk))
                await resp.write(chunk)
                start += len(chunk)
    await resp.write_eof()
    return resp


def register_routes(app: web.Application) -> None:
    r, reel, version = app.router, f"/{{key:{_KEY}}}", r"/versions/{n:\d{1,6}}"
    # "posting" and "posts" have no "_", so they are never a reel's key.
    r.add_get("/api/reels/posting", get_posting)
    r.add_put("/api/reels/posting/enabled", set_enabled)
    r.add_put("/api/reels/posting/texts", set_texts)
    r.add_post("/api/reels/posting/accounts/{platform:youtube|instagram}/check", check_account)
    r.add_get("/api/reels/posting/statistics", owner_statistics)
    at = r"/api/reels/posts/{id:\d{1,15}}/{platform:youtube|instagram}"
    r.add_post(f"{at}/posted", posted)
    r.add_post(f"{at}/retry", retry)
    r.add_post(f"{at}/screenshots", add_screenshot)
    shot = r"/posts/{id:\d{1,15}}/screenshots/{shot:[0-9a-f]{16}}"
    r.add_get(f"/api/reels{shot}", owner_screenshot)
    r.add_delete(f"/api/reels{shot}", remove_screenshot)
    r.add_get(f"/api/reels-agent{shot}", agent_screenshot)
    r.add_put(f"/api/reels-agent{shot}/values", read_screenshot)
    r.add_get(f"/api/reels{reel}/posting", get_reel)
    r.add_patch(f"/api/reels{reel}/posting", patch_reel)
    r.add_get(f"/api/reels{reel}/covers/{{id:[0-9a-f]{{16}}}}.jpg", cover_image)
    r.add_put(f"/api/reels{reel}{version}/cover", owner_cover)
    r.add_get("/api/reels-agent/posting", agent_posting)
    r.add_get("/api/reels-agent/statistics", agent_statistics)
    r.add_put(f"/api/reels-agent/reels{reel}{version}/cover", agent_cover)
    r.add_put(f"/api/reels-agent/reels{reel}/title", suggest_title)
    r.add_post(f"/api/reels-agent/reels{reel}{version}/file", start_file)
    r.add_put(f"/api/reels-agent/reels{reel}{version}/file", put_part)
    r.add_get("/api/reels-media/{token:[A-Za-z0-9_-]{43}}", media)
