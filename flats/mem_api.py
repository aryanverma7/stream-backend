"""Household routes: the mem itself, site sign-ins (the person types every OTP and captcha), contact reveal,
votes, the shared lists and undo. Every route needs a session (auth.py); none ever answers with a cookie jar.

A site that refuses is paused, never blocked for good: blocks.py gives it a retry_after (30 min doubling to 24 h,
reset on success); once that passes the next real use tries once more, and the owner's retry clears it at once."""
from __future__ import annotations

import json
import re
import time
import uuid
from collections import deque

import aiohttp
from aiohttp import web

from core import auth
from core.logger import get_logger
from flats import alerts, blocks, connectors, household as hh, mem, store
from flats.connectors import LoginError, Refused, RevealError
from flats.models import SOURCES, Listing

log = get_logger("flats")
REVEALS_PER_HOUR = 10
LOGINS_PER_HOUR = 5        # per household
LOGINS_PER_USER = 5        # per person (admin exempt): a deleted and remade household starts no fresh count
LOGINS_PER_PHONE = 3       # per number, across everyone: each start may text that phone an OTP
_reveals: dict[str, deque] = {}  # username -> reveal times (in memory)
NAME_MAX = 80             # characters of a typed-in contact name
WRITES_PER_HOUR = 300     # mark/viewed/called/added-contact writes per person (admin exempt)
_writes: dict[str, deque] = {}  # username -> mark/viewed/called times (in memory)
_logins: dict[tuple, deque] = {}  # ("mem", id) | ("user", name) | ("phone", number) -> login start times
_revealing: set[int] = set()     # mems with a reveal in flight: one at a time each
clock = time.monotonic


def _err(msg: str, status: int, **extra):
    return web.json_response({"error": msg, **extra}, status=status)


def _user(request) -> str | None:
    s = auth.session_for(request)
    return s["username"].lower() if s else None


def _admin(request) -> bool:
    s = auth.session_for(request)
    return bool(s) and s["role"] == "admin"


async def _body(request) -> dict:
    try:
        b = await request.json()
    except (ValueError, RecursionError):
        return {}
    return b if isinstance(b, dict) else {}


def _over(times: deque, limit: int) -> int | None:
    now = clock()
    while times and now - times[0] >= 3600:
        times.popleft()
    return int(times[0] + 3600 - now) + 1 if len(times) >= limit else None


def _prune(d: dict) -> None:
    """Forget keys with nothing in the last hour, or open login grows these dicts per visitor forever."""
    now = clock()
    for k in [k for k, v in d.items() if not v or now - v[-1] >= 3600]:
        del d[k]


def _key(mid: int, site: str) -> str:
    return f"mem:{mid}:{site}"


def _ukey(user: str, site: str) -> str:
    """A person's own sign-in backoff: not under mem:<id>:, so deleting the household keeps it."""
    return f"login:{user}:{site}"


def _wait(mid: int, user: str, site: str) -> int | None:
    waits = [w for w in (blocks.wait(_key(mid, site)), blocks.wait(_ukey(user, site))) if w is not None]
    return max(waits) if waits else None


def _paused(mid: int, site: str, reason: str, user: str | None = None) -> int | None:
    """Record a refusal: an existing site row goes blocked with the reason; returns seconds until it may be tried.
    A sign-in's refusal is kept for the person too; nothing else is recorded for a household deleted meanwhile."""
    if user:
        blocks.refused(_ukey(user, site), reason)
    if not mem.alive(mid):
        alerts.add(site, "blocked", reason)
        return None
    until = blocks.refused(_key(mid, site), reason)
    mem.update_site(mid, site, status="blocked", detail=reason[:200])
    log.warning("flats: %s refused household %s: %s", site, mid, reason)  # reason is a status and a path only
    alerts.add(site, "blocked", reason)  # after the refusal is recorded; add() never raises anyway
    return int(until - time.time()) + 1


def handles(fn):
    async def wrapped(request):
        user = _user(request)
        if user is None:
            return _err("Not signed in", 401)
        try:
            return await fn(request, user)
        except mem.MemError as e:
            return _err(str(e), e.status)
    return wrapped


# --- the mem -----------------------------------------------------------------------------------

@handles
async def get_mem(request, user):
    return web.json_response({"mem": mem.view(user), "notice": mem.NOTICE, "invites": mem.invites_for(user)})


@handles
async def create_mem(request, user):
    mem.create(user, (await _body(request)).get("name"))
    return web.json_response({"mem": mem.view(user)}, status=201)


@handles
async def delete_mem(request, user):
    mid = mem.delete(user)
    blocks.forget_prefix(f"mem:{mid}:")
    return web.json_response({"ok": True})


def _iid(request) -> int:
    try:
        iid = int(request.match_info["id"])
        if not 0 < iid < 2 ** 63:  # SQLite integers stop there
            raise ValueError
        return iid
    except ValueError:
        raise mem.MemError("No such invite", 404) from None


@handles
async def invite(request, user):
    mem.invite(user, (await _body(request)).get("username"))
    return web.json_response({"mem": mem.view(user)}, status=201)


@handles
async def cancel_invite(request, user):
    mem.cancel(user, _iid(request))
    return web.json_response({"mem": mem.view(user)})


@handles
async def accept_invite(request, user):
    mem.accept(user, _iid(request))
    hh.forget_undo(user)  # their tokens point at the personal lists that just merged away
    return web.json_response({"mem": mem.view(user)})


@handles
async def decline_invite(request, user):
    mem.decline(user, _iid(request))
    return web.json_response({"invites": mem.invites_for(user)})


@handles
async def remove_member(request, user):
    mem.remove_member(user, request.match_info["username"])
    return web.json_response({"mem": mem.view(user)})


# --- site sign-ins -----------------------------------------------------------------------------

def _site(request) -> str:
    site = request.match_info["site"]
    if site not in connectors.SITES:
        raise mem.MemError("No such site", 404)
    return site


def _owned(user: str) -> int:
    return mem.owned(user)["id"]


@handles
async def sites(request, user):
    m = mem.need(user)
    out = []
    for site in connectors.SITES:
        row = mem.site_row(m["id"], site) or {}
        wait = _wait(m["id"], user, site)  # a refused first sign-in has a wait but no row
        out.append({"site": site, "status": row.get("status") or ("blocked" if wait else "signed_out"),
                    "detail": row.get("detail"), "phone_last4": row.get("phone_last4"), "plan": row.get("plan"),
                    "retry_after": wait})
    return web.json_response({"sites": out})


def _step_out(lid: str | None, step: dict) -> dict:
    """A Step as the page sees it: never its state (that holds the jar)."""
    return {"login_id": lid, "ask": step["ask"], "captcha_image": step["captcha_image"], "message": step["message"]}


def _cancelled():
    return _err("This sign-in was cancelled", 409)


async def _signed_in(mid: int, site: str, step: dict, last4: str, lid: str, user: str) -> dict | None:
    jar = step["state"]["jar"]
    plan = None
    try:
        plan = (await connectors.get(site).check(jar)).get("plan")
    except Exception as e:  # the plan is a nicety; the sign-in already worked
        log.info("flats: %s plan check failed: %s", site, type(e).__name__)
    if not mem.finish_login(lid, mid, site, jar=jar, status="connected", detail=None, plan=plan,
                            phone_last4=last4):
        return None  # disconnected or household deleted while the site answered: the jar is dropped
    blocks.ok(_key(mid, site))
    blocks.ok(_ukey(user, site))
    return _step_out(None, step)


async def _run_step(mid: int, site: str, coro, lid: str, last4: str, user: str, fresh: bool = False):
    """One login step. The site's row (and a still-good connection) is untouched until a sign-in succeeds: an
    unfinished login lives only in flat_mem_logins, so a lost network, a wrong code or an abandoned OTP costs
    nothing but that row. The row exists from before the first call, so Disconnect or deleting the household
    while a step is out cancels it, and whatever the site answers then is dropped."""
    try:
        step = await coro
    except Refused as e:
        if not mem.login_done(lid):
            return _cancelled()
        return _err(str(e), 409, retry_after=_paused(mid, site, str(e), user))
    except LoginError as e:
        mem.login_done(lid)
        return _err(str(e), 400)
    except (aiohttp.ClientError, TimeoutError):
        if fresh:  # nothing to continue from
            mem.login_done(lid)
        return _err("Could not reach the site; try again", 502)
    if step["ask"] is None:
        out = await _signed_in(mid, site, step, last4, lid, user)
        return web.json_response(out) if out else _cancelled()
    if not mem.login_step(lid, {**step["state"], "_last4": last4}):
        return _cancelled()
    return web.json_response(_step_out(lid, step))


@handles
async def login_start(request, user):
    site, mid = _site(request), _owned(user)
    phone = connectors.ten_digits((await _body(request)).get("phone"))
    if not phone:
        return _err("Give a 10-digit mobile number", 400)
    if (wait := _wait(mid, user, site)) is not None:
        return _err(f"{site} refused the hub lately; try again later", 429, retry_after=wait)
    _prune(_logins)
    limits = [(("mem", mid), LOGINS_PER_HOUR, f"At most {LOGINS_PER_HOUR} sign-ins an hour"),
              (("phone", phone), LOGINS_PER_PHONE, f"At most {LOGINS_PER_PHONE} sign-ins an hour for this number")]
    if not _admin(request):
        limits.append((("user", user), LOGINS_PER_USER, f"At most {LOGINS_PER_USER} sign-ins an hour"))
    for k, limit, msg in limits:  # check them all before counting any
        if (wait := _over(_logins.setdefault(k, deque()), limit)) is not None:
            return _err(f"{msg}; try again later", 429, retry_after=wait)
    for k, _, _ in limits:
        _logins[k].append(clock())
    lid = uuid.uuid4().hex
    mem.login_put(lid, mid, site, {"_busy": True})
    return await _run_step(mid, site, connectors.get(site).start_login(phone), lid, phone[-4:], user, fresh=True)


@handles
async def login_continue(request, user):
    site, mid = _site(request), _owned(user)
    lid = request.match_info["id"]
    state = mem.login_get(lid, mid, site)
    if state is None:
        return _err("This sign-in has expired; start again", 404)
    if state.get("_busy") == "code":
        return _err("Already checking this code", 409)
    if state.get("_busy"):
        return _err("Still waiting for the site; try again in a moment", 409)
    original = dict(state)
    if not mem.login_step(lid, {**state, "_busy": "code"}):  # before any await: a second post sees it
        return _err("This sign-in has expired; start again", 404)
    try:
        answer = (await _body(request)).get("answer")
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 20:
            return _err("Type the code or the picture's text", 400)
        last4 = state.pop("_last4", None)
        return await _run_step(mid, site, connectors.get(site).continue_login(state, answer), lid, last4, user)
    finally:  # a step that neither finished nor moved on leaves the row as it was, ready for another try
        if (now := mem.login_get(lid, mid, site)) is not None and now.get("_busy") == "code":
            mem.login_step(lid, original)


@handles
async def disconnect(request, user):
    site, mid = _site(request), _owned(user)
    mem.drop_site(mid, site)
    return web.json_response({"ok": True})


@handles
async def retry(request, user):
    site, mid = _site(request), _owned(user)
    blocks.clear_wait(_key(mid, site))
    blocks.clear_wait(_ukey(user, site))
    return web.json_response({"ok": True})


# --- reveal ------------------------------------------------------------------------------------

def _pick(l: dict, source: str, lid: str) -> dict | None:
    """(source, lid) out of listing l: l itself, or one of its twin offers carrying l as `_parent`."""
    if (l.get("source"), l.get("id")) == (source, lid):
        return l
    for o in l.get("offers") or []:
        if isinstance(o, dict) and (o.get("source"), o.get("id")) == (source, lid):  # a twin on another site
            return {**{k: l.get(k) for k in ("mode", "bhk", "society_name", "area", "locality")},
                    **{k: o.get(k) for k in ("source", "id", "url", "price", "posted_by", "site_ref")}, "_parent": l}
    return None


def find_listing(user: str, mid: int, source: str, lid: str) -> dict | None:
    """The listing from the user's searches, the hub's shared table, their imports or their household's kept copy.
    site_ref (what a reveal sends the site) only ever comes from the hub's own scrape: never from an import."""
    from flats import flats_api
    for job in list(flats_api.jobs.values()):
        if job["user"] != user or not job.get("result"):
            continue
        for l in job["result"].get("listings", []):
            if found := _pick(l, source, lid):
                return found
    c = store._c()
    try:
        if row := c.execute("SELECT data FROM flat_listings WHERE source=? AND id=?", (source, lid)).fetchone():
            return json.loads(row["data"])
        if row := c.execute("SELECT data FROM flat_imports WHERE username=? AND source=? AND id=?",
                            (user, source, lid)).fetchone():
            return {**json.loads(row["data"]), "site_ref": {}}
    except ValueError:
        return None
    k = hh.kept(mid, source, lid)
    return _pick(k, source, lid) if k else None


def _as_listing(d: dict) -> Listing | None:
    try:
        return Listing(**{k: d.get(k) for k in ("source", "id", "url", "mode", "price", "bhk")},
                       site_ref=d.get("site_ref") or {})
    except (TypeError, ValueError):
        return None


def _need_mem(user: str) -> int:
    return mem.need(user)["id"]


def _ids(b: dict) -> tuple[str, str]:
    source, lid = b.get("source"), b.get("id", b.get("listing_id"))
    if source not in SOURCES or not isinstance(lid, (str, int)) or isinstance(lid, bool) or not 0 < len(str(lid)) <= 200:
        raise mem.MemError("Send source and id")
    return source, str(lid)


@handles
async def reveal(request, user):
    source, lid = _ids(await _body(request))
    mid = _need_mem(user)
    if row := hh.contact_get(mid, source, lid):  # never spend an unlock twice
        return web.json_response({"contact": hh.shown(row, user)})
    if source not in connectors.SITES or (mem.site_row(mid, source) or {}).get("status") not in ("connected",
                                                                                                "blocked"):
        return _err(f"Connect {source} first", 409)
    if (wait := blocks.wait(_key(mid, source))) is not None:
        return _err(f"{source} refused the hub lately; try again later", 429, retry_after=wait)
    if mid in _revealing:
        return _err("Another contact is being revealed; try again in a moment", 409)
    _prune(_reveals)
    if not _admin(request) and (wait := _over(_reveals.setdefault(user, deque()), REVEALS_PER_HOUR)) is not None:
        return _err(f"At most {REVEALS_PER_HOUR} contacts an hour; try again later", 429, retry_after=wait)
    found = find_listing(user, mid, source, lid)
    listing = _as_listing(found) if found else None
    if listing is None:
        return _err("Search for this flat again first", 404)
    if source == "magicbricks" and not (listing.site_ref.get("encId") and listing.site_ref.get("oid")):
        return _err("Search for this flat again", 409)  # an import or old row: the site would only refuse
    jar = mem.jar(mid, source)
    if not jar:
        return _err(f"Connect {source} first", 409)
    _revealing.add(mid)
    try:
        if not _admin(request):
            _reveals[user].append(clock())
        try:
            ct = await connectors.get(source).reveal(jar, listing)
        except Refused as e:
            return _err(str(e), 409, retry_after=_paused(mid, source, str(e)))
        except RevealError as e:
            mem.update_site(mid, source, jar=jar)  # cookies the site refreshed still count
            if e.kind == "signed_out":
                mem.update_site(mid, source, status="signed_out", detail=str(e))
            elif e.kind == "blocked":
                return _err(str(e), 409, kind=e.kind, retry_after=_paused(mid, source, str(e)))
            return _err(str(e), 409, kind=e.kind)
        except (aiohttp.ClientError, TimeoutError):
            return _err("Could not reach the site; try again", 502)
        if not mem.update_site(mid, source, jar=jar, status="connected", detail=None):
            return _err(f"{source} was disconnected meanwhile; nothing was saved", 409)
        blocks.ok(_key(mid, source))
        hh.contact_put(mid, source, lid, ct, hh.place_of(found), user)
        hh.record_called(mid, source, lid, "revealed", user)
        hh.keep(mid, found)
        return web.json_response({"contact": hh.shown(hh.contact_get(mid, source, lid), user)})
    finally:
        _revealing.discard(mid)


@handles
async def add_contact(request, user):
    """A number the person read on the site in their own browser: stored like a reveal, no site is contacted."""
    b = await _body(request)
    source, lid = _ids(b)
    raw, name, role = b.get("phone"), b.get("name"), b.get("role")
    phone = hh.norm_phone(raw) if isinstance(raw, str) else ""
    if not re.fullmatch(r"\+91[0-9]{10}", phone):
        return _err("Give a 10-digit phone number", 400)
    if name is not None and not isinstance(name, str):
        return _err("name must be text", 400)
    try:
        (name or "").encode()
    except UnicodeEncodeError:  # a lone surrogate: SQLite cannot store it
        return _err("name has characters that cannot be saved", 400)
    if role not in (None, "owner", "agent", "builder"):
        return _err("role is owner, agent or builder", 400)
    mid = _need_mem(user)
    found = find_listing(user, mid, source, lid)
    if found is None:
        return _err("Search for this flat again first", 404)
    if mid in _revealing:  # the paid number would replace this one, then be lost by this one's undo
        return _err("A contact is being revealed; try again in a moment", 409)
    row = hh.contact_get(mid, source, lid)
    if row and not (row["added"] and row["revealed_by"] == user):
        return _err("Your household already has a number for this flat", 409)
    if r := _write_limited(request, user):
        return r
    token = hh.add_contact(user, mid, found, source, lid, {
        "name": (name or "").strip()[:NAME_MAX].strip() or None, "phone": phone, "said_role": role})
    return web.json_response({"contact": hh.shown(hh.contact_get(mid, source, lid), user), "undo_token": token})


@handles
async def contacts(request, user):
    return web.json_response(hh.book(user, _need_mem(user), request.query.get("show_hidden") == "1"))


@handles
async def hide_contact(request, user):
    b = await _body(request)
    source, lid = _ids(b)
    mid = _need_mem(user)
    if not hh.contact_get(mid, source, lid):
        return _err("No such contact", 404)
    return web.json_response({"undo_token": hh.hide_contact(user, mid, source, lid, b.get("hidden", True) is True)})


@handles
async def votes(request, user):
    b = await _body(request)
    if b.get("verdict") not in ("owner", "broker", "unsure") or not hh.norm_phone(b.get("phone")):
        return _err("Send phone and verdict (owner, broker or unsure)", 400)
    return web.json_response(hh.vote(user, _need_mem(user), b["phone"], b["verdict"]))


# --- lists -------------------------------------------------------------------------------------

def _keep_if_found(user: str, source: str, lid: str) -> None:
    mid = mem.mem_id_for_marks(user)
    if found := find_listing(user, mid, source, lid):
        hh.keep(mid, found)


def _write_limited(request, user: str):
    """The 429 when this person has made WRITES_PER_HOUR list changes this hour, else None (and counts this one)."""
    if _admin(request):
        return None
    _prune(_writes)
    if (wait := _over(_writes.setdefault(user, deque()), WRITES_PER_HOUR)) is not None:
        return _err(f"At most {WRITES_PER_HOUR} list changes an hour; try again later", 429, retry_after=wait)
    _writes[user].append(clock())
    return None


@handles
async def marks(request, user):
    b = await _body(request)
    source, lid = _ids(b)
    if b.get("kind") not in ("like", "dislike", "clear"):
        return _err("kind is like, dislike or clear", 400)
    if r := _write_limited(request, user):
        return r
    _keep_if_found(user, source, lid)
    return web.json_response({"undo_token": hh.mark(user, source, lid, b["kind"])})


@handles
async def viewed(request, user):
    source, lid = _ids(await _body(request))
    if r := _write_limited(request, user):
        return r
    _keep_if_found(user, source, lid)
    return web.json_response({"undo_token": hh.viewed(user, source, lid)})


@handles
async def called(request, user):
    source, lid = _ids(await _body(request))
    if r := _write_limited(request, user):
        return r
    _keep_if_found(user, source, lid)
    return web.json_response({"undo_token": hh.called(user, source, lid)})


@handles
async def lists(request, user):
    kind = request.query.get("kind")
    if kind not in hh.LISTS:
        return _err(f"kind is one of {', '.join(hh.LISTS)}", 400)
    return web.json_response({"listings": hh.lists(user, kind)})


@handles
async def undo(request, user):
    if not hh.undo(user, (await _body(request)).get("undo_token")):
        return _err("Too late to undo", 410)
    return web.json_response({"ok": True})


def register_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/flats/mem", get_mem)
    r.add_post("/api/flats/mem", create_mem)
    r.add_delete("/api/flats/mem", delete_mem)
    r.add_post("/api/flats/mem/invites", invite)
    r.add_delete("/api/flats/mem/invites/{id}", cancel_invite)
    r.add_post("/api/flats/mem/invites/{id}/accept", accept_invite)
    r.add_post("/api/flats/mem/invites/{id}/decline", decline_invite)
    r.add_delete("/api/flats/mem/members/{username}", remove_member)
    r.add_get("/api/flats/mem/sites", sites)
    r.add_post("/api/flats/mem/sites/{site}/login", login_start)
    r.add_post("/api/flats/mem/sites/{site}/login/{id}", login_continue)
    r.add_post("/api/flats/mem/sites/{site}/retry", retry)
    r.add_delete("/api/flats/mem/sites/{site}", disconnect)
    r.add_post("/api/flats/contacts/reveal", reveal)
    r.add_post("/api/flats/contacts/add", add_contact)
    r.add_post("/api/flats/contacts/hide", hide_contact)
    r.add_get("/api/flats/contacts", contacts)
    r.add_post("/api/flats/votes", votes)
    r.add_post("/api/flats/marks", marks)
    r.add_post("/api/flats/viewed", viewed)
    r.add_post("/api/flats/called", called)
    r.add_get("/api/flats/lists", lists)
    r.add_post("/api/flats/undo", undo)
