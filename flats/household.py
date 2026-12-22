"""A household's shared lists (likes, dislikes, views, calls), its contact book, crowd votes on whose number it
was, and a 10-second undo for every list change.

A listing is the same flat on every site that merge_duplicates folded into it: its keys are its own (source, id)
plus each offer's, and every count, hide rule and contact looks at all of them."""
from __future__ import annotations

import hashlib
import json
import secrets
import time

from core import db
from flats import mem
from flats.connectors import REVEALS, ten_digits

UNDO_SECONDS = 10
_undo: dict[str, dict] = {}  # token -> {user, mid, until, parts: [(table, where, params, rows)]}; in memory, 10 s
clock = time.monotonic
LIKELY_BROKER_PLACES = 3
ROWS_PER_MEM = 5000  # newest rows kept per household in each of flat_mem_marks, flat_mem_called, flat_mem_kept


def _cap(t, table: str, mid: int) -> None:
    """Drop a household's oldest rows past ROWS_PER_MEM (rowid order: every write inserts a fresh row)."""
    t.execute(f"""DELETE FROM {table} WHERE mem_id=? AND rowid NOT IN
                  (SELECT rowid FROM {table} WHERE mem_id=? ORDER BY rowid DESC LIMIT ?)""", (mid, mid, ROWS_PER_MEM))


def norm_phone(phone) -> str:
    """+91XXXXXXXXXX for an Indian mobile; anything else (a relay number) as its digits."""
    d = ten_digits(phone)
    return f"+91{d}" if d else "".join(ch for ch in str(phone or "") if ch.isdigit())


def phone_hash(phone) -> str:
    return hashlib.sha256(norm_phone(phone).encode()).hexdigest()


def keys_of(l: dict) -> list[tuple[str, str]]:
    ks = [(l.get("source"), l.get("id"))] + [(o.get("source"), o.get("id")) for o in l.get("offers") or []]
    return list(dict.fromkeys((str(s), str(i)) for s, i in ks if s and i))


def keep(mid: int, listing: dict) -> None:
    """Remember the listing (as this household saw it now, with its twin offers) for its lists page, under each of
    its ids, so a mark on any twin finds the whole flat."""
    l = listing.get("_parent") or listing
    data = json.dumps(l)
    mem.c()
    with db.transaction() as t:
        for source, lid in keys_of(l):
            t.execute("INSERT OR REPLACE INTO flat_mem_kept VALUES (?, ?, ?, ?)", (mid, source, lid, data))
        _cap(t, "flat_mem_kept", mid)


def kept(mid: int, source: str, lid: str) -> dict | None:
    row = mem.c().execute("SELECT data FROM flat_mem_kept WHERE mem_id=? AND source=? AND id=?",
                          (mid, source, lid)).fetchone()
    try:
        return json.loads(row["data"]) if row else None
    except ValueError:
        return None


# --- undo --------------------------------------------------------------------------------------

def _snapshot(user: str, mid: int, table: str, where: str, params: tuple, *more: tuple) -> str:
    """Remember the rows `where` selects now (and those of any further (table, where, params)); undo puts exactly
    these back."""
    parts = [(tb, wh, ps, [dict(r) for r in mem.c().execute(f"SELECT * FROM {tb} WHERE {wh}", ps).fetchall()])
             for tb, wh, ps in ((table, where, params), *more)]
    now = clock()
    for t in [t for t, u in _undo.items() if u["until"] < now]:
        del _undo[t]
    token = secrets.token_urlsafe(12)
    _undo[token] = {"user": user, "mid": mid, "until": now + UNDO_SECONDS, "parts": parts}
    return token


def undo(user: str, token) -> bool:
    u = _undo.get(token) if isinstance(token, str) else None
    if not u or u["user"] != user or u["until"] < clock():
        return False
    del _undo[token]  # single use
    m = mem.membership(user)
    if not m or m["id"] != u["mid"]:  # the household was deleted, merged away or left meanwhile
        return False
    with db.transaction() as t:
        for table, where, params, rows in u["parts"]:
            t.execute(f"DELETE FROM {table} WHERE {where}", params)
            for r in rows:
                t.execute(f"INSERT INTO {table} ({', '.join(r)}) VALUES ({', '.join('?' * len(r))})",
                          tuple(r.values()))
    return True


def forget_undo(user: str) -> None:
    for t in [t for t, u in _undo.items() if u["user"] == user]:
        del _undo[t]


# --- marks, views, calls -----------------------------------------------------------------------

def mark(user: str, source: str, lid: str, kind: str) -> str:
    """kind like | dislike | clear (one like-or-dislike per user per listing). Returns an undo token."""
    mid = mem.mem_id_for_marks(user)
    where, params = "mem_id=? AND source=? AND listing_id=? AND username=? AND kind IN ('like','dislike')", \
        (mid, source, lid, user)
    token = _snapshot(user, mid, "flat_mem_marks", where, params)
    with db.transaction() as t:
        t.execute(f"DELETE FROM flat_mem_marks WHERE {where}", params)
        if kind != "clear":
            t.execute("INSERT INTO flat_mem_marks VALUES (?, ?, ?, ?, ?, ?)", (mid, source, lid, user, kind, time.time()))
            _cap(t, "flat_mem_marks", mid)
    return token


def viewed(user: str, source: str, lid: str) -> str:
    mid = mem.mem_id_for_marks(user)
    where, params = "mem_id=? AND source=? AND listing_id=? AND username=? AND kind='viewed'", (mid, source, lid, user)
    token = _snapshot(user, mid, "flat_mem_marks", where, params)
    with db.transaction() as t:
        t.execute(f"DELETE FROM flat_mem_marks WHERE {where}", params)
        t.execute("INSERT INTO flat_mem_marks VALUES (?, ?, ?, ?, 'viewed', ?)", (mid, source, lid, user, time.time()))
        _cap(t, "flat_mem_marks", mid)
    return token


def called(user: str, source: str, lid: str) -> str:
    mid = mem.mem_id_for_marks(user)
    where, params = "mem_id=? AND source=? AND listing_id=? AND how='called'", (mid, source, lid)
    token = _snapshot(user, mid, "flat_mem_called", where, params)
    record_called(mid, source, lid, "called", user)
    return token


def record_called(mid: int, source: str, lid: str, how: str, user: str) -> None:
    mem.c()
    with db.transaction() as t:
        t.execute("INSERT OR REPLACE INTO flat_mem_called VALUES (?, ?, ?, ?, ?, ?)",
                  (mid, source, lid, how, user, time.time()))
        _cap(t, "flat_mem_called", mid)


def household(mid: int | None, user: str, keys: list[tuple[str, str]]) -> dict:
    out = {"likes": 0, "dislikes": 0, "my_mark": None, "viewed_by": [], "called": False}
    if mid is None or not keys:
        return out
    cond = " OR ".join("(source=? AND listing_id=?)" for _ in keys)
    flat = [x for k in keys for x in k]
    rows = mem.c().execute(f"SELECT username, kind, at FROM flat_mem_marks WHERE mem_id=? AND ({cond}) ORDER BY at",
                           (mid, *flat)).fetchall()
    last: dict[str, str] = {}  # per person, their newest like/dislike over all the flat's copies
    for r in rows:
        if r["kind"] == "viewed":
            if r["username"] not in out["viewed_by"]:
                out["viewed_by"].append(r["username"])
        else:
            last[r["username"]] = r["kind"]
    out["likes"] = sum(v == "like" for v in last.values())
    out["dislikes"] = sum(v == "dislike" for v in last.values())
    out["my_mark"] = last.get(user)
    out["called"] = mem.c().execute(f"SELECT 1 FROM flat_mem_called WHERE mem_id=? AND ({cond}) LIMIT 1",
                                    (mid, *flat)).fetchone() is not None
    return out


def hidden(h: dict) -> bool:
    return h["dislikes"] > h["likes"] or h["called"]


LISTS = ("liked", "disliked", "viewed", "called")


def lists(user: str, kind: str) -> list[dict]:
    m = mem.membership(user)
    if m is None:
        return []
    mid = m["id"]
    if kind == "called":
        rows = mem.c().execute("SELECT source, listing_id, max(at) AS at FROM flat_mem_called WHERE mem_id=? "
                               "GROUP BY source, listing_id ORDER BY at DESC", (mid,)).fetchall()
    elif kind == "viewed":
        rows = mem.c().execute("SELECT source, listing_id, max(at) AS at FROM flat_mem_marks WHERE mem_id=? AND "
                               "kind='viewed' GROUP BY source, listing_id ORDER BY at DESC", (mid,)).fetchall()
    else:  # liked/disliked: candidates are listings with at least one such mark; the counts decide below
        rows = mem.c().execute("SELECT source, listing_id, max(at) AS at FROM flat_mem_marks WHERE mem_id=? AND "
                               "kind=? GROUP BY source, listing_id ORDER BY at DESC",
                               (mid, kind[:-1] if kind == "liked" else "dislike")).fetchall()
    out, seen = [], set()
    for r in rows:
        l = kept(mid, r["source"], r["listing_id"]) or {"source": r["source"], "id": r["listing_id"]}
        ks = keys_of(l)
        if seen.intersection(ks):  # a twin of a flat already listed
            continue
        seen.update(ks)
        h = household(mid, user, ks)
        if kind in ("liked", "disliked"):
            # Liked is more likes than dislikes, Disliked the reverse; a tie is in neither, except that your own
            # mark always shows in your list
            lean = h["likes"] - h["dislikes"] if kind == "liked" else h["dislikes"] - h["likes"]
            if lean <= 0 and h["my_mark"] != kind[:-1]:
                continue
        out.append({**public(l), "household": h, "contact": contact_for(mid, user, ks)})
    return out


def public(l: dict) -> dict:
    """A listing as a page may see it: never the site's own ids; contact_mode says whether the hub can fetch the
    number (reveal) or the person reads it on the site and types it in (manual)."""
    def one(d: dict) -> dict:
        return {**{k: v for k, v in d.items() if k != "site_ref"},
                "contact_mode": "reveal" if d.get("source") in REVEALS else "manual"}
    l = one(l)
    if isinstance(l.get("offers"), list):
        l["offers"] = [one(o) for o in l["offers"] if isinstance(o, dict)]
    return l


# --- contacts and votes ------------------------------------------------------------------------

def contact_get(mid: int, source: str, lid: str) -> dict | None:
    row = mem.c().execute("SELECT * FROM flat_contacts WHERE mem_id=? AND source=? AND listing_id=?",
                          (mid, source, lid)).fetchone()
    return dict(row) if row else None


def place_of(l: dict) -> str | None:
    return l.get("society_name") or l.get("area") or l.get("locality")


def contact_put(mid: int, source: str, lid: str, ct: dict, place: str | None, user: str, added: bool = False) -> None:
    mem.c().execute("INSERT OR REPLACE INTO flat_contacts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (mid, source, lid, ct.get("name"), norm_phone(ct["phone"]), phone_hash(ct["phone"]),
                     ct.get("said_role"), int(bool(ct.get("virtual"))), (place or "").strip().lower() or None,
                     user, time.time(), int(added)))


def add_contact(user: str, mid: int, listing: dict, source: str, lid: str, ct: dict) -> str:
    """A number a member read on the site and typed in, kept as a reveal is. Undo takes back the contact and its
    "revealed" call record together, so the flat is not left hidden with no number."""
    where, params = "mem_id=? AND source=? AND listing_id=?", (mid, source, lid)
    token = _snapshot(user, mid, "flat_contacts", where, params,
                      ("flat_mem_called", where + " AND how='revealed'", params))
    contact_put(mid, source, lid, ct, place_of(listing), user, added=True)
    record_called(mid, source, lid, "revealed", user)
    keep(mid, listing)
    return token


def hide_contact(user: str, mid: int, source: str, lid: str, hide: bool = True) -> str:
    where, params = "mem_id=? AND source=? AND listing_id=?", (mid, source, lid)
    token = _snapshot(user, mid, "flat_contacts", where, params)
    mem.c().execute(f"UPDATE flat_contacts SET hidden=? WHERE {where}", (int(hide), *params))
    return token


def tally(h: str, mid: int) -> dict:
    """The votes household mid sees: everyone's on a revealed number, plus its own on one it only typed in."""
    rows = mem.c().execute("SELECT verdict, count(*) AS n FROM flat_votes WHERE phone_hash=? AND only_mem IN (0, ?) "
                           "GROUP BY verdict", (h, mid)).fetchall()
    out = {"owner": 0, "broker": 0, "unsure": 0}
    out.update({r["verdict"]: r["n"] for r in rows})
    return out


def likely_broker(h: str, mid: int) -> bool:
    """The number answers for listings in 3+ different societies or areas: revealed ones in any household's book,
    typed-in ones only in household mid's own (anyone can type anything, so it must not brand a number for others)."""
    n = mem.c().execute("SELECT count(DISTINCT place) FROM flat_contacts WHERE phone_hash=? AND place IS NOT NULL "
                        "AND (added=0 OR mem_id=?)", (h, mid)).fetchone()[0]
    return n >= LIKELY_BROKER_PLACES


def shown(row: dict, user: str) -> dict:
    """A contact as a member of its household sees it, with the crowd's verdict."""
    t = tally(row["phone_hash"], row["mem_id"])
    mine = mem.c().execute("SELECT verdict FROM flat_votes WHERE phone_hash=? AND username=?",
                           (row["phone_hash"], user)).fetchone()
    title = place_of(kept(row["mem_id"], row["source"], row["listing_id"]) or {}) or row["place"]
    return {"source": row["source"], "listing_id": row["listing_id"], "title": title, "added": bool(row["added"]),
            "name": row["name"], "phone": row["phone"],
            "said_role": row["said_role"], "virtual": bool(row["virtual"]), "revealed_by": row["revealed_by"],
            "revealed_at": row["revealed_at"], "hidden": bool(row["hidden"]), "votes": t,
            "my_vote": mine["verdict"] if mine else None,
            "likely_broker": likely_broker(row["phone_hash"], row["mem_id"]),
            "mismatch": row["said_role"] == "owner" and t["broker"] > t["owner"]}


def contact_for(mid: int | None, user: str, keys: list[tuple[str, str]]) -> dict | None:
    if mid is None:
        return None
    for s, i in keys:
        if row := contact_get(mid, s, i):
            return shown(row, user)
    return None


def book(user: str, mid: int, show_hidden: bool = False) -> dict:
    rows = mem.c().execute("SELECT * FROM flat_contacts WHERE mem_id=? ORDER BY revealed_at DESC", (mid,)).fetchall()
    contacts = [shown(dict(r), user) for r in rows if show_hidden or not r["hidden"]]
    pending = [{"source": c["source"], "listing_id": c["listing_id"], "name": c["name"], "phone": c["phone"]}
               for c in (shown(dict(r), user) for r in rows if r["revealed_by"] == user) if c["my_vote"] is None]
    return {"contacts": contacts, "pending_votes": pending}


def vote(user: str, mid: int, phone, verdict: str) -> dict:
    """One vote per person per number (a new one replaces theirs); only on a number in their household's book.
    A number the household holds only as typed in gets a vote that counts in that household alone."""
    h = phone_hash(phone)
    typed = mem.c().execute("SELECT min(added) FROM flat_contacts WHERE mem_id=? AND phone_hash=?",
                            (mid, h)).fetchone()[0]
    if typed is None:
        raise mem.MemError("Your household has not seen this number", 404)
    mem.c().execute("INSERT OR REPLACE INTO flat_votes (phone_hash, username, verdict, at, only_mem) "
                    "VALUES (?, ?, ?, ?, ?)", (h, user, verdict, time.time(), mid if typed else 0))
    return {"votes": tally(h, mid), "likely_broker": likely_broker(h, mid)}


def annotate(listings: list[dict], user: str, show_hidden: bool) -> tuple[list[dict], int]:
    """A search's listings as this user sees them: household counts, their household's contact, and (unless
    show_hidden) without flats the household disliked, called or revealed. Also returns how many the rules hid."""
    m = mem.membership(user)
    mid = m["id"] if m else None
    out, n_hidden = [], 0
    for l in listings:
        ks = keys_of(l)
        h = household(mid, user, ks)
        ct = contact_for(mid, user, ks)
        hide = hidden(h) or ct is not None
        n_hidden += hide
        if hide and not show_hidden:
            continue
        out.append({**public(l), "household": h, "contact": ct, "hidden": hide})
    return out, n_hidden
