"""
Turns the editor app's events log into Discord DMs via the outbox. A new version, and the editor
taking or cancelling leave, is DMed at once;
finished VOD/tape uploads, and comments, replies, resolves and start-overs, collect in digest_pending
and go out as one DM once DIGEST_QUIET_SECONDS pass with nothing new (several files sent at once are
one "8 new tapes are ready" message).
"""
import re

from core import db
from editor import deletions
from editor import editor_store as es
from editor import notify_outbox
from core.auth import role_for_username
from core.logger import get_logger

log = get_logger("Notifier")

DIGEST_QUIET_SECONDS = 600
OUTAGE_SECONDS = 600
_CURSOR = "notify_cursor"
_OTHER = {"admin": "editor", "editor": "streamer"}
_DIGEST_KINDS = ("comment_added", "reply_added", "comment_resolved", "start_over")
# guest notes and Fixed marks: always the streamer's news, never the editor's
_COUNTED = (*_DIGEST_KINDS, "comment_fixed", "guest_notes_added")
_READY = "ready"  # digest_pending pseudo-recipient for finished uploads; DMed to the editor
_READY_NAMES = 5
_REFS = "refs"  # digest_pending pseudo-recipient for new reference reels; DMed to the editor
_boot_last_seen: "float | None" = None
_back_online_done = False
_DDL = """
CREATE TABLE IF NOT EXISTS digest_pending(
  recipient_role TEXT NOT NULL, event_id INTEGER NOT NULL UNIQUE, actor TEXT NOT NULL, at REAL NOT NULL);
"""


def display_name(username: str) -> str:
    # A share-link guest's notes name the guest, not the account. The name goes into a Discord DM,
    # so whitespace is collapsed and every punctuation mark escaped: no markdown, links or extra lines.
    name = " ".join(username.removeprefix("guest:").split())
    return re.sub(r"([^\w ])", r"\\\1", name)


def _handle(ev: dict, now: float) -> None:
    kind, actor = ev["kind"], ev["actor"]
    if kind == "vod_ready":
        p = es.get_project(ev["project_id"])
        if p is None:  # row gone: skip it, never wedge the cursor on it
            log.warning("Event %s: row gone, skipped", ev["id"])
            return
        db.get().execute("INSERT OR IGNORE INTO digest_pending(recipient_role, event_id, actor, at)"
                         " VALUES(?,?,?,?)", (_READY, ev["id"], actor, ev["at"]))
    elif kind == "ref_added":
        db.get().execute("INSERT OR IGNORE INTO digest_pending(recipient_role, event_id, actor, at)"
                         " VALUES(?,?,?,?)", (_REFS, ev["id"], actor, ev["at"]))
    elif kind == "iteration_ready":
        if actor == "system" or role_for_username(actor) == "editor":
            it = es.get_iteration(ev["iteration_id"])
            edit = it and es.get_edit(it["edit_id"])
            if edit is None:
                log.warning("Event %s: row gone, skipped", ev["id"])
                return
            notify_outbox.enqueue("streamer", f"{edit['name']} v{it['version']} is ready to review.",
                                  f"iteration_ready:{it['id']}", now, channel="editor")
    elif kind in ("leave_taken", "leave_cancelled"):
        # at once, not a digest; the summary is the whole message (leaves.py). The streamer's own is not news.
        if role_for_username(actor) == "editor":
            notify_outbox.enqueue("streamer", ev["summary"], f"leave:{ev['id']}", now, channel="editor")
    elif kind == "guest_notes_added" or (kind == "comment_fixed" and role_for_username(actor) == "editor"):
        db.get().execute("INSERT OR IGNORE INTO digest_pending(recipient_role, event_id, actor, at)"
                         " VALUES(?,?,?,?)", ("streamer", ev["id"], actor, ev["at"]))
    elif kind in _DIGEST_KINDS:
        recipient = _OTHER.get(role_for_username(actor))
        if recipient:
            db.get().execute("INSERT OR IGNORE INTO digest_pending(recipient_role, event_id, actor, at)"
                             " VALUES(?,?,?,?)", (recipient, ev["id"], actor, ev["at"]))


def _count(kind: str, n: int) -> str:
    if kind == "comment_added":
        return f"{n} comment{'' if n == 1 else 's'}"
    if kind == "reply_added":
        return f"{n} repl{'y' if n == 1 else 'ies'}"
    if kind == "comment_resolved":
        return f"{n} resolved"
    if kind == "comment_fixed":
        return f"{n} marked fixed"
    if kind == "guest_notes_added":
        return f"{n} guest note{'' if n == 1 else 's'} to approve"
    return "started over" if n == 1 else f"started over {n} times"


def label(edit_id, iteration_id) -> str:
    edit = es.get_edit(edit_id) if edit_id is not None else None
    it = es.get_iteration(iteration_id) if iteration_id is not None else None
    name = edit["name"] if edit else "something deleted"
    return f"{name} v{it['version']}" if it else name


def _digest(rows) -> str:
    """rows in event order: actor -> (edit, iteration) -> kind -> count, each in first-seen order."""
    by_actor: dict[str, dict[tuple, dict[str, int]]] = {}
    for r in rows:
        group = by_actor.setdefault(r["actor"], {}).setdefault((r["edit_id"], r["iteration_id"]), {})
        group[r["kind"]] = group.get(r["kind"], 0) + 1
    lines = []
    for actor, groups in by_actor.items():
        parts = [", ".join(_count(k, c[k]) for k in _COUNTED if k in c) + " on " + label(*key)
                 for key, c in groups.items()]
        lines.append(f"{display_name(actor)}: " + "; ".join(parts))
    return "; ".join(lines) + "."


def _ready(project_ids) -> "str | None":
    """One message for a batch of finished uploads, each project once, in finishing order."""
    # Gone, or on its way out, is not news: a DM pointing at a VOD being deleted only confuses.
    ps = [p for p in (es.get_project(i) for i in dict.fromkeys(project_ids))
          if p is not None and p["deleted_at"] is None and p["vod_status"] not in ("deleting", "deleted")
          and not deletions.has_live_request("project", p["id"])]
    if not ps:
        return None
    if len(ps) == 1:
        what = "tape" if ps[0]["kind"] == "tape" else "VOD"
        return f"New {what} ready: {ps[0]['name']}. Open the editor page to download it."
    tapes = sum(p["kind"] == "tape" for p in ps)
    counts = [f"{n} new {w}{'' if n == 1 else 's'}" for n, w in ((len(ps) - tapes, "VOD"), (tapes, "tape")) if n]
    names = ", ".join(p["name"] for p in ps[:_READY_NAMES])
    if len(ps) > _READY_NAMES:
        names += f" and {len(ps) - _READY_NAMES} more"
    return f"{' and '.join(counts)} are ready: {names}. Open the editor page to download them."


def _refs(summaries) -> str:
    """references.py writes "<actor> added a reference reel: <title>"; logins never hold ': '."""
    titles = [s.split(": ", 1)[-1] for s in summaries]
    if len(titles) == 1:
        return f"New reference reel: {titles[0]}. Open the editor page to watch it."
    names = ", ".join(titles[:_READY_NAMES])
    if len(titles) > _READY_NAMES:
        names += f" and {len(titles) - _READY_NAMES} more"
    return f"{len(titles)} new reference reels: {names}. Open the editor page to watch them."


def _flush(now: float) -> None:
    conn = db.get()
    due = conn.execute("SELECT recipient_role, MAX(event_id) FROM digest_pending GROUP BY recipient_role"
                       " HAVING MAX(at) <= ?", (now - DIGEST_QUIET_SECONDS,)).fetchall()
    for recipient, max_id in due:
        try:
            with db.transaction():
                rows = conn.execute(
                    "SELECT d.actor, e.kind, e.project_id, e.edit_id, e.iteration_id, e.summary FROM digest_pending d"
                    " JOIN events e ON e.id=d.event_id WHERE d.recipient_role=? AND d.event_id<=?"
                    " ORDER BY d.event_id", (recipient, max_id)).fetchall()
                conn.execute("DELETE FROM digest_pending WHERE recipient_role=? AND event_id<=?",
                             (recipient, max_id))
                if recipient == _READY:
                    text = _ready([r["project_id"] for r in rows])
                    if text:
                        notify_outbox.enqueue("editor", text, f"ready:{max_id}", now)
                elif recipient == _REFS:
                    if rows:
                        notify_outbox.enqueue("editor", _refs([r["summary"] for r in rows]), f"refs:{max_id}", now)
                elif rows:
                    notify_outbox.enqueue(recipient, _digest(rows), f"digest:{recipient}:{max_id}", now,
                                          channel="editor")  # used only for streamer rows
        except Exception:
            log.exception("Digest for %s failed", recipient)


async def run(now: float) -> None:
    """Scheduler job. Never raises."""
    try:
        # Every schema before any transaction: db.ensure raises inside one.
        notify_outbox.ensure_schema()
        es._c()
        deletions._c()  # _ready reads delete_requests inside a transaction
        db.ensure(_DDL)
        raw = db.meta_get(_CURSOR)
        if raw is None:  # first run on an existing database: don't DM history
            raw = str(es._c().execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])
            with db.transaction():
                db.meta_set(_CURSOR, raw)
        cursor = int(raw)
        for ev in es.events_since(cursor):
            try:
                with db.transaction():
                    _handle(ev, now)
                    db.meta_set(_CURSOR, str(ev["id"]))
            except Exception:
                log.exception("Event %s could not be processed; retrying next tick", ev["id"])
                break
        _flush(now)
    except Exception:
        log.exception("Notifier run failed")


def set_boot_last_seen(prev: "float | None") -> None:
    """main.py passes scheduler.last_seen() read BEFORE scheduler.start(): the first tick overwrites it."""
    global _boot_last_seen
    _boot_last_seen = prev


async def back_online_once(now: float) -> None:
    """Scheduler job (so only on sane ticks), effective once per process: after an outage longer
    than OUTAGE_SECONDS the editor is told the site is back. The key dedupes a crash-loop of restarts."""
    global _back_online_done
    if _back_online_done:
        return
    prev = _boot_last_seen
    if prev is not None and now - prev > OUTAGE_SECONDS:
        notify_outbox.enqueue(
            "editor", f"The editor site is back online (it was down for about {round((now - prev) / 60)} min).",
            f"back_online:{int(prev)}", now)
    _back_online_done = True  # after enqueue: a failed write retries next tick


def _reset_for_tests() -> None:
    global _boot_last_seen, _back_online_done
    _boot_last_seen = None
    _back_online_done = False
