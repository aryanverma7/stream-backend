"""
The in-site notification bell: the other person's events, newest first, plus an unseen count
against a per-user high-water mark in meta and, above it, single items marked seen (`bell_seen`).
Comment and reply summaries carry the comment text, so the bell shows a kind-based label for those
instead; comment items carry `comment_id` and the comment's `start_s` so the site can open it.
"""
from core import db
from core.auth import role_for_username
from editor import editor_comments as ec
from editor import editor_store as es
from editor.notifier import label

_DDL = """
CREATE TABLE IF NOT EXISTS bell_seen(
  username TEXT NOT NULL, event_id INTEGER NOT NULL, PRIMARY KEY (username, event_id));
"""
_FIELDS = ("id, at, actor, kind, summary, project_id, edit_id, iteration_id, comment_id,"
           " (SELECT start_s FROM comments WHERE comments.id=events.comment_id) AS start_s")
_WHERE = ("lower(actor)<>lower(?) AND (actor<>'system' OR kind='iteration_ready')"  # recovered uploads
          " AND NOT (kind='notice_posted' AND summary='')")  # notices.delete blanks a deleted notice's event
_LABELS = {"comment_added": "commented on", "reply_added": "replied on", "guest_notes_added": "left a guest note on",
           "comment_fixed": "marked a comment fixed on"}
# unapproved guest notes never reach the editor; Fixed marks are the streamer's news
_STREAMER_ONLY = " AND kind NOT IN ('guest_notes_added', 'comment_fixed')"
_UNSEEN = " AND id>? AND id NOT IN (SELECT event_id FROM bell_seen WHERE username=?)"


def _c():
    ec._cc()  # events + comments
    db.ensure(_DDL)
    db.ensure(db._META_DDL)  # mark_seen reads/writes meta inside a transaction
    return db.get()


def _seen_key(username: str) -> str:
    return f"bell_seen_{username.lower()}"


def _seen(username: str) -> int:
    return int(db.meta_get(_seen_key(username)) or 0)


def _where(username: str) -> str:
    return _WHERE + ("" if role_for_username(username) == "admin" else _STREAMER_ONLY)


def feed(username: str, after_id: "int | None" = None, limit: int = 50) -> dict:
    conn = _c()
    where, user, marker = _where(username), username.lower(), _seen(username)
    items = [dict(r) for r in conn.execute(
        f"SELECT {_FIELDS} FROM events WHERE {where} AND id>? ORDER BY id DESC LIMIT ?",
        (username, after_id or 0, limit))]
    picked = {r[0] for r in conn.execute("SELECT event_id FROM bell_seen WHERE username=?", (user,))}
    for i in items:
        if i["kind"] in _LABELS:
            who = i["actor"].removeprefix("guest:")
            i["summary"] = f"{who} {_LABELS[i['kind']]} {label(i['edit_id'], i['iteration_id'])}"
        i["seen"] = i["id"] <= marker or i["id"] in picked
    unseen = conn.execute(f"SELECT COUNT(*) FROM events WHERE {where}{_UNSEEN}",
                          (username, marker, user)).fetchone()[0]
    return {"items": items, "unseen": unseen}


def mark_seen(username: str, up_to_id: "int | None" = None, ids: "list[int] | None" = None) -> None:
    """up_to_id: everything up to it (clamped to the newest event: a marker past it would hide every
    event still to come). ids: just those events. Single marks at or below the marker are pruned."""
    conn, user = _c(), username.lower()
    with db.transaction():
        if up_to_id is not None:
            newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
            db.meta_set(_seen_key(username), str(max(_seen(username), min(up_to_id, newest))))
        marker = _seen(username)
        if ids:
            conn.executemany("INSERT OR IGNORE INTO bell_seen(username, event_id)"
                             " SELECT ?, id FROM events WHERE id=? AND id>?",
                             [(user, i, marker) for i in ids])
        conn.execute("DELETE FROM bell_seen WHERE username=? AND event_id<=?", (user, marker))
