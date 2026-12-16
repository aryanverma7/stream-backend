"""Refusal backoff, one row per thing a site refused (a listing source, or one mem's sign-in to a site).

A refusal waits 30 min, then doubles up to 24 h (a browser source: 6 h up to 48 h); success resets it. Nothing retries on its own: once the wait
has passed, the next real use (a search, a reveal, a login start) tries once more."""
from __future__ import annotations

import time

from core import db

_DDL = "CREATE TABLE IF NOT EXISTS flat_blocks (key TEXT PRIMARY KEY, n INTEGER, until REAL, reason TEXT);"
FIRST, MAX = 1800, 86400
BROWSER_FIRST, BROWSER_MAX = 6 * 3600, 48 * 3600  # a browser source refused: those sites ban for long


def _c():
    db.ensure(_DDL)
    return db.get()


def wait(key: str, now: float | None = None) -> int | None:
    """Seconds still to wait before this may be tried again, or None if it may be now."""
    now = time.time() if now is None else now
    row = _c().execute("SELECT until FROM flat_blocks WHERE key=?", (key,)).fetchone()
    return int(row["until"] - now) + 1 if row and row["until"] and row["until"] > now else None


def refused(key: str, reason: str = "", now: float | None = None, first: int = FIRST, cap: int = MAX) -> float:
    """Record a refusal; returns the time it may be tried again (first, doubling up to cap)."""
    now = time.time() if now is None else now
    c = _c()
    row = c.execute("SELECT n FROM flat_blocks WHERE key=?", (key,)).fetchone()
    n = (row["n"] if row else 0) + 1
    until = now + min(first * 2 ** (n - 1), cap)
    c.execute("INSERT OR REPLACE INTO flat_blocks VALUES (?, ?, ?, ?)", (key, n, until, reason[:200]))
    return until


def count(key: str) -> int:
    """Refusals in a row so far (0 after a success)."""
    row = _c().execute("SELECT n FROM flat_blocks WHERE key=?", (key,)).fetchone()
    return row["n"] if row else 0


def clear_wait(key: str) -> None:
    """The owner's "try again now": the next use tries at once; the doubling count stays until a success."""
    _c().execute("UPDATE flat_blocks SET until=NULL WHERE key=?", (key,))


def ok(key: str) -> None:
    _c().execute("DELETE FROM flat_blocks WHERE key=?", (key,))


def forget_prefix(prefix: str) -> None:
    _c().execute("DELETE FROM flat_blocks WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))
