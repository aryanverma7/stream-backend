"""Editor app comments: point/range/general comments, replies, per-iteration resolved state, carry-over, search.

A comment row is shared across versions; only comment_state (resolved or not) is per iteration.
"""
import time

from core import db
from editor import editor_attachments as ea
from editor import editor_store as es
from editor.editor_store import _all, _c, _one

KINDS = ("fix", "keep", "question")
SNIPPET_CHARS = 120

_DDL = """
CREATE TABLE IF NOT EXISTS comments(
  id INTEGER PRIMARY KEY, iteration_id INTEGER NOT NULL REFERENCES iterations(id),
  author TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('fix','keep','question')),
  start_s REAL, end_s REAL, body TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS replies(
  id INTEGER PRIMARY KEY, comment_id INTEGER NOT NULL REFERENCES comments(id),
  author TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS comment_state(
  comment_id INTEGER NOT NULL, iteration_id INTEGER NOT NULL, resolved INTEGER NOT NULL DEFAULT 0,
  resolved_by TEXT, resolved_at REAL, PRIMARY KEY (comment_id, iteration_id));
"""
# client_id makes a post idempotent (a retried request returns the row it already made).
_ALTERS = (("comments", "client_id"), ("replies", "client_id"))
# The editor's "Fixed" mark: on the comment row, so it travels with carry-over; reopening clears it.
_FIXED_COLS = (("fixed_at", "REAL"), ("fixed_by", "TEXT"))


def _cc():
    es._c()  # events/iterations tables
    ea._c()
    db.ensure(_DDL)
    conn = db.get()
    for table, col in _ALTERS:
        if col not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            db.ensure(f"ALTER TABLE {table} ADD COLUMN {col} TEXT;")
        db.ensure(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_{col} ON {table}({col}) WHERE {col} IS NOT NULL;")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(comments)")}
    for col, typ in _FIXED_COLS:
        if col not in have:
            db.ensure(f"ALTER TABLE comments ADD COLUMN {col} {typ};")
    return conn


class ClientIdTaken(Exception):
    """A client_id already used by another author, or for another iteration/comment: never that row."""


# The column a repeat must also match: a comment's iteration, a reply's parent comment.
_TARGET = {"comments": "iteration_id", "replies": "comment_id"}


def by_client_id(table, client_id, author, target_id):
    """The comment/reply this author already posted under this client_id on this target, or None."""
    if not client_id:
        return None
    _cc()  # migrates an old app.db first; plain _one only runs es._c()
    return _one(f"SELECT * FROM {table} WHERE client_id=? AND author=? AND {_TARGET[table]}=?",
                (client_id, author, target_id))


def _repeat(conn, table, client_id, author, target_id):
    """The id of this exact post made before, None if new; ClientIdTaken if someone/something else owns it."""
    old = conn.execute(f"SELECT id, author, {_TARGET[table]} AS target FROM {table} WHERE client_id=?",
                       (client_id,)).fetchone()
    if old is None:
        return None
    if old["author"] != author or old["target"] != target_id:
        raise ClientIdTaken("client_id already used")
    return old["id"]


def _short(body):
    return body if len(body) <= 80 else body[:77] + "..."


def _ctx(iteration_id):
    """(project_id, edit_id) for an iteration, or ValueError if it does not exist."""
    it = es.get_iteration(iteration_id)
    if it is None:
        raise ValueError(f"no iteration {iteration_id}")
    return es.get_edit(it["edit_id"])["project_id"], it["edit_id"]


def _comment(id):
    return _one("SELECT * FROM comments WHERE id=?", (id,))


def add_comment(iteration_id, author, kind, body, start_s=None, end_s=None, now=None,
                client_id=None, attachment_ids=None, actor=None):
    """`actor` records the event under someone else's name (an approved guest note is the streamer's news)."""
    now = time.time() if now is None else now
    if kind not in KINDS:
        raise ValueError(f"unknown comment kind {kind!r}")
    body = (body or "").strip()
    if not body:
        raise ValueError("comment body is empty")
    if start_s is not None and start_s < 0:
        raise ValueError("start_s must be >= 0")
    if end_s is not None and (start_s is None or end_s <= start_s):
        raise ValueError("end_s needs a start_s and must be after it")
    _cc()
    project_id, edit_id = _ctx(iteration_id)
    with db.transaction() as conn:
        if client_id:
            old = _repeat(conn, "comments", client_id, author, iteration_id)
            if old:
                return _comment(old)
        cid = conn.execute(
            "INSERT INTO comments(iteration_id, author, kind, start_s, end_s, body, created_at, updated_at,"
            " client_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (iteration_id, author, kind, start_s, end_s, body, now, now, client_id)).lastrowid
        conn.execute("INSERT INTO comment_state(comment_id, iteration_id) VALUES(?,?)", (cid, iteration_id))
        ea.link(conn, attachment_ids, author, edit_id, comment_id=cid)  # raising rolls the comment back too
        es.record_event(actor or author, "comment_added", f"{author} commented: {_short(body)}", project_id=project_id,
                        edit_id=edit_id, iteration_id=iteration_id, comment_id=cid, now=now)
    return _comment(cid)


def edit_comment(id, author, *, body=None, kind=None, now=None):
    now = time.time() if now is None else now
    _cc()
    c = _comment(id)
    if c is None:
        raise ValueError(f"no comment {id}")
    if c["author"] != author:
        raise PermissionError("only the author can edit a comment")
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unknown comment kind {kind!r}")
    if body is not None and not body.strip():
        raise ValueError("comment body is empty")
    cols = {k: v for k, v in (("body", body and body.strip()), ("kind", kind)) if v is not None}
    return es._set("comments", id, now, **cols)


def add_reply(comment_id, author, body, now=None, client_id=None, attachment_ids=None):
    now = time.time() if now is None else now
    body = (body or "").strip()
    if not body:
        raise ValueError("reply body is empty")
    _cc()
    c = _comment(comment_id)
    if c is None:
        raise ValueError(f"no comment {comment_id}")
    project_id, edit_id = _ctx(c["iteration_id"])
    with db.transaction() as conn:
        if client_id:
            old = _repeat(conn, "replies", client_id, author, comment_id)
            if old:
                return _one("SELECT * FROM replies WHERE id=?", (old,))
        rid = conn.execute("INSERT INTO replies(comment_id, author, body, created_at, client_id) VALUES(?,?,?,?,?)",
                           (comment_id, author, body, now, client_id)).lastrowid
        ea.link(conn, attachment_ids, author, edit_id, reply_id=rid)
        es.record_event(author, "reply_added", f"{author} replied: {_short(body)}", project_id=project_id,
                        edit_id=edit_id, iteration_id=c["iteration_id"], comment_id=comment_id, now=now)
    return _one("SELECT * FROM replies WHERE id=?", (rid,))


def set_resolved(comment_id, iteration_id, resolved, by, now=None):
    now = time.time() if now is None else now
    _cc()
    if _one("SELECT 1 AS x FROM comment_state WHERE comment_id=? AND iteration_id=?",
            (comment_id, iteration_id)) is None:
        raise ValueError("comment is not on that iteration")
    project_id, edit_id = _ctx(iteration_id)
    with db.transaction() as conn:
        if not resolved:  # reopening clears the editor's Fixed mark (a no-op unless it was resolved)
            conn.execute("UPDATE comments SET fixed_at=NULL, fixed_by=NULL WHERE id=? AND EXISTS("
                         "SELECT 1 FROM comment_state WHERE comment_id=? AND iteration_id=? AND resolved=1)",
                         (comment_id, comment_id, iteration_id))
        conn.execute("UPDATE comment_state SET resolved=?, resolved_by=?, resolved_at=?"
                     " WHERE comment_id=? AND iteration_id=?",
                     (1, by, now, comment_id, iteration_id) if resolved else (0, None, None, comment_id, iteration_id))
        if resolved:
            es.record_event(by, "comment_resolved", f"{by} resolved a comment", project_id=project_id,
                            edit_id=edit_id, iteration_id=iteration_id, comment_id=comment_id, now=now)
    return _one("SELECT * FROM comment_state WHERE comment_id=? AND iteration_id=?", (comment_id, iteration_id))


def set_fixed(comment_id, fixed, by, now=None):
    """The editor's "I fixed this" on a comment (either role may set it). Setting it again changes nothing."""
    now = time.time() if now is None else now
    _cc()
    c = _comment(comment_id)
    if c is None:
        raise ValueError(f"no comment {comment_id}")
    if (c["fixed_at"] is not None) == fixed:
        return c
    project_id, edit_id = _ctx(c["iteration_id"])
    with db.transaction() as conn:
        if fixed:
            conn.execute("UPDATE comments SET fixed_at=?, fixed_by=? WHERE id=?", (now, by, comment_id))
            newest = conn.execute("SELECT MAX(iteration_id) FROM comment_state WHERE comment_id=?",
                                  (comment_id,)).fetchone()[0]  # the version it was fixed on, for the label
            es.record_event(by, "comment_fixed", f"{by} marked a comment fixed", project_id=project_id,
                            edit_id=edit_id, iteration_id=newest, comment_id=comment_id, now=now)
        else:
            conn.execute("UPDATE comments SET fixed_at=NULL, fixed_by=NULL WHERE id=?", (comment_id,))
    return _comment(comment_id)


def start_over(iteration_id, by, now=None) -> int:
    """Resolves every open comment on the edit's latest iteration (earlier versions keep their state)."""
    now = time.time() if now is None else now
    _cc()
    project_id, edit_id = _ctx(iteration_id)
    # The latest READY version: a newer one still uploading (or abandoned) is not what anyone is reviewing.
    latest = es.previous_ready_iteration(edit_id, 2**62)
    if latest is None or latest["id"] != iteration_id:
        raise ValueError("Start over works on the latest version")
    with db.transaction() as conn:
        n = conn.execute("UPDATE comment_state SET resolved=1, resolved_by=?, resolved_at=?"
                         " WHERE iteration_id=? AND resolved=0", (by, now, iteration_id)).rowcount
        es.record_event(by, "start_over", f"{by} started over, resolving {n} comment{'' if n == 1 else 's'}",
                        project_id=project_id, edit_id=edit_id, iteration_id=iteration_id, now=now)
    return n


def comments_for_iteration(iteration_id):
    _cc()
    rows = _all(
        "SELECT c.*, s.resolved, s.resolved_by, s.resolved_at, c.iteration_id AS origin_iteration_id,"
        " oi.version AS origin_version FROM comment_state s JOIN comments c ON c.id=s.comment_id"
        " JOIN iterations oi ON oi.id=c.iteration_id WHERE s.iteration_id=? ORDER BY c.created_at, c.id",
        (iteration_id,))
    on_comments = ea.grouped("comment_id", [r["id"] for r in rows])
    for r in rows:
        r["resolved"] = bool(r["resolved"])
        r["carried"] = r["origin_iteration_id"] != iteration_id
        r["replies"] = _all("SELECT * FROM replies WHERE comment_id=? ORDER BY created_at, id", (r["id"],))
        r["attachments"] = on_comments.get(r["id"], [])
    on_replies = ea.grouped("reply_id", [x["id"] for r in rows for x in r["replies"]])
    for x in (x for r in rows for x in r["replies"]):
        x["attachments"] = on_replies.get(x["id"], [])
    return rows


def carry_over(iteration_id, now=None):
    _cc()
    it = es.get_iteration(iteration_id)
    if it is None:
        raise ValueError(f"no iteration {iteration_id}")
    prev = es.previous_ready_iteration(it["edit_id"], it["version"])
    if prev is None:
        return 0
    with db.transaction() as conn:
        return conn.execute(
            "INSERT OR IGNORE INTO comment_state(comment_id, iteration_id)"
            " SELECT comment_id, ? FROM comment_state WHERE iteration_id=? AND resolved=0",
            (iteration_id, prev["id"])).rowcount


def search(query, limit=50):
    q = (query or "").strip().lower()
    if not q:
        return []
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    _cc()
    base = ("SELECT '{k}' AS kind, c.id AS comment_id, c.iteration_id, i.edit_id, t.project_id, i.version,"
            " {b}.body AS snippet, c.start_s, {b}.created_at AS at FROM {src}"
            " JOIN iterations i ON i.id=c.iteration_id JOIN edits t ON t.id=i.edit_id"
            " JOIN projects p ON p.id=t.project_id"
            " WHERE p.deleted_at IS NULL AND lower({b}.body) LIKE ? ESCAPE '\\'")
    sql = (base.format(k="comment", b="c", src="comments c") + " UNION ALL " +
           base.format(k="reply", b="r", src="replies r JOIN comments c ON c.id=r.comment_id") +
           " ORDER BY at DESC, comment_id DESC LIMIT ?")
    hits = _all(sql, (like, like, limit))
    for h in hits:
        h["snippet"] = h["snippet"][:SNIPPET_CHARS]
        del h["at"]
    return hits
