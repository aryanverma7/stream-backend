"""Household routes: the mem itself, site sign-ins (the person types every OTP and captcha), contact reveal,
votes, the shared lists and undo. Every route needs a session (auth.py); none ever answers with a cookie jar.

A site that refuses is paused, never blocked for good: blocks.py gives it a retry_after (30 min doubling to 24 h,
reset on success); once that passes the next real use tries once more, and the person's retry clears it at once."""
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
from flats.connectors import LoginError, Refused, RevealError, SignedOut
from flats.models import SOURCES, Listing

log = get_logger("flats")
REVEALS_PER_HOUR = 10
LOGINS_PER_USER = 5        # per person, the admin too
LOGINS_PER_PHONE = 3       # per number, across everyone: each start may text that phone an OTP
OTP_GAP_SECONDS = 60       # a reveal asks for no new code this soon after the last one to that number
_reveals: dict[str, deque] = {}  # username -> reveal times (in memory)
NAME_MAX = 80             # characters of a typed-in contact name
WRITES_PER_HOUR = 300     # mark/viewed/called/added-contact writes per person (admin exempt)
_writes: dict[str, deque] = {}  # username -> mark/viewed/called times (in memory)
_logins: dict[tuple, deque] = {}  # ("user", name) | ("phone", number) -> login start times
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


def _key(user: str, site: str) -> str:
    """A person's own backoff at a site, for sign-ins and reveals alike."""
    return f"login:{user}:{site}"


def _paused(user: str, site: str, reason: str) -> int:
    """Record a refusal: an existing site row goes blocked with the reason; returns seconds until it may be tried."""
    until = blocks.refused(_key(user, site), reason)
    mem.update_site(user, site, status="blocked", detail=reason[:200])
    log.warning("flats: %s refused %s: %s", site, user, reason)  # reason is a status and a path only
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
    mem.delete(user)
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


@handles
async def sites(request, user):
    """The person's own sign-ins; about the other members only who is connected (`shared_by`)."""
    out, mid = [], (mem.real_mem(user) or {}).get("id")
    for site in connectors.SITES:
        row = mem.site_row(user, site) or {}
        wait = blocks.wait(_key(user, site))  # a refused first sign-in has a wait but no row
        out.append({"site": site, "status": row.get("status") or ("blocked" if wait else "signed_out"),
                    "detail": row.get("detail"), "phone_last4": (row.get("phone") or "")[-4:] or None,
                    "plan": row.get("plan"), "retry_after": wait,
                    "shared_by": [a["username"] for a in mem.accounts(mid, site)
                                  if a["status"] == "connected" and a["username"] != user]})
    return web.json_response({"sites": out})


def _step_out(lid: str | None, step: dict) -> dict:
    """A Step as the page sees it: never its state (that holds the jar)."""
    return {"login_id": lid, "ask": step["ask"], "captcha_image": step["captcha_image"], "message": step["message"]}


def _refusal(msg: str, status: int, **extra) -> tuple[dict, int]:
    return {"error": msg, **extra}, status


_CANCELLED = _refusal("This sign-in was cancelled", 409)


async def _signed_in(request, user: str, site: str, step: dict, lid: str, keep: dict) -> tuple[dict, int]:
    jar = step["state"]["jar"]
    plan = None
    try:
        plan = (await connectors.get(site).check(jar)).get("plan")
    except Exception as e:  # the plan is a nicety; the sign-in already worked
        log.info("flats: %s plan check failed: %s", site, type(e).__name__)
    if not mem.finish_login(lid, user, site, jar=jar, status="connected", detail=None, plan=plan,
                            phone=keep["_phone"]):
        return _CANCELLED  # disconnected while the site answered: the jar is dropped
    blocks.ok(_key(user, site))
    out = _step_out(None, step)
    if keep["_reveal"]:  # this sign-in was asked for by a reveal: go on with it
        try:
            body, status = await _try_reveal(request, user, site, keep["_reveal"], resumed=True)
        except mem.MemError as e:
            body, status = _refusal(str(e), e.status)
        out |= {"contact": body["contact"]} if status == 200 else {"reveal_error": body}
    return out, 200


async def _run_step(request, user: str, site: str, coro, lid: str, keep: dict, fresh: bool = False) -> tuple[dict, int]:
    """One login step. The site's row (and a still-good connection) is untouched until a sign-in succeeds: an
    unfinished login lives only in flat_mem_logins, so a lost network, a wrong code or an abandoned OTP costs
    nothing but that row. The row exists from before the first call, so Disconnect while a step is out cancels it,
    and whatever the site answers then is dropped. `keep` is the hub's own part of the state: the phone, and the
    listing id of the reveal that asked for this sign-in."""
    try:
        step = await coro
    except Refused as e:
        if not mem.login_done(lid):
            return _CANCELLED
        return _refusal(str(e), 409, retry_after=_paused(user, site, str(e)))
    except LoginError as e:
        mem.login_done(lid)
        return _refusal(str(e), 400)
    except (aiohttp.ClientError, TimeoutError):
        if fresh:  # nothing to continue from
            mem.login_done(lid)
        return _refusal("Could not reach the site; try again", 502)
    if step["ask"] is None:
        return await _signed_in(request, user, site, step, lid, keep)
    if not mem.login_step(lid, {**step["state"], **keep}):
        return _CANCELLED
    return _step_out(lid, step), 200


async def _begin_login(request, user: str, site: str, phone: str, reveal: str | None = None) -> tuple[dict, int]:
    """Ask the site for a code. `reveal`: the listing id whose reveal found the session ended."""
    if (wait := blocks.wait(_key(user, site))) is not None:
        return _refusal(f"{site} refused the hub lately; try again later", 429, retry_after=wait)
    _prune(_logins)
    asked = _logins.get(("phone", phone))
    if reveal and asked and (gap := asked[-1] + OTP_GAP_SECONDS - clock()) > 0:
        return _refusal("A code was asked for less than a minute ago; try again shortly", 429,
                        retry_after=int(gap) + 1)
    limits = [(("user", user), LOGINS_PER_USER, f"At most {LOGINS_PER_USER} sign-ins an hour"),
              (("phone", phone), LOGINS_PER_PHONE, f"At most {LOGINS_PER_PHONE} sign-ins an hour for this number")]
    for k, limit, msg in limits:  # check them all before counting any
        if (wait := _over(_logins.setdefault(k, deque()), limit)) is not None:
            return _refusal(f"{msg}; try again later", 429, retry_after=wait)
    for k, _, _ in limits:
        _logins[k].append(clock())
    lid = uuid.uuid4().hex
    mem.login_put(lid, user, site, {"_busy": True})
    return await _run_step(request, user, site, connectors.get(site).start_login(phone), lid,
                           {"_phone": phone, "_reveal": reveal}, fresh=True)


@handles
async def login_start(request, user):
    """{phone}, or no phone to sign in again with the remembered one."""
    site = _site(request)
    given = (await _body(request)).get("phone")
    phone = connectors.ten_digits(given) if given else (mem.site_row(user, site) or {}).get("phone")
    if not phone:
        return _err("Give a 10-digit mobile number", 400)
    body, status = await _begin_login(request, user, site, phone)
    return web.json_response(body, status=status)


@handles
async def login_continue(request, user):
    site = _site(request)
    lid = request.match_info["id"]
    state = mem.login_get(lid, user, site)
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
        keep = {k: state.pop(k, None) for k in ("_phone", "_reveal")}
        body, status = await _run_step(request, user, site, connectors.get(site).continue_login(state, answer), lid,
                                       keep)
        return web.json_response(body, status=status)
    finally:  # a step that neither finished nor moved on leaves the row as it was, ready for another try
        if (now := mem.login_get(lid, user, site)) is not None and now.get("_busy") == "code":
            mem.login_step(lid, original)


@handles
async def disconnect(request, user):
    mem.drop_site(user, _site(request))
    return web.json_response({"ok": True})


@handles
async def disconnect_all(request, user):
    """Delete everything kept about the person's site accounts: every session and phone number."""
    mem.drop_site(user)
    return web.json_response({"ok": True})


@handles
async def retry(request, user):
    blocks.clear_wait(_key(user, _site(request)))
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


def _in(user: str, mid: int) -> bool:
    return (mem.real_mem(user) or {}).get("id") == mid


async def _try_reveal(request, user: str, source: str, lid: str, resumed: bool = False) -> tuple[dict, int]:
    """Reveal with a session of the household: the caller's own with a plan, a member's with a plan, the caller's
    own, then the other members'. A session that is out of contacts, ended or paused gives way to the next; any
    other error stops, so one refusal never becomes several. kind "needs_otp" = none worked and the caller's own has
    ended. `resumed`: the person signed in a moment ago for this very reveal."""
    mid = _need_mem(user)
    if row := hh.contact_get(mid, source, lid):  # never spend an unlock twice
        return {"contact": hh.shown(row, user)}, 200
    if source not in connectors.SITES or not mem.accounts(mid, source):
        return _refusal(f"Connect {source} first", 409)
    if mid in _revealing:
        return _refusal("Another contact is being revealed; try again in a moment", 409)
    _prune(_reveals)
    if not _admin(request) and (wait := _over(_reveals.setdefault(user, deque()), REVEALS_PER_HOUR)) is not None:
        return _refusal(f"At most {REVEALS_PER_HOUR} contacts an hour; try again later", 429, retry_after=wait)
    found = find_listing(user, mid, source, lid)
    listing = _as_listing(found) if found else None
    if listing is None:
        return _refusal("Search for this flat again first", 404)
    if source == "magicbricks" and not (listing.site_ref.get("encId") and listing.site_ref.get("oid")):
        return _refusal("Search for this flat again", 409)  # an import or old row: the site would only refuse
    tried, ended, problems = set(), set(), {}
    counts = False  # a try that only met ended sessions is not counted against the caller
    _revealing.add(mid)
    try:
        # read again on every turn: someone may leave, disconnect or sign in while a site answers
        while left := [a for a in mem.accounts(mid, source) if a["username"] not in tried]:
            account = min(left, key=lambda a: (not a["plan"], a["username"] != user))
            who, used = account["username"], account["jar"]
            tried.add(who)
            if (wait := blocks.wait(_key(who, source))) is not None:
                problems[who] = _refusal(f"{source} refused the hub lately; try again later", 429, retry_after=wait)
                continue
            jar = mem.jar(who, source)
            if not jar or account["status"] == "signed_out":
                ended.add(who)
                continue
            before, counts = counts, True
            try:
                ct = await connectors.get(source).reveal(jar, listing)
            except (Refused, RevealError) as e:
                kind = getattr(e, "kind", None)
                if kind in ("signed_out", "needs_otp") or (isinstance(e, SignedOut) and not (resumed and who == user)):
                    counts = before
                    mem.save_used(who, source, used, jar=None, status="signed_out", detail=str(e))
                    ended.add(who)
                elif kind is None:
                    return _refusal(str(e), 409, retry_after=_paused(who, source, str(e)))
                else:
                    mem.save_used(who, source, used, jar=jar)  # cookies the site refreshed still count
                    if kind == "blocked":
                        return _refusal(str(e), 409, kind=kind, retry_after=_paused(who, source, str(e)))
                    problems[who] = _refusal(str(e), 409, kind=kind)
                    if kind not in ("paywall", "limit"):
                        return problems[who]
                if not _in(user, mid):
                    return _refusal("You left the household meanwhile", 409)
                continue
            except (aiohttp.ClientError, TimeoutError):
                return _refusal("Could not reach the site; try again", 502)
            if not mem.save_used(who, source, used, jar=jar, status="connected", detail=None):
                return _refusal(f"{source} was disconnected meanwhile; nothing was saved", 409)
            blocks.ok(_key(who, source))
            if not _in(user, mid):
                return _refusal("You left the household meanwhile; nothing was saved", 409)
            if not _in(who, mid):
                return _refusal(f"{who} left the household meanwhile; nothing was saved", 409)
            hh.contact_put(mid, source, lid, ct, hh.place_of(found), user)
            hh.record_called(mid, source, lid, "revealed", user)
            hh.keep(mid, found)
            return {"contact": hh.shown(hh.contact_get(mid, source, lid), user)}, 200
    finally:
        _revealing.discard(mid)
        if counts and not _admin(request):
            _reveals.setdefault(user, deque()).append(clock())
    out = [a for a in mem.accounts(mid, source) if a["username"] in ended]
    if any(a["username"] == user and a["phone"] for a in out):
        return _refusal(f"Your {source} session has ended", 409, kind="needs_otp")
    if names := [a["username"] for a in out if a["username"] != user]:  # never text a code to someone else's phone
        return _refusal(f"Ask {' or '.join(names)} to sign in to {source} again", 409)
    return problems.get(user) or next(iter(problems.values()), _refusal(f"Connect {source} first", 409))


@handles
async def reveal(request, user):
    """The contact; or, when nobody's session worked and the person's own has ended, 409 kind "needs_otp" with the
    sign-in already started for the remembered number: answering it at mem/sites/{site}/login/{login_id} goes on with this reveal.
    (MagicBricks shows its captcha before it sends a code, so there `ask` is "captcha" first.)"""
    source, lid = _ids(await _body(request))
    body, status = await _try_reveal(request, user, source, lid)
    if body.get("kind") == "needs_otp":
        phone = (mem.site_row(user, source) or {}).get("phone")
        if not phone:  # disconnected meanwhile, or an old row that never had it
            return _err(f"Connect {source} first", 409)
        body, status = await _begin_login(request, user, source, phone, reveal=lid)
        if body.get("ask"):
            body, status = {**body, "error": body["message"], "kind": "needs_otp", "site": source,
                            "phone_last4": phone[-4:]}, 409
    return web.json_response(body, status=status)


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
    r.add_delete("/api/flats/mem/sites", disconnect_all)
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
