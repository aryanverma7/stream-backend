"""Flat finder state in app.db: every listing seen (for "new since last search" and imported
pages), the geocode cache, and a short-lived page cache so re-running a search with another
filter costs the sites nothing."""
from __future__ import annotations

import json
import time
from datetime import date, timedelta

from core import db
from flats.models import Listing

_DDL = """
CREATE TABLE IF NOT EXISTS flat_listings (
    source TEXT, id TEXT, mode TEXT, data TEXT, first_seen TEXT, last_seen TEXT,
    imported INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (source, id));
CREATE TABLE IF NOT EXISTS flat_geocode (key TEXT PRIMARY KEY, lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS flat_pages (url TEXT PRIMARY KEY, fetched_at REAL, items TEXT);
"""
PAGE_MAX_AGE = 6 * 3600
PAGE_KEEP = 24 * 3600


def _c():
    db.ensure(_DDL)
    return db.get()


def save(listings: list[Listing], mode: str, imported: bool = False) -> dict[tuple[str, str], str]:
    """Upsert; returns (source, id) -> first_seen date for the given listings."""
    _c()
    today = date.today().isoformat()
    with db.transaction() as c:
        c.executemany(
            """INSERT INTO flat_listings VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(source, id) DO UPDATE SET data = excluded.data, mode = excluded.mode,
                 last_seen = excluded.last_seen, imported = max(imported, excluded.imported)""",
            [(l.source, l.id, mode, json.dumps(l.to_dict()), today, today, int(imported)) for l in listings])
        out = {}
        for l in listings:
            row = c.execute("SELECT first_seen FROM flat_listings WHERE source=? AND id=?", (l.source, l.id)).fetchone()
            out[(l.source, l.id)] = row["first_seen"]
    return out


def imported_since(mode: str, days: int = 14) -> list[Listing]:
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    rows = _c().execute("SELECT data FROM flat_listings WHERE imported=1 AND mode=? AND last_seen>=?",
                        (mode, cutoff)).fetchall()
    return [Listing(**json.loads(r["data"])) for r in rows]


def page_get(url: str, max_age: float = PAGE_MAX_AGE, now: float | None = None) -> list[dict] | None:
    now = time.time() if now is None else now
    row = _c().execute("SELECT fetched_at, items FROM flat_pages WHERE url=?", (url,)).fetchone()
    if row is None or now - row["fetched_at"] > max_age:
        return None
    return json.loads(row["items"])


def page_put(url: str, items: list[dict], now: float | None = None) -> None:
    now = time.time() if now is None else now
    _c()
    with db.transaction() as c:
        c.execute("INSERT OR REPLACE INTO flat_pages VALUES (?, ?, ?)", (url, now, json.dumps(items)))
        c.execute("DELETE FROM flat_pages WHERE fetched_at < ?", (now - PAGE_KEEP,))


def geocode_get(key: str):
    """None = never asked; [] = asked and not found; [lat, lon] = found."""
    row = _c().execute("SELECT lat, lon FROM flat_geocode WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    return [] if row["lat"] is None else [row["lat"], row["lon"]]


def geocode_put(key: str, center) -> None:
    _c().execute("INSERT OR REPLACE INTO flat_geocode VALUES (?, ?, ?)",
                 (key, *(center if center else (None, None))))
