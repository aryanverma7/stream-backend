"""Households ("mems"): a flat hunt shared by up to a few people, whose site sign-ins serve the whole household.

A mem holds the contacts its members revealed and their likes, dislikes, views and calls. A site sign-in (cookie jar
and phone number) belongs to one person, never to a mem: every row is keyed by the username, and only that person
signs in or disconnects. While they are in a mem, its members' reveals may use the session (`accounts`).
A user in no mem who marks a listing gets a personal mem (personal=1): invisible as a mem, it only keeps their
lists. Creating a real mem turns it into one. Nobody is added to a mem: the owner invites, and only when the
invitee accepts do they join and do their personal marks move there.
Jars and full phone numbers never leave the backend except to a connector: no route, log or error message carries
one (a page sees a number's last 4 digits)."""
from __future__ import annotations

import json
import re
import time

from core import db
from core.config import config
from flats import blocks

_SITES = """CREATE TABLE IF NOT EXISTS flat_mem_sites (username TEXT, site TEXT, jar TEXT, status TEXT, detail TEXT,
    phone TEXT, plan TEXT, updated_at REAL, PRIMARY KEY (username, site));"""
_DDL = _SITES + """
CREATE TABLE IF NOT EXISTS flat_mems (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, owner TEXT, created_at REAL,
    personal INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS flat_mem_members (mem_id INTEGER, username TEXT PRIMARY KEY, role TEXT, added_at REAL);
CREATE TABLE IF NOT EXISTS flat_mem_logins (id TEXT PRIMARY KEY, username TEXT, site TEXT, state TEXT,
    expires_at REAL);
CREATE TABLE IF NOT EXISTS flat_contacts (mem_id INTEGER, source TEXT, listing_id TEXT, name TEXT, phone TEXT,
    phone_hash TEXT, said_role TEXT, virtual INTEGER, place TEXT, revealed_by TEXT, revealed_at REAL,
    hidden INTEGER DEFAULT 0, PRIMARY KEY (mem_id, source, listing_id));
CREATE TABLE IF NOT EXISTS flat_votes (phone_hash TEXT, username TEXT, verdict TEXT, at REAL,
    PRIMARY KEY (phone_hash, username));
CREATE TABLE IF NOT EXISTS flat_mem_marks (mem_id INTEGER, source TEXT, listing_id TEXT, username TEXT, kind TEXT,
    at REAL);
CREATE INDEX IF NOT EXISTS flat_mem_marks_l ON flat_mem_marks (mem_id, source, listing_id);
CREATE TABLE IF NOT EXISTS flat_mem_called (mem_id INTEGER, source TEXT, listing_id TEXT, how TEXT, by TEXT, at REAL,
    PRIMARY KEY (mem_id, source, listing_id, how));
CREATE TABLE IF NOT EXISTS flat_mem_kept (mem_id INTEGER, source TEXT, id TEXT, data TEXT,
    PRIMARY KEY (mem_id, source, id));
CREATE TABLE IF NOT EXISTS flat_mem_invites (id INTEGER PRIMARY KEY, mem_id INTEGER, username TEXT, at REAL,
    UNIQUE (mem_id, username));
"""
# flat_mem_kept: the listing as the household saw it when someone marked, called or revealed it, so the lists can
# show it later (searches by anyone but the admin write nothing to flat_listings). Per mem, so nobody's import can
# stand in for another household's copy. flat_mems ids are AUTOINCREMENT: a deleted household's id is never
# reused, so a late write for it finds nothing.
LOGIN_SECONDS = 600
HARD_MAX = 6
NOTICE = ("Members can use each other's site sign-ins to reveal contacts, which may use up that person's plan; "
          "the contacts anyone reveals are shared.")
_USER = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}$")  # GitHub's username rule


class MemError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _cols_of(table: str) -> set[str]:
    return {r["name"] for r in db.get().execute(f"PRAGMA table_info({table})")}


def _sites_to_people() -> None:
    """Once (task 166): a household's sign-ins become its owner's own, with the refusal waits that went with them."""
    if "mem_id" not in _cols_of("flat_mem_sites"):
        return
    blocks._c()
    with db.transaction() as t:
        rows = t.execute("""SELECT s.*, lower(m.owner) AS username FROM flat_mem_sites s
                            JOIN flat_mems m ON m.id = s.mem_id ORDER BY s.updated_at""").fetchall()
        t.execute("DROP TABLE flat_mem_sites")
        t.execute("DROP TABLE IF EXISTS flat_mem_logins")  # sign-ins in progress live 10 minutes: start again
        t.execute(_SITES)
        for r in rows:
            try:
                phone = json.loads(r["jar"] or "{}").get("phone")
            except (ValueError, AttributeError):
                phone = None
            t.execute("INSERT OR REPLACE INTO flat_mem_sites VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (r["username"], r["site"], r["jar"], r["status"], r["detail"], phone, r["plan"],
                       r["updated_at"]))
            t.execute("UPDATE OR REPLACE flat_blocks SET key=? WHERE key=?",
                      (f"login:{r['username']}:{r['site']}", f"mem:{r['mem_id']}:{r['site']}"))
        t.execute("DELETE FROM flat_blocks WHERE substr(key, 1, 4) = 'mem:'")


def c():
    if _DDL in db._ensured:
        return db.get()
    _sites_to_people()  # before the DDL is marked done, so a failure is tried again
    db.ensure(_DDL)
    conn = db.get()
    for table, col in (("flat_contacts", "added"),    # 1 = typed in by a member
                       ("flat_votes", "only_mem")):   # 0 = counts for everyone, else for this household alone
        if col not in _cols_of(table):
            db.ensure(f"ALTER TABLE {table} ADD COLUMN {col} INTEGER DEFAULT 0;")
    return conn


def max_members() -> int:
    try:
        return min(HARD_MAX, max(1, int(config.get("flats_mem_max_members", 4))))
    except (TypeError, ValueError):
        return 4


def membership(username: str) -> dict | None:
    """{id, name, owner, personal, role} of the user's mem (personal ones included), or None."""
    row = c().execute("""SELECT m.id, m.name, m.owner, m.personal, x.role FROM flat_mem_members x
                         JOIN flat_mems m ON m.id = x.mem_id WHERE x.username=?""", (username.lower(),)).fetchone()
    return dict(row) if row else None


def real_mem(username: str) -> dict | None:
    m = membership(username)
    return m if m and not m["personal"] else None


def mem_id_for_marks(username: str) -> int:
    """The user's mem, made (personal) on first use."""
    if m := membership(username):
        return m["id"]
    return _new(username, "", personal=True)


def _new(owner: str, name: str, personal: bool) -> int:
    c()
    with db.transaction() as t:
        mid = t.execute("INSERT INTO flat_mems (name, owner, created_at, personal) VALUES (?, ?, ?, ?)",
                        (name, owner, time.time(), int(personal))).lastrowid
        t.execute("INSERT INTO flat_mem_members VALUES (?, ?, 'owner', ?)", (mid, owner, time.time()))
    return mid


def create(owner: str, name: str) -> int:
    owner = owner.lower()
    name = name.strip() if isinstance(name, str) else ""
    if not name or len(name) > 60:
        raise MemError("Give the household a name (up to 60 characters)")
    m = membership(owner)
    if m and not m["personal"]:
        raise MemError("You are already in a household", 409)
    if m:  # their personal lists become the household's
        c().execute("UPDATE flat_mems SET name=?, personal=0 WHERE id=?", (name, m["id"]))
        return m["id"]
    return _new(owner, name, personal=False)


def need(username: str) -> dict:
    """The user's real mem, or a 403."""
    m = real_mem(username)
    if m is None:
        raise MemError("Join or create a household first", 403)
    return m


def owned(username: str) -> dict:
    m = need(username)
    if m["role"] != "owner":
        raise MemError("Only the household's owner can do this", 403)
    return m


def delete(username: str) -> int:
    mid = owned(username)["id"]
    _drop(mid)
    return mid


def _drop(mid: int) -> None:
    """The household and all it shared. Its members keep their own site sign-ins."""
    c()
    with db.transaction() as t:
        for table in ("flat_mem_members", "flat_contacts", "flat_mem_marks", "flat_mem_called", "flat_mem_invites",
                      "flat_mem_kept"):
            t.execute(f"DELETE FROM {table} WHERE mem_id=?", (mid,))
        t.execute("DELETE FROM flat_mems WHERE id=?", (mid,))


def _count(mid: int) -> int:
    """Members plus pending invites: an invite holds a place."""
    return c().execute("SELECT (SELECT count(*) FROM flat_mem_members WHERE mem_id=?) + "
                       "(SELECT count(*) FROM flat_mem_invites WHERE mem_id=?)", (mid, mid)).fetchone()[0]


def invite(username: str, who: str) -> int:
    """The owner invites a GitHub username; nothing about them changes until they accept."""
    mid = owned(username)["id"]
    who = who.strip().lower() if isinstance(who, str) else ""
    if not _USER.match(who):
        raise MemError("That is not a GitHub username")
    if c().execute("SELECT 1 FROM flat_mem_members WHERE mem_id=? AND username=?", (mid, who)).fetchone():
        raise MemError("Already in this household", 409)
    if c().execute("SELECT 1 FROM flat_mem_invites WHERE mem_id=? AND username=?", (mid, who)).fetchone():
        raise MemError("Already invited", 409)
    if _count(mid) >= max_members():
        raise MemError(f"A household has at most {max_members()} people", 409)
    return c().execute("INSERT INTO flat_mem_invites (mem_id, username, at) VALUES (?, ?, ?)",
                       (mid, who, time.time())).lastrowid


def invites_for(username: str) -> list[dict]:
    rows = c().execute("""SELECT i.id, m.name, m.owner FROM flat_mem_invites i JOIN flat_mems m ON m.id = i.mem_id
                          WHERE i.username=? ORDER BY i.at""", (username.lower(),)).fetchall()
    return [dict(r) for r in rows]


def _invite(iid: int, username: str) -> dict:
    row = c().execute("SELECT * FROM flat_mem_invites WHERE id=? AND username=?", (iid, username.lower())).fetchone()
    if row is None:
        raise MemError("No such invite", 404)
    return dict(row)


def accept(username: str, iid: int) -> None:
    """Join the inviting mem; the user's personal likes and views come along only now."""
    username = username.lower()
    inv = _invite(iid, username)
    other = membership(username)
    if other and not other["personal"]:
        raise MemError("Leave your household first", 409)
    mid = inv["mem_id"]
    with db.transaction() as t:
        if other:
            t.execute("UPDATE flat_mem_marks SET mem_id=? WHERE mem_id=?", (mid, other["id"]))
            t.execute("UPDATE OR IGNORE flat_mem_called SET mem_id=? WHERE mem_id=?", (mid, other["id"]))
            t.execute("UPDATE OR IGNORE flat_mem_kept SET mem_id=? WHERE mem_id=?", (mid, other["id"]))
            for table in ("flat_mem_members", "flat_mem_called", "flat_mem_kept"):
                t.execute(f"DELETE FROM {table} WHERE mem_id=?", (other["id"],))
            t.execute("DELETE FROM flat_mems WHERE id=?", (other["id"],))
        t.execute("DELETE FROM flat_mem_invites WHERE username=?", (username,))  # one mem each: the rest lapse
        t.execute("INSERT INTO flat_mem_members VALUES (?, ?, 'contributor', ?)", (mid, username, time.time()))


def decline(username: str, iid: int) -> None:
    _invite(iid, username)
    c().execute("DELETE FROM flat_mem_invites WHERE id=?", (iid,))


def cancel(username: str, iid: int) -> None:
    mid = owned(username)["id"]
    if not c().execute("DELETE FROM flat_mem_invites WHERE id=? AND mem_id=?", (iid, mid)).rowcount:
        raise MemError("No such invite", 404)


def remove_member(username: str, who: str) -> None:
    """The owner removes a contributor; a contributor may also leave on their own."""
    who = who.lower()
    m = need(username)
    if who != username.lower() and m["role"] != "owner":
        raise MemError("Only the household's owner can do this", 403)
    if who == m["owner"]:
        raise MemError("The owner cannot leave; delete the household instead", 409)
    if not c().execute("DELETE FROM flat_mem_members WHERE mem_id=? AND username=?", (m["id"], who)).rowcount:
        raise MemError("Not in this household", 404)


def view(username: str) -> dict | None:
    m = real_mem(username)
    if m is None:
        return None
    rows = c().execute("SELECT username, role FROM flat_mem_members WHERE mem_id=? ORDER BY added_at",
                       (m["id"],)).fetchall()
    out = {"id": m["id"], "name": m["name"], "owner": m["owner"], "my_role": m["role"],
           "members": [dict(r) for r in rows], "max_members": max_members(), "notice": NOTICE}
    if m["role"] == "owner":
        out["invites"] = [dict(r) for r in c().execute(
            "SELECT id, username FROM flat_mem_invites WHERE mem_id=? ORDER BY at", (m["id"],)).fetchall()]
    return out


# --- site sign-ins -----------------------------------------------------------------------------

def site_row(user: str, site: str) -> dict | None:
    row = c().execute("SELECT * FROM flat_mem_sites WHERE username=? AND site=?", (user, site)).fetchone()
    return dict(row) if row else None


def accounts(mid: int, site: str) -> list[dict]:
    """The site rows of the mem's current members, for a reveal. They hold jars and phones: never send one out."""
    return [dict(r) for r in c().execute("""SELECT s.* FROM flat_mem_members x JOIN flat_mem_sites s
        ON s.username = x.username WHERE x.mem_id=? AND s.site=? ORDER BY x.added_at, x.username""", (mid, site))]


def _cols(fields: dict) -> tuple[str, tuple]:
    if "jar" in fields and fields["jar"] is not None:
        fields["jar"] = json.dumps(fields["jar"])
    fields["updated_at"] = time.time()
    return ", ".join(f"{k}=?" for k in fields), tuple(fields.values())


def update_site(user: str, site: str, **fields) -> bool:
    """Write the given columns (jar, a dict, as JSON) to a site row that still exists.
    False: it was disconnected meanwhile, and the caller drops its result."""
    cols, vals = _cols(fields)
    return c().execute(f"UPDATE flat_mem_sites SET {cols} WHERE username=? AND site=?",
                       (*vals, user, site)).rowcount > 0


def save_used(user: str, site: str, used: str | None, **fields) -> bool:
    """update_site after a reveal that used the session `used` (the row's jar text at the time). A newer sign-in
    made meanwhile stays as it is. False: the row is gone."""
    row = site_row(user, site)
    if row and row["jar"] != used:
        return True
    return update_site(user, site, **fields)


def finish_login(lid: str, user: str, site: str, **fields) -> bool:
    """A sign-in worked: the only way a site row is made. Only while its login row still exists (Disconnect
    removes it), so a late success cannot bring back a jar."""
    cols, vals = _cols(fields)
    c()
    with db.transaction() as t:
        if not t.execute("DELETE FROM flat_mem_logins WHERE id=? AND username=? AND site=?",
                         (lid, user, site)).rowcount:
            return False
        t.execute("INSERT OR IGNORE INTO flat_mem_sites (username, site, status) VALUES (?, ?, 'signed_out')",
                  (user, site))
        t.execute(f"UPDATE flat_mem_sites SET {cols} WHERE username=? AND site=?", (*vals, user, site))
    return True


def jar(user: str, site: str) -> dict | None:
    row = site_row(user, site)
    try:
        return json.loads(row["jar"]) if row and row["jar"] else None
    except ValueError:
        return None


def drop_site(user: str, site: str | None = None) -> None:
    """Delete the person's session and phone for a site (None: for every site), and any sign-in in progress."""
    c()
    with db.transaction() as t:
        for table in ("flat_mem_sites", "flat_mem_logins"):
            t.execute(f"DELETE FROM {table} WHERE username=? AND site=coalesce(?, site)", (user, site))


def login_put(lid: str, user: str, site: str, state: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    c().execute("DELETE FROM flat_mem_logins WHERE expires_at < ?", (now,))
    c().execute("INSERT OR REPLACE INTO flat_mem_logins VALUES (?, ?, ?, ?, ?)",
                (lid, user, site, json.dumps(state), now + LOGIN_SECONDS))


def login_step(lid: str, state: dict, now: float | None = None) -> bool:
    """The site asked for another code: keep its state, only if the login was not cancelled meanwhile."""
    now = time.time() if now is None else now
    return c().execute("UPDATE flat_mem_logins SET state=?, expires_at=? WHERE id=?",
                       (json.dumps(state), now + LOGIN_SECONDS, lid)).rowcount > 0


def login_get(lid: str, user: str, site: str, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    row = c().execute("SELECT state FROM flat_mem_logins WHERE id=? AND username=? AND site=? AND expires_at>=?",
                      (lid, user, site, now)).fetchone()
    return json.loads(row["state"]) if row else None


def login_done(lid: str) -> bool:
    """Forget the login; False if it was already gone (cancelled by Disconnect)."""
    return c().execute("DELETE FROM flat_mem_logins WHERE id=?", (lid,)).rowcount > 0
