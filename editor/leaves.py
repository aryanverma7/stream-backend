"""The editor's leave: sick days (per calendar month) and exam days (per calendar quarter), local time.

Either role takes a range of days from PAST_DAYS ago to AHEAD_DAYS ahead; it is granted at once, all or
nothing, and refused with a plain reason when it would go over the allowance (config
editor_sick_leaves_per_month, editor_exam_leaves_per_quarter; live leaves count, no carry-over) or a day
already has a live leave (a partial unique index, so two racing requests can't both get it). Taking and
cancelling each record one event (leave_taken / leave_cancelled) whose summary is the whole message:
the bell shows it to the other role, and notifier DMs it to the streamer when the editor did it.
A cancelled leave stays as a row (cancelled_at) and frees its day and its allowance.
"""
import time
from datetime import date, timedelta

from core import db
from core.auth import role_for_username
from core.config import config
from editor import editor_store as es

KINDS = ("sick", "exam")
NOTE_MAX = 200
PAST_DAYS = 7
AHEAD_DAYS = 120
HISTORY_DAYS = 365
DEFAULT_ALLOWED = {"sick": 2, "exam": 4}
_CONFIG = {"sick": "editor_sick_leaves_per_month", "exam": "editor_exam_leaves_per_quarter"}
_PERIOD_WORD = {"sick": "month", "exam": "quarter"}

_DDL = """
CREATE TABLE IF NOT EXISTS editor_leaves(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL CHECK(kind IN ('sick','exam')), day TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL, created_at REAL NOT NULL,
  cancelled_at REAL, cancelled_by TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS editor_leaves_live_day ON editor_leaves(day) WHERE cancelled_at IS NULL;
"""


def _c():
    es._c()
    db.ensure(_DDL)
    return db.get()


def period(kind: str, d: date) -> str:
    """'YYYY-MM' for sick leave, 'YYYY-Qn' for exam leave."""
    return f"{d:%Y-%m}" if kind == "sick" else f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def allowed(kind: str) -> int:
    try:
        return max(0, int(config.get(_CONFIG[kind], DEFAULT_ALLOWED[kind])))
    except (TypeError, ValueError):
        return DEFAULT_ALLOWED[kind]


def nice(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def _used(kind: str, per: str) -> int:
    return sum(period(kind, date.fromisoformat(r[0])) == per for r in _c().execute(
        "SELECT day FROM editor_leaves WHERE kind=? AND cancelled_at IS NULL", (kind,)))


def live_days(first: str, last: str) -> set:
    """Live leave days (YYYY-MM-DD) from first to last inclusive."""
    return {r[0] for r in _c().execute(
        "SELECT day FROM editor_leaves WHERE cancelled_at IS NULL AND day BETWEEN ? AND ?", (first, last))}


def get(id) -> "dict | None":
    row = _c().execute("SELECT * FROM editor_leaves WHERE id=?", (id,)).fetchone()
    return dict(row) if row else None


def view(now: "float | None" = None) -> dict:
    now = time.time() if now is None else now
    today = date.fromtimestamp(now)
    rows = [dict(r) for r in _c().execute("SELECT * FROM editor_leaves WHERE day>=? ORDER BY day DESC, id DESC",
                                          ((today - timedelta(days=HISTORY_DAYS)).isoformat(),))]
    balance = {}
    for kind in KINDS:
        per = period(kind, today)
        balance[kind] = {"used": _used(kind, per), "allowed": allowed(kind), _PERIOD_WORD[kind]: per}
    return {"leaves": rows, "balance": balance}


def _day(v, what) -> date:
    try:
        d = date.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        d = None
    if d is None or d.isoformat() != v:
        raise ValueError(f"{what} must be a date written YYYY-MM-DD")
    return d


def _actor_word(actor: str) -> str:
    return "Editor" if role_for_username(actor) == "editor" else "Streamer"


def take(kind, first, last, note, actor: str, now: "float | None" = None) -> list:
    """Every day from first to last (last None = just first). ValueError with a plain reason otherwise."""
    now = time.time() if now is None else now
    if kind not in KINDS:
        raise ValueError('kind must be "sick" or "exam"')
    note = "" if note is None else note
    if not isinstance(note, str) or len(note.strip()) > NOTE_MAX:
        raise ValueError(f"The note can be at most {NOTE_MAX} characters")
    note = note.strip()
    start = _day(first, "from")
    end = start if last is None else _day(last, "to")
    if end < start:
        raise ValueError("The last day can't be before the first")
    today = date.fromtimestamp(now)
    if start < today - timedelta(days=PAST_DAYS) or end > today + timedelta(days=AHEAD_DAYS):
        raise ValueError(f"Leave can be taken from {PAST_DAYS} days ago to {AHEAD_DAYS} days ahead")
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    conn = _c()
    with db.transaction():
        taken = live_days(start.isoformat(), end.isoformat())
        if taken:
            raise ValueError(f"There is already leave on {nice(date.fromisoformat(min(taken)))}")
        new: dict = {}
        for d in days:
            new[period(kind, d)] = new.get(period(kind, d), 0) + 1
        for per, n in new.items():
            used, cap = _used(kind, per), allowed(kind)
            if used + n > cap:
                raise ValueError(f"That is over the {kind} leave allowance: {used} of {cap} used this "
                                 f"{_PERIOD_WORD[kind]} ({per}), {n} more asked")
        ids = [conn.execute("INSERT INTO editor_leaves(kind, day, note, created_by, created_at) VALUES(?,?,?,?,?)",
                            (kind, d.isoformat(), note, actor, now)).lastrowid for d in days]
        when = nice(start) if len(days) == 1 else f"{nice(start)} - {nice(end)} ({len(days)} days)"
        per = period(kind, start)
        text = (f"{_actor_word(actor)} took {kind} leave: {when} "
                f"({_used(kind, per)} of {allowed(kind)} this {_PERIOD_WORD[kind]}).")
        if note:
            text += f" Note: {note}"
        es.record_event(actor, "leave_taken", text, now=now)
    return [get(i) for i in ids]


def cancel(id, actor: str, now: "float | None" = None) -> "dict | None":
    """None when not found. PermissionError: the editor may cancel only his own days not yet past."""
    now = time.time() if now is None else now
    conn = _c()
    with db.transaction():
        row = get(id)
        if row is None:
            return None
        if row["cancelled_at"] is not None:
            raise ValueError("This leave is already cancelled")
        if role_for_username(actor) != "admin":
            if row["created_by"].lower() != actor.lower():
                raise PermissionError("You can only cancel leave you took")
            if row["day"] < date.fromtimestamp(now).isoformat():
                raise PermissionError("That day has already passed")
        conn.execute("UPDATE editor_leaves SET cancelled_at=?, cancelled_by=? WHERE id=?", (now, actor, id))
        es.record_event(actor, "leave_cancelled", f"{_actor_word(actor)} cancelled {row['kind']} leave: "
                        f"{nice(date.fromisoformat(row['day']))}.", now=now)
    return get(id)
