"""Scraper alerts for the owner: what a search source or a site sign-in ran into, newest first.

add() is called where the trouble is seen (search.run's one_source, mem_api's refusals). The message is
redacted of proxy credentials and capped, the same source+kind is recorded at most once per DEDUPE_SECONDS,
and every add prunes to the newest KEEP rows of the last KEEP_DAYS."""
from __future__ import annotations

import re
import time

from core import db
from core.config import config
from core.logger import get_logger
from editor import notify_outbox
from flats import browser

log = get_logger("flats")

_DDL = """CREATE TABLE IF NOT EXISTS flat_alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
    source TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL, acked INTEGER NOT NULL DEFAULT 0);"""
KINDS = ("blocked", "cooldown", "fetch_failed", "browser_unavailable", "proxy_exhausted", "empty_result")
MAX_CHARS, KEEP, KEEP_DAYS, DEDUPE_SECONDS = 300, 500, 30, 600
_SECRET = re.compile(r"(?i)\b(password|passwd|pass|pwd|secret|token|key)=[^&\s]+")


def _c():
    db.ensure(_DDL)
    return db.get()


def clean(message: str) -> str:
    proxies = config.get("flats_proxies") or []
    if isinstance(proxies, str):
        proxies = re.split(r"[\s,]+", proxies)
    s = browser.redact(str(message), [p for p in proxies if isinstance(p, str) and p.strip()])
    return _SECRET.sub(lambda m: m.group(1) + "=***", s)[:MAX_CHARS]


def add(source: str, kind: str, message: str, now: float | None = None) -> int | None:
    """Record an alert; returns its id, or None when the same source+kind was recorded within DEDUPE_SECONDS.
    Never raises: an alert is a side note to the caller's real work, so a failure is logged and dropped."""
    try:
        now = time.time() if now is None else now
        text = clean(message)
        c = _c()
        if c.execute("SELECT 1 FROM flat_alerts WHERE source=? AND kind=? AND at > ?",
                     (source, kind, now - DEDUPE_SECONDS)).fetchone():
            return None
        with db.transaction():
            aid = c.execute("INSERT INTO flat_alerts (at, source, kind, message) VALUES (?, ?, ?, ?)",
                            (now, source, kind, text)).lastrowid
            c.execute("DELETE FROM flat_alerts WHERE at < ?", (now - KEEP_DAYS * 86400,))
            c.execute("DELETE FROM flat_alerts WHERE id NOT IN (SELECT id FROM flat_alerts ORDER BY id DESC LIMIT ?)",
                      (KEEP,))
    except Exception as e:
        log.warning("flats: alert %s/%s not recorded: %s", source, kind, type(e).__name__)
        return None
    return aid


def notify_blocked(source: str, text: str, now: float | None = None) -> None:
    """A search source's first block per local day DMs the streamer (outbox dedupe key; the outbox drops it while
    Discord notifications are off). Called by search.run only, with a URL-free text. Never raises."""
    now = time.time() if now is None else now
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    try:
        notify_outbox.ensure_schema()
        notify_outbox.enqueue("streamer", f"Flat finder: {text}", f"flats_blocked:{source}:{day}", now, channel="flats")
    except Exception as e:
        log.warning("flats: blocked DM not queued (%s)", type(e).__name__)


def recent(limit: int = 100) -> list[dict]:
    rows = _c().execute("SELECT * FROM flat_alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{**dict(r), "acked": bool(r["acked"])} for r in rows]


def last_for(source: str) -> dict | None:
    r = _c().execute("SELECT * FROM flat_alerts WHERE source=? ORDER BY id DESC LIMIT 1", (source,)).fetchone()
    return {**dict(r), "acked": bool(r["acked"])} if r else None


def unacked() -> int:
    return _c().execute("SELECT count(*) FROM flat_alerts WHERE acked=0").fetchone()[0]


def ack(ids: list[int] | None) -> None:
    """ids None acks every alert."""
    c = _c()
    if ids is None:
        c.execute("UPDATE flat_alerts SET acked=1")
    else:
        c.executemany("UPDATE flat_alerts SET acked=1 WHERE id=?", [(i,) for i in ids])


def clear() -> None:
    _c().execute("DELETE FROM flat_alerts")


def ok(source: str, now: float | None = None) -> None:
    db.meta_set(f"flats_last_ok_{source}", str(time.time() if now is None else now))


def last_ok(source: str) -> float | None:
    v = db.meta_get(f"flats_last_ok_{source}")
    return float(v) if v else None
