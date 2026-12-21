"""
Every /api/editor/* route. auth_middleware already lets both roles in (EDITOR_PATHS);
anything only the streamer may do is checked HERE, never left to the UI.

Handlers stay thin: parse, call one module function, map its exceptions.
"""
import base64
import binascii
import functools
import json
import math
import re
import time

from aiohttp import web

from core import auth
from core import db
from core.config import config
from editor import deletions
from editor import editor_bell
from editor import editor_comments as ec
from editor import editor_personal as ep
from editor import editor_quota as eq
from editor import editor_service as svc
from editor import editor_store as es
from editor import gdrive
from editor import gdrive_oauth
from editor import leaves
from editor import notices
from editor import notify_outbox
from editor import references as refs
from editor import share_links as sl
from editor import transcripts as tr
from editor import twitch_clips
from core import scheduler

ONLY_STREAMER = "Only the streamer can do this."
NOT_CONNECTED = "Google Drive isn't connected - connect it from the dashboard."
DRIVE_PROBLEM = "Google Drive had a problem - try again."


class _Fail(Exception):
    def __init__(self, status, error, **extra):
        super().__init__(error)
        self.status = status
        self.payload = {"error": error, **extra}


def _route(handler):
    """Runs a handler as (request, me) and turns every expected failure into a JSON error."""
    mapped = map_errors(handler)

    @functools.wraps(handler)
    async def wrapped(request):
        me = auth.session_for(request)
        if me is None:  # the middleware already refused these; belt and braces
            return web.json_response({"error": "Not authenticated"}, status=401)
        return await mapped(request, me)
    return wrapped


def map_errors(handler):
    """Turns every expected failure into a JSON error. Also used by uploader_api, which has no session."""
    @functools.wraps(handler)
    async def wrapped(*args):
        try:
            return await handler(*args)
        except _Fail as e:
            return web.json_response(e.payload, status=e.status)
        except ec.ClientIdTaken as e:
            return web.json_response({"error": str(e)}, status=409)
        except svc.Unavailable as e:
            return web.json_response({"error": str(e)}, status=e.status)
        except svc.DriveFull as e:
            return web.json_response({"error": "Drive is too full for this file", "needed": e.needed,
                                      "free": e.free}, status=507)
        except gdrive.DriveNotConnected:
            return web.json_response({"error": NOT_CONNECTED}, status=503)
        except gdrive.DriveError:
            return web.json_response({"error": DRIVE_PROBLEM}, status=502)
        except deletions.NotFound as e:
            return web.json_response({"error": str(e)}, status=404)
        except deletions.ConfirmMismatch:
            return web.json_response({"error": "Type the name exactly to confirm"}, status=400)
        except PermissionError as e:  # includes deletions.NotAllowed
            return web.json_response({"error": str(e) or ONLY_STREAMER}, status=403)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
    return wrapped


def _admin(me):
    if me["role"] != "admin":
        raise _Fail(403, ONLY_STREAMER)


_ID = r"\d{1,18}"  # fits SQLite's signed 64-bit INTEGER; longer is simply not found
_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")


def _id(request, key="id"):
    return int(request.match_info[key])  # routes only match _ID


def _found(row):
    if row is None:
        raise _Fail(404, "Not found")
    return row


async def _body(request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise _Fail(400, "The request body must be JSON")
    if not isinstance(body, dict):
        raise _Fail(400, "The request body must be a JSON object")
    return body


def _text(body, key, *, required=True):
    v = body.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v.strip():
        raise _Fail(400, f"{key} must be a non-empty string")
    return v.strip()


def _seconds(v):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise _Fail(400, "Times must be numbers of seconds")
    return float(v)


def _int(body, key):
    v = body.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise _Fail(400, f"{key} must be a whole number")
    return v


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _date(v):
    if not isinstance(v, str) or not _DATE.fullmatch(v):
        raise _Fail(400, "stream_date must be YYYY-MM-DD")
    try:
        time.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise _Fail(400, "stream_date must be YYYY-MM-DD")
    return v


_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _client_id(body):
    v = body.get("client_id")
    if v is None:
        return None
    if not isinstance(v, str) or not _CLIENT_ID.fullmatch(v):
        raise _Fail(400, "client_id is not valid")
    return v


def _ok(data, status=200):
    return web.json_response(data, status=status)


def _project(id):
    p = es.get_project(id)
    return _found(None if p is None or p["deleted_at"] is not None else p)


def _project_view(p):
    return {k: v for k, v in p.items() if k != "vod_upload_url"}


def _edit(id):
    """An edit, 404 if it or its project is gone."""
    t = _found(es.get_edit(id))
    _project(t["project_id"])
    return t


def _iteration(id):
    it = _found(es.get_iteration(id))
    _edit(it["edit_id"])
    return it


def _comment(id):
    c = _found(ec._comment(id))
    _iteration(c["iteration_id"])
    return c


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"  # carries a live access token
    return resp


def _latest_ready(edit_id):
    return next((i for i in reversed(es.list_iterations(edit_id)) if i["status"] == "ready"), None)


def _open_comments(latest):
    """Unresolved comments (carried-over ones included) on an edit's latest ready iteration."""
    return [] if latest is None else [c for c in ec.comments_for_iteration(latest["id"]) if not c["resolved"]]


def _iteration_view(it, with_upload_url=False):
    """The upload URL is a bearer credential for the upload: only the single-iteration GET carries it."""
    view = {k: v for k, v in it.items() if k != "thumbnail" and (with_upload_url or k != "upload_url")}
    view["has_thumbnail"] = it.get("thumbnail") is not None
    view["checks"] = json.loads(it["checks_json"]) if it.get("checks_json") else None
    return view


# -- who am I --

@_route
async def me(request, me):
    kit = db.meta_get("gdrive_brand_kit")
    view = {"username": me["username"], "role": me["role"],
            "brand_kit_url": f"https://drive.google.com/drive/folders/{kit}" if kit else None}
    if me["role"] == "editor":  # for the browser's own Google sign-in; a client id is public
        if config.get("editor_google_signin", True) is not False:  # off: no client id, so no sign-in banner
            view["google_client_id"] = config.get("gdrive_client_id", "")
        view["editor_google_email"] = config.get("editor_google_email", "")
    return _ok(view)


# -- home and the fix list (projects in project-delete limbo show in neither) --

def _live_projects():
    return [p for p in es.list_projects() if not deletions.has_live_request("project", p["id"])]


def _open_edits(projects):
    """(project, edit, latest ready iteration, its unresolved comments) for every edit with any."""
    for p in projects:
        for t in es.list_edits(p["id"]):
            latest = _latest_ready(t["id"])
            open_comments = _open_comments(latest)
            if open_comments:
                yield p, t, latest, open_comments


@_route
async def home(request, me):
    live = _live_projects()
    ready = [p for p in live if p["vod_status"] == "ready" and p["kind"] != "twitch"]
    edits = list(_open_edits(live))

    def row(p, t, it, cs, **more):
        fixed = sum(c["fixed_at"] is not None for c in cs)
        return {"edit": t, "project_name": p["name"], "latest_iteration_id": it["id"],
                "latest_version": it["version"], "open_comments": len(cs) - fixed, "fixed_comments": fixed, **more}
    view = {"vods_ready": [_project_view(p) for p in ready if p["download_clicked_at"] is None],
            "deletes_to_confirm": [_project_view(p) for p in ready if p["download_clicked_at"] is not None
                                   and not deletions.has_live_request("vod", p["id"])],
            # open_comments: still to fix; fixed_comments: marked Fixed, waiting for the streamer to resolve
            "open_edits": sorted((row(*e) for e in edits), key=lambda x: -x["open_comments"]),
            "notices": notices.list_all()}
    if me["role"] == "admin":  # the streamer's own comments still open, counted per edit
        mine = [(p, t, it, [c for c in cs if c["author"].lower() == me["username"].lower()])
                for p, t, it, cs in edits]
        view["my_open_comments"] = [row(*e) for e in mine if e[3]]
    return _ok(view)


@_route
async def fix_list(request, me):
    items = [{"comment": c, "edit_id": t["id"], "edit_name": t["name"], "project_id": p["id"],
              "iteration_id": it["id"], "version": it["version"]}
             for p, t, it, cs in _open_edits(_live_projects()) for c in cs]
    fixed = sum(i["comment"]["fixed_at"] is not None for i in items)
    return _ok({"items": sorted(items, key=lambda i: (i["comment"]["created_at"], i["comment"]["id"])),
                "open": len(items) - fixed, "fixed": fixed})


# -- projects --

@_route
async def list_projects(request, me):
    projects = [{**_project_view(p), "has_new": any(ep.edit_has_new(me["username"], t["id"]) for t in es.list_edits(p["id"]))}
                for p in es.list_projects()]
    return _ok({"projects": projects})


@_route
async def get_project(request, me):
    p = _project(_id(request))
    edits = []
    for t in es.list_edits(p["id"]):
        latest = _latest_ready(t["id"])
        edits.append({**t, "has_new": ep.edit_has_new(me["username"], t["id"]),
                      "latest_version": latest and latest["version"],
                      "latest_iteration_id": latest and latest["id"], "open_comments": len(_open_comments(latest))})
    return _ok({"project": _project_view(p), "edits": edits})


@_route
async def update_project(request, me):
    """name, or source_url of a clip from Twitch, or both. Renaming is the streamer's; either role may fix the
    source link of a clip from Twitch (the editor is the one who makes those)."""
    p = _project(_id(request))
    body = await _body(request)
    if not (p["kind"] == "twitch" and set(body) == {"source_url"}):
        _admin(me)
    name = _text(body, "name", required="source_url" not in body)
    if "source_url" in body:
        await twitch_clips.set_source(p["id"], body["source_url"])
    if name is not None:
        es.rename_project(p["id"], name)
    return _ok(_project_view(es.get_project(p["id"])))


@_route
async def create_twitch_clip(request, me):
    body = await _body(request)
    stream_date, game = body.get("stream_date"), body.get("game")
    if game is not None and not isinstance(game, str):
        raise _Fail(400, "game must be a string or null")
    got = await twitch_clips.create(_text(body, "name"), body.get("source_url"),
                                    _date(stream_date) if stream_date not in (None, "") else None, game, me["username"])
    return _ok({"project": _project_view(got["project"]), "edit": got["edit"]}, 201)


@_route
async def download_project(request, me):
    p = _project(_id(request))
    if p["kind"] == "twitch":
        raise _Fail(404, "This project has no VOD")
    if not p["vod_file_id"]:
        raise ValueError("No file to open yet")
    # Only the editor's click counts: it is what lets the editor delete the VOD afterwards. Recorded with no
    # Drive call (the site downloads from Google directly) and no token handed out: the site ignores the body.
    if me["role"] == "editor":
        es.record_download_click(p["id"])
    return _no_store(_ok({"ok": True}))


@_route
async def create_edit(request, me):
    p = _project(_id(request))
    body = await _body(request)
    return _ok(svc.create_edit(p["id"], _text(body, "name"), me["username"]), 201)


# -- tapes and reels --

@_route
async def combine_tapes(request, me):
    body = await _body(request)
    ids = body.get("project_ids")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise _Fail(400, "project_ids must be a list of whole numbers")
    return _ok(svc.combine_tapes(ids, _text(body, "name"), me["username"]))


@_route
async def uncombine(request, me):
    t = _edit(_id(request))
    return _ok({"reels": svc.uncombine(t["id"], me["username"])})


# -- edits --

@_route
async def get_edit(request, me):
    t = _edit(_id(request))
    ep.mark_edit_seen(me["username"], t["id"])
    return _ok({"edit": t, "iterations": [_iteration_view(i) for i in es.list_iterations(t["id"])]})


@_route
async def update_edit(request, me):
    t = _edit(_id(request))
    body = await _body(request)
    status = body.get("status")
    # Finalising, or undoing a final, is the streamer's call.
    if status is not None and me["role"] != "admin" and (status == "final" or t["status"] == "final"):
        raise _Fail(403, ONLY_STREAMER)
    notes = body.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise _Fail(400, "notes must be a string")
    exempt = body.get("quota_exempt")
    if exempt is not None:
        _admin(me)  # whether an edit counts toward the quota is the streamer's call
        if not isinstance(exempt, bool):
            raise _Fail(400, "quota_exempt must be true or false")
    game = {}
    if "game" in body:  # either role: the edit's game, matched against quota format items
        if body["game"] is not None and not isinstance(body["game"], str):
            raise _Fail(400, "game must be a string or null")
        game = {"game": body["game"]}
    return _ok(es.update_edit(t["id"], name=_text(body, "name", required=False), notes=notes, status=status,
                              quota_exempt=exempt, **game))


@_route
async def quota(request, me):
    return _ok(eq.summary())


@_route
async def games(request, me):
    return _ok({"games": eq.games()})


@_route
async def quota_default(request, me):
    _admin(me)
    body = await _body(request)
    eq.set_default(body.get("name"), body.get("items"), time.time())
    return _ok(eq.summary())


@_route
async def quota_format_create(request, me):
    _admin(me)
    body = await _body(request)
    eq.create_format(body.get("name"), body.get("items"), body.get("start_date"), body.get("end_date"), time.time())
    return _ok(eq.summary())


@_route
async def quota_format_stop(request, me):
    _admin(me)
    _found(eq.get_format(_id(request)))
    body = await _body(request) if request.can_read_body else {}
    eq.stop_format(_id(request), body.get("date"), time.time())
    return _ok(eq.summary())


@_route
async def quota_format_delete(request, me):
    _admin(me)
    _found(eq.get_format(_id(request)))
    eq.delete_format(_id(request), time.time())
    return _ok(eq.summary())


@_route
async def quota_targets(request, me):
    _admin(me)
    body = await _body(request)
    try:
        return _ok(eq.set_targets(body.get("videos"), body.get("reels"), time.time()))
    except ValueError as e:
        raise _Fail(400, str(e))


@_route
async def quota_start(request, me):
    _admin(me)
    body = await _body(request)
    try:
        eq.set_start_week(str(body.get("week", "")), time.time())
    except ValueError as e:
        raise _Fail(400, str(e))
    return _ok(eq.summary())


@_route
async def quota_excused(request, me):
    _admin(me)
    body = await _body(request)
    excused = body.get("excused")
    note = body.get("note", "")
    if not isinstance(excused, bool) or not isinstance(note, str):
        raise _Fail(400, "excused must be true or false and note a string")
    try:
        eq.set_excused(str(body.get("week", "")), excused, note)
    except ValueError as e:
        raise _Fail(400, str(e))
    return _ok(eq.summary())


@_route
async def start_iteration(request, me):
    t = _edit(_id(request))
    body = await _body(request)
    size = _int(body, "size")
    if size <= 0:
        raise _Fail(400, "size must be positive")
    # The browser probes the file; its shape decides (or must keep) the kind. Checked here before Drive is asked,
    # and again with the version row after the awaits, which is where it is saved.
    shape = (body.get("width"), body.get("height"), body.get("duration_s"))
    es.detect_kind(t, *shape, save=False)
    return _ok(await svc.start_iteration_upload(t["id"], _text(body, "filename"), size, _text(body, "mime"), shape))


# -- iterations --

@_route
async def complete_iteration(request, me):
    it = _iteration(_id(request))
    file_id = _text(await _body(request), "file_id")
    if not _FILE_ID.fullmatch(file_id):
        raise _Fail(400, "file_id is not a Drive file id")
    return _ok(_iteration_view(await svc.complete_iteration_upload(it["id"], file_id, me["username"])))


@_route
async def renew_session(request, me):
    it = _iteration(_id(request))
    mime = (await _body(request)).get("mime") if request.can_read_body else None
    if not isinstance(mime, str) or not mime:
        mime = "application/octet-stream"
    url = await svc.renew_iteration_upload(it["id"], mime)
    if url is None:
        raise _Fail(409, "This version is not uploading")
    return _no_store(_ok({"upload_url": url}))


@_route
async def abandon_iteration(request, me):
    """Cancel in the browser: stop the version counting as uploading, so deletes aren't blocked for 8 days."""
    it = _iteration(_id(request))
    if not es.abandon_iteration(it["id"]):
        raise _Fail(409, "This version is not uploading")
    return _ok(_iteration_view(es.get_iteration(it["id"])))


@_route
async def start_over(request, me):
    _admin(me)
    it = _iteration(_id(request))
    return _ok({"resolved": ec.start_over(it["id"], me["username"])})


@_route
async def get_iteration(request, me):
    it = _iteration(_id(request))
    return _ok({"iteration": _iteration_view(it, with_upload_url=True), "comments": ec.comments_for_iteration(it["id"]),
                "position_s": ep.get_position(me["username"], it["id"])})


@_route
async def get_thumbnail(request, me):
    it = _iteration(_id(request))
    return web.Response(body=_found(it["thumbnail"]), content_type="image/jpeg",
                        headers={"X-Content-Type-Options": "nosniff"})


@_route
async def put_media(request, me):
    it = _iteration(_id(request))
    body = await _body(request)
    checks_json = thumbnail = None
    if body.get("checks") is not None:
        checks_json = json.dumps(body["checks"])
        if len(checks_json.encode()) > es.CHECKS_MAX_BYTES:
            raise _Fail(413, "The checks are too large")
    if body.get("thumbnail_b64") is not None:
        try:
            thumbnail = base64.b64decode(body["thumbnail_b64"], validate=True)
        except (binascii.Error, TypeError, ValueError):
            raise _Fail(400, "The thumbnail is not valid base64")
        if len(thumbnail) > es.THUMBNAIL_MAX_BYTES:
            raise _Fail(413, "The thumbnail is too large")
    return _ok(_iteration_view(es.set_iteration_media(it["id"], checks_json=checks_json, thumbnail=thumbnail)))


@_route
async def media_link(request, me):
    it = _iteration(_id(request))
    return _no_store(_ok(await svc.media_link(me["role"], iteration_id=it["id"])))


@_route
async def project_media_link(request, me):
    """The VOD (or tape source) for the site's Fast download: both roles, but only the admin gets a token (in the body)."""
    p = _project(_id(request))
    return _no_store(_ok(await svc.media_link(me["role"], project_id=p["id"])))


@_route
async def put_position(request, me):
    it = _iteration(_id(request))
    pos = _seconds((await _body(request)).get("position_s"))
    if pos is None or pos < 0:
        raise _Fail(400, "position_s must be a number of seconds")
    ep.set_position(me["username"], it["id"], pos)
    return _ok({"position_s": pos})


@_route
async def mark_seen(request, me):
    it = _iteration(_id(request))
    return _ok({"previous_seen_at": ep.mark_iteration_seen(me["username"], it["id"])})


# -- comments --

@_route
async def add_comment(request, me):
    it = _iteration(_id(request))
    body = await _body(request)
    if body.get("kind") not in ec.KINDS:
        raise _Fail(400, "kind must be one of fix, keep, question")
    text = body.get("body")
    if not isinstance(text, str):
        raise _Fail(400, "body must be a string")
    cid = _client_id(body)
    repeat = ec.by_client_id("comments", cid, me["username"], it["id"]) is not None
    return _ok(ec.add_comment(it["id"], me["username"], body["kind"], text,
                              _seconds(body.get("start_s")), _seconds(body.get("end_s")), client_id=cid,
                              attachment_ids=body.get("attachment_ids")),
               200 if repeat else 201)


@_route
async def edit_comment(request, me):
    c = _comment(_id(request))
    body = await _body(request)
    for key in ("body", "kind"):
        if body.get(key) is not None and not isinstance(body[key], str):
            raise _Fail(400, f"{key} must be a string")
    return _ok(ec.edit_comment(c["id"], me["username"], body=body.get("body"), kind=body.get("kind")))


@_route
async def add_reply(request, me):
    c = _comment(_id(request))
    body = await _body(request)
    text = body.get("body")
    if not isinstance(text, str):
        raise _Fail(400, "body must be a string")
    cid = _client_id(body)
    repeat = ec.by_client_id("replies", cid, me["username"], c["id"]) is not None
    return _ok(ec.add_reply(c["id"], me["username"], text, client_id=cid, attachment_ids=body.get("attachment_ids")),
               200 if repeat else 201)


# -- share links and guest notes (streamer only) --

@_route
async def create_share(request, me):
    _admin(me)
    it = _iteration(_id(request))
    hours = (await _body(request)).get("hours", sl.DEFAULT_HOURS)
    return _no_store(_ok(await sl.create(it["id"], hours, me["username"]), 201))


@_route
async def list_shares(request, me):
    _admin(me)
    return _ok({"links": sl.list_live()})


@_route
async def revoke_share(request, me):
    _admin(me)
    return _ok({"revoked": await sl.revoke(_id(request))})


@_route
async def guest_notes(request, me):
    _admin(me)
    return _ok({"guests": sl.pending(_iteration(_id(request))["id"])})


@_route
async def approve_notes(request, me):
    _admin(me)
    return _ok({"approved": sl.approve((await _body(request)).get("ids"), me["username"])})


@_route
async def reject_notes(request, me):
    _admin(me)
    return _ok({"rejected": sl.reject((await _body(request)).get("ids"))})


# -- attachments --

@_route
async def start_attachment(request, me):
    it = _iteration(_id(request))
    body = await _body(request)
    return _no_store(_ok(await svc.start_attachment_upload(it["id"], me["username"], body.get("name"),
                                                           body.get("size"), body.get("mime")), 201))


@_route
async def complete_attachment(request, me):
    file_id = _text(await _body(request), "file_id")
    if not _FILE_ID.fullmatch(file_id):
        raise _Fail(400, "file_id is not a Drive file id")
    a = await svc.complete_attachment_upload(_id(request), me["username"], file_id)
    return _ok({k: a[k] for k in ("id", "name", "mime", "size", "drive_file_id", "status")})


@_route
async def attachment_link(request, me):
    return _no_store(_ok(await svc.attachment_media_link(_id(request), me["role"])))


@_route
async def set_resolved(request, me):
    _admin(me)
    it = _iteration(_id(request, "iid"))
    resolved = (await _body(request)).get("resolved")
    if not isinstance(resolved, bool):
        raise _Fail(400, "resolved must be true or false")
    state = ec.set_resolved(_id(request, "cid"), it["id"], resolved, me["username"])
    return _ok({**state, "resolved": bool(state["resolved"])})


@_route
async def set_fixed(request, me):
    """The editor's "Fixed" mark; the streamer may set or clear it too."""
    c = _comment(_id(request))
    fixed = (await _body(request)).get("fixed")
    if not isinstance(fixed, bool):
        raise _Fail(400, "fixed must be true or false")
    return _ok(ec.set_fixed(c["id"], fixed, me["username"]))


@_route
async def search(request, me):
    q = request.query.get("q", "")
    hits = ec.search(q)
    for h in tr.search(q):  # after the comment hits; snippet/start_s keep the comment hit's keys
        hits.append({"kind": "transcript", "comment_id": None, **h, "snippet": h["text"], "start_s": h["start"]})
    hits += refs.search(q)
    return _ok({"hits": hits})


# -- recommended reels (references.py) --

def _ref(request):
    rid = _id(request)
    _found(refs.get(rid))
    return rid


@_route
async def list_refs(request, me):
    qs = request.query
    return _ok({"refs": refs.list_refs(qs.get("q", ""), qs.get("game", ""), qs.get("tag", ""),
                                       qs.get("status", "live"), qs.get("folder", ""))})


@_route
async def ref_folders(request, me):
    return _ok({"folders": refs.folders()})


@_route
async def set_ref_folder(request, me):
    rid = _ref(request)
    b = await _body(request)
    if "folder" not in b:
        raise _Fail(400, "folder is required (a name, or null for none)")
    return _ok(refs.set_folder(rid, me["role"], b["folder"]))


@_route
async def create_ref(request, me):
    _admin(me)
    b = await _body(request)
    return _ok(await refs.create_link_reading_length(me["username"], b.get("url"), b.get("title"), b.get("game"),
                                                     b.get("tags"), b.get("duration_s")), 201)


@_route
async def start_ref_upload(request, me):
    _admin(me)
    b = await _body(request)
    return _no_store(_ok(await refs.start_upload(me["username"], b.get("title"), b.get("size"), b.get("mime"),
                                                 b.get("source_url"), b.get("game"), b.get("tags"),
                                                 b.get("duration_s")), 201))


@_route
async def complete_ref_upload(request, me):
    _admin(me)
    file_id = _text(await _body(request), "file_id")
    if not _FILE_ID.fullmatch(file_id):
        raise _Fail(400, "file_id is not a Drive file id")
    return _ok(await refs.complete(_id(request), file_id, me["username"]))


@_route
async def update_ref(request, me):
    _admin(me)
    rid = _ref(request)
    b = await _body(request)
    game = b["game"] if "game" in b else ...
    return _ok(refs.update(rid, title=b.get("title"), game=game, tags=b.get("tags")))


@_route
async def ref_progress(request, me):
    rid = _ref(request)
    b = await _body(request)
    return _ok(refs.record_progress(rid, me["role"], b.get("played"), b.get("duration_s")))


@_route
async def ref_view(request, me):
    rid = _ref(request)
    b = await _body(request)
    return _ok(refs.record_view(rid, me["role"], b.get("play_pressed"), b.get("visible_s")))


@_route
async def archive_ref(request, me):
    return _ok(refs.set_archived(_ref(request), me["role"], True))


@_route
async def unarchive_ref(request, me):
    return _ok(refs.set_archived(_ref(request), me["role"], False))


@_route
async def delete_ref(request, me):
    _admin(me)
    await refs.delete(_ref(request), me["role"])
    return _ok({"ok": True})


@_route
async def ref_media_link(request, me):
    return _no_store(_ok(await refs.media_link(_id(request), me["role"])))


# -- transcripts (both roles) --

def _transcriber_view():
    last_seen = db.meta_get("transcriber_last_seen")
    return {**tr.settings(), "last_seen": float(last_seen) if last_seen else None, **tr.queue_status()}


@_route
async def get_transcriber(request, me):
    return _ok(_transcriber_view())


@_route
async def put_transcriber(request, me):
    body = await _body(request)
    for key in ("enabled", "auto"):
        if body.get(key) is not None and not isinstance(body[key], bool):
            raise _Fail(400, f"{key} must be true or false")
    tr.set_settings(body.get("enabled"), body.get("auto"))
    return _ok(_transcriber_view())


@_route
async def request_transcript(request, me):
    it = _iteration(_id(request))
    if it["status"] != "ready":
        raise _Fail(409, "This version is not ready")
    return _ok(tr.request(it["id"], me["username"]))


@_route
async def get_transcript(request, me):
    row = tr.get(_iteration(_id(request))["id"])
    if row is None:
        return _ok({"status": "none", "segments": None, "error": None})
    return _ok({"status": row["status"], "segments": row["segments"], "error": row["error"]})


@_route
async def edit_transcript_line(request, me):
    it = _iteration(_id(request))
    try:
        index = int(request.match_info["index"])
    except ValueError:
        raise _Fail(400, "No such line")
    body = await _body(request)
    try:
        row = tr.edit_line(it["id"], index, body.get("text"), me["username"])
    except tr.NotDone as e:
        raise _Fail(409, str(e))
    except ValueError as e:
        raise _Fail(400, str(e))
    return _ok({"status": row["status"], "segments": row["segments"], "error": row["error"]})


# -- notification bell (both roles; whose bell is always the session's, never a parameter) --

def _non_negative_int(v):
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 10**18:  # 18 digits, as _ID
        raise _Fail(400, "Expected a non-negative integer id")
    return v


@_route
async def notifications(request, me):
    after = request.query.get("after")
    if after is not None:
        if not after.isdigit() or len(after) > 18:
            raise _Fail(400, "after must be an event id")
        after = int(after)
    return _ok(editor_bell.feed(me["username"], after_id=after))


@_route
async def notifications_seen(request, me):
    """{up_to_id} marks everything up to it, {ids: [..]} just those items (up to 500); either or both."""
    body = await _body(request)
    up_to, ids = body.get("up_to_id"), body.get("ids")
    if up_to is None and ids is None:
        raise _Fail(400, "Send up_to_id or ids")
    if ids is not None and (not isinstance(ids, list) or len(ids) > 500):
        raise _Fail(400, "ids must be a list of at most 500 event ids")
    editor_bell.mark_seen(me["username"], None if up_to is None else _non_negative_int(up_to),
                          [_non_negative_int(i) for i in ids or ()])
    return _ok({"ok": True})


# -- to-dos (owner only: another user's id is simply not found) --

@_route
async def list_todos(request, me):
    return _ok({"todos": ep.list_todos(me["username"])})


@_route
async def add_todo(request, me):
    return _ok(ep.add_todo(me["username"], (await _body(request)).get("text")), 201)


@_route
async def update_todo(request, me):
    body = await _body(request)
    done = body.get("done")
    if done is not None and not isinstance(done, bool):
        raise _Fail(400, "done must be true or false")
    return _ok(_found(ep.update_todo(me["username"], _id(request), text=body.get("text"), done=done)))


@_route
async def delete_todo(request, me):
    if not ep.delete_todo(me["username"], _id(request)):
        raise _Fail(404, "Not found")
    return _ok({"deleted": True})


# -- the editor's leave (both roles take; the editor cancels only his own days not yet past) --

@_route
async def list_leaves(request, me):
    return _ok(leaves.view())


@_route
async def take_leave(request, me):
    body = await _body(request)
    leaves.take(body.get("kind"), body.get("from"), body.get("to"), body.get("note"), me["username"])
    return _ok(leaves.view(), 201)


@_route
async def cancel_leave(request, me):
    _found(leaves.cancel(_id(request), me["username"]))
    return _ok(leaves.view())


# -- notice board (the streamer writes, the editor reads and says "Got it") --

@_route
async def list_notices(request, me):
    return _ok({"notices": notices.list_all()})


@_route
async def add_notice(request, me):
    _admin(me)
    return _ok(notices.create((await _body(request)).get("text"), me["username"]), 201)


@_route
async def update_notice(request, me):
    _admin(me)
    return _ok(_found(notices.update(_id(request), (await _body(request)).get("text"))))


@_route
async def delete_notice(request, me):
    _admin(me)
    if not notices.delete(_id(request)):
        raise _Fail(404, "Not found")
    return _ok({"deleted": True})


@_route
async def notice_seen(request, me):
    if me["role"] != "editor":
        raise _Fail(403, "Only the editor can mark a notice seen.")
    return _ok(_found(notices.mark_seen(_id(request))))


# -- deletions (deletions.py enforces who may delete and undo what) --

@_route
async def request_delete(request, me):
    body = await _body(request)
    confirm = body.get("confirm")
    if not isinstance(confirm, str):
        raise _Fail(400, "confirm must be a string")
    return _ok(deletions.request_delete(body.get("kind"), _int(body, "target_id"), confirm,
                                        username=me["username"], role=me["role"]), 202)


@_route
async def undo_delete(request, me):
    return _ok(deletions.undo(_id(request), username=me["username"], role=me["role"]))


@_route
async def pending_deletes(request, me):
    return _ok({"pending": deletions.pending()})


# -- admin: storage, scheduler, Drive --

@_route
async def drive_space(request, me):
    """Both roles: the editor uploads versions too, and the site checks space before each one."""
    return _ok(await svc.free_space())


@_route
async def storage(request, me):
    _admin(me)
    # The clock gate and the outbox never need Drive: a Drive outage must not hide "Trust the clock again".
    try:
        view = await svc.storage_view()
    except (gdrive.DriveNotConnected, gdrive.DriveError) as e:
        view = {"quota": None, "files": None, "pending_deletes": deletions.pending(),
                "drive_error": NOT_CONNECTED if isinstance(e, gdrive.DriveNotConnected) else DRIVE_PROBLEM}
    return _ok({**view, "scheduler": scheduler.status(), "discord": notify_outbox.status()})


@_route
async def reset_clock(request, me):
    _admin(me)
    now = time.time()
    scheduler.reset_clock(now)
    deletions.clamp_after_clock_reset(now)  # here, not in scheduler: it must not import deletions
    return _ok(scheduler.status())


@_route
async def drive_status(request, me):
    _admin(me)
    out = {"connected": True, "layout": all(db.meta_get(k) for k in gdrive_oauth._LAYOUT)}
    try:
        out["quota"] = await svc.free_space()
    except gdrive.DriveNotConnected:
        out["connected"] = False
    except gdrive.DriveError:
        out["error"] = DRIVE_PROBLEM
    return _ok(out)


def register_routes(app: web.Application) -> None:
    r = app.router
    p = "/api/editor"
    r.add_get(f"{p}/me", me)
    r.add_get(f"{p}/home", home)
    r.add_get(f"{p}/fix-list", fix_list)
    r.add_get(f"{p}/projects", list_projects)
    r.add_get(f"{p}/projects/{{id:{_ID}}}", get_project)
    r.add_patch(f"{p}/projects/{{id:{_ID}}}", update_project)
    r.add_post(f"{p}/twitch-clips", create_twitch_clip)
    r.add_post(f"{p}/projects/{{id:{_ID}}}/download", download_project)
    r.add_post(f"{p}/projects/{{id:{_ID}}}/edits", create_edit)
    r.add_post(f"{p}/tapes/combine", combine_tapes)
    r.add_post(f"{p}/edits/{{id:{_ID}}}/uncombine", uncombine)
    r.add_get(f"{p}/edits/{{id:{_ID}}}", get_edit)
    r.add_patch(f"{p}/edits/{{id:{_ID}}}", update_edit)
    r.add_get(f"{p}/quota", quota)
    r.add_put(f"{p}/quota/targets", quota_targets)
    r.add_put(f"{p}/quota/start", quota_start)
    r.add_put(f"{p}/quota/excused", quota_excused)
    r.add_put(f"{p}/quota/default", quota_default)
    r.add_post(f"{p}/quota/formats", quota_format_create)
    r.add_post(f"{p}/quota/formats/{{id:{_ID}}}/stop", quota_format_stop)
    r.add_delete(f"{p}/quota/formats/{{id:{_ID}}}", quota_format_delete)
    r.add_get(f"{p}/games", games)
    r.add_post(f"{p}/edits/{{id:{_ID}}}/iterations", start_iteration)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/complete", complete_iteration)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/session", renew_session)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/abandon", abandon_iteration)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/start-over", start_over)
    r.add_get(f"{p}/iterations/{{id:{_ID}}}", get_iteration)
    r.add_get(f"{p}/iterations/{{id:{_ID}}}/thumbnail", get_thumbnail)
    r.add_put(f"{p}/iterations/{{id:{_ID}}}/media", put_media)
    r.add_get(f"{p}/iterations/{{id:{_ID}}}/media-link", media_link)
    r.add_get(f"{p}/projects/{{id:{_ID}}}/media-link", project_media_link)
    r.add_put(f"{p}/iterations/{{id:{_ID}}}/position", put_position)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/seen", mark_seen)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/comments", add_comment)
    r.add_patch(f"{p}/comments/{{id:{_ID}}}", edit_comment)
    r.add_post(f"{p}/comments/{{id:{_ID}}}/replies", add_reply)
    r.add_put(f"{p}/iterations/{{iid:{_ID}}}/comments/{{cid:{_ID}}}/resolved", set_resolved)
    r.add_post(f"{p}/comments/{{id:{_ID}}}/fixed", set_fixed)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/share", create_share)
    r.add_get(f"{p}/share-links", list_shares)
    r.add_post(f"{p}/share-links/{{id:{_ID}}}/revoke", revoke_share)
    r.add_get(f"{p}/iterations/{{id:{_ID}}}/guest-notes", guest_notes)
    r.add_post(f"{p}/guest-notes/approve", approve_notes)
    r.add_post(f"{p}/guest-notes/reject", reject_notes)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/attachments", start_attachment)
    r.add_post(f"{p}/attachments/{{id:{_ID}}}/complete", complete_attachment)
    r.add_get(f"{p}/attachments/{{id:{_ID}}}/link", attachment_link)
    r.add_get(f"{p}/search", search)
    r.add_get(f"{p}/refs", list_refs)
    r.add_get(f"{p}/refs/folders", ref_folders)
    r.add_post(f"{p}/refs/{{id:{_ID}}}/folder", set_ref_folder)
    r.add_post(f"{p}/refs", create_ref)
    r.add_post(f"{p}/refs/uploads", start_ref_upload)
    r.add_post(f"{p}/refs/{{id:{_ID}}}/complete", complete_ref_upload)
    r.add_patch(f"{p}/refs/{{id:{_ID}}}", update_ref)
    r.add_delete(f"{p}/refs/{{id:{_ID}}}", delete_ref)
    r.add_post(f"{p}/refs/{{id:{_ID}}}/progress", ref_progress)
    r.add_post(f"{p}/refs/{{id:{_ID}}}/view", ref_view)
    r.add_post(f"{p}/refs/{{id:{_ID}}}/archive", archive_ref)
    r.add_post(f"{p}/refs/{{id:{_ID}}}/unarchive", unarchive_ref)
    r.add_get(f"{p}/refs/{{id:{_ID}}}/media-link", ref_media_link)
    r.add_get(f"{p}/transcriber", get_transcriber)
    r.add_put(f"{p}/transcriber", put_transcriber)
    r.add_post(f"{p}/iterations/{{id:{_ID}}}/transcript", request_transcript)
    r.add_get(f"{p}/iterations/{{id:{_ID}}}/transcript", get_transcript)
    r.add_put(f"{p}/iterations/{{id:{_ID}}}/transcript/lines/{{index:\\d{{1,6}}}}", edit_transcript_line)
    r.add_get(f"{p}/notifications", notifications)
    r.add_post(f"{p}/notifications/seen", notifications_seen)
    r.add_get(f"{p}/leaves", list_leaves)
    r.add_post(f"{p}/leaves", take_leave)
    r.add_post(f"{p}/leaves/{{id:{_ID}}}/cancel", cancel_leave)
    r.add_get(f"{p}/notices", list_notices)
    r.add_post(f"{p}/notices", add_notice)
    r.add_patch(f"{p}/notices/{{id:{_ID}}}", update_notice)
    r.add_delete(f"{p}/notices/{{id:{_ID}}}", delete_notice)
    r.add_post(f"{p}/notices/{{id:{_ID}}}/seen", notice_seen)
    r.add_get(f"{p}/todos", list_todos)
    r.add_post(f"{p}/todos", add_todo)
    r.add_patch(f"{p}/todos/{{id:{_ID}}}", update_todo)
    r.add_delete(f"{p}/todos/{{id:{_ID}}}", delete_todo)
    r.add_get(f"{p}/deletions", pending_deletes)
    r.add_post(f"{p}/deletions", request_delete)
    r.add_post(f"{p}/deletions/{{id:{_ID}}}/undo", undo_delete)
    r.add_get(f"{p}/storage", storage)
    r.add_post(f"{p}/scheduler/reset-clock", reset_clock)
    r.add_get(f"{p}/drive/space", drive_space)
    r.add_get(f"{p}/drive/status", drive_status)
