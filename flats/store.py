"""Flat finder state in app.db: every listing seen (for "new since last search" and imported
pages), the geocode cache, and a short-lived page cache so re-running a search with another
filter costs the sites nothing."""
from __future__ import annotations

import json
import time
from datetime import date, timedelta

from core import db
from core.config import config
from core.logger import get_logger
from flats.models import Listing

_DDL = """
CREATE TABLE IF NOT EXISTS flat_listings (
    source TEXT, id TEXT, mode TEXT, data TEXT, first_seen TEXT, last_seen TEXT,
    imported_at TEXT, PRIMARY KEY (source, id));  -- imported_at unused (imports live in flat_imports); never released, so left in place
CREATE TABLE IF NOT EXISTS flat_geocode (key TEXT PRIMARY KEY, lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS flat_pages (url TEXT PRIMARY KEY, fetched_at REAL, items TEXT);
CREATE TABLE IF NOT EXISTS flat_pois (key TEXT PRIMARY KEY, fetched_at REAL, data TEXT);    -- one 0.01 deg cell
CREATE TABLE IF NOT EXISTS flat_routes (key TEXT PRIMARY KEY, fetched_at REAL, data TEXT);  -- travel seconds
CREATE TABLE IF NOT EXISTS flat_places (key TEXT PRIMARY KEY, fetched_at REAL, data TEXT);  -- localities between offices
CREATE TABLE IF NOT EXISTS flat_imports (username TEXT, source TEXT, id TEXT, mode TEXT, data TEXT,
    imported_at TEXT, PRIMARY KEY (username, source, id));  -- each importer's own copy; nobody else's import touches it
CREATE TABLE IF NOT EXISTS flat_area_urls (key TEXT PRIMARY KEY, fetched_at REAL, data TEXT);  -- a site's URL for an area, found by its own search box
CREATE TABLE IF NOT EXISTS flat_image_hash (url TEXT PRIMARY KEY, hash TEXT, fetched_at REAL);  -- hash NULL = failed
"""
CACHE_TABLES = ("flat_pois", "flat_routes", "flat_places", "flat_area_urls")
CACHE_MAX_AGE = 30 * 86400
log = get_logger("flats")
PAGE_KEEP = 24 * 3600  # or the TTL, when that is longer


IMPORTS_PER_USER = 2000  # stored imported listings per person; the oldest go first
IMPORT_DAYS = 14  # an import joins its owner's searches this long, then it is deleted


IMAGE_HASH_DAYS = 90  # a forgotten hash only costs one download again


def _c():
    db.ensure(_DDL)
    return db.get()


def save(listings: list[Listing], mode: str) -> dict[tuple[str, str], str]:
    """A search's upsert; returns (source, id) -> first_seen date for the given listings."""
    _c()
    today = date.today().isoformat()
    with db.transaction() as c:
        rows = []
        for l in listings:
            d = l.to_dict()
            if not d.get("site_ref") and (old := c.execute("SELECT data FROM flat_listings WHERE source=? AND id=?",
                                                          (l.source, l.id)).fetchone()):
                d["site_ref"] = json.loads(old["data"]).get("site_ref") or {}  # never lose the ids a reveal needs
            rows.append((l.source, l.id, mode, json.dumps(d), today, today))
        c.executemany(
            """INSERT INTO flat_listings VALUES (?, ?, ?, ?, ?, ?, NULL)
               ON CONFLICT(source, id) DO UPDATE SET data = excluded.data, mode = excluded.mode,
                 last_seen = excluded.last_seen""", rows)
        out = {}
        for l in listings:
            row = c.execute("SELECT first_seen FROM flat_listings WHERE source=? AND id=?", (l.source, l.id)).fetchone()
            out[(l.source, l.id)] = row["first_seen"]
    return out


def first_seen(keys: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Read-only first_seen lookup, for searches that must not write the shared table."""
    c = _c()
    out = {}
    for k in keys:
        row = c.execute("SELECT first_seen FROM flat_listings WHERE source=? AND id=?", k).fetchone()
        if row:
            out[k] = row["first_seen"]
    return out


def save_import(listings: list[Listing], mode: str, username: str) -> None:
    """Store this user's own copy of each listing (only they see it); keeps their newest IMPORTS_PER_USER.
    site_ref is dropped: a contact reveal only ever sends the site ids the hub scraped itself."""
    _c()
    listings = [Listing(**{**l.to_dict(), "site_ref": {}}) for l in listings]
    name, today = username.lower(), date.today().isoformat()
    with db.transaction() as c:
        c.executemany("INSERT OR REPLACE INTO flat_imports VALUES (?, ?, ?, ?, ?, ?)",  # REPLACE: newest rowid
                      [(name, l.source, l.id, mode, json.dumps(l.to_dict()), today) for l in listings])
        c.execute("DELETE FROM flat_imports WHERE username=? AND imported_at<?",  # searches ignore them by then
                  (name, (date.today() - timedelta(days=IMPORT_DAYS)).isoformat()))
        c.execute("""DELETE FROM flat_imports WHERE username=? AND rowid NOT IN
                     (SELECT rowid FROM flat_imports WHERE username=? ORDER BY rowid DESC LIMIT ?)""",
                  (name, name, IMPORTS_PER_USER))


def imported_since(mode: str, username: str, days: int = IMPORT_DAYS) -> list[Listing]:
    """This user's own imported copies from the last `days`; a search seeing them again does not extend that."""
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    rows = _c().execute("SELECT source, id, data FROM flat_imports WHERE username=? AND imported_at>=? AND mode=?",
                        (username.lower(), cutoff, mode)).fetchall()
    out = []
    for r in rows:
        try:
            out.append(Listing(**{**json.loads(r["data"]), "site_ref": {}}))  # a page anyone can fake: its ids
        except (TypeError, ValueError):  # one bad stored row must not fail every search
            log.warning("flats: skipping unreadable stored listing %s/%s", r["source"], r["id"])
    return out


def page_max_age() -> float:
    """flats_page_ttl_hours (default 6) in seconds."""
    try:
        return max(0.0, float(config.get("flats_page_ttl_hours", 6))) * 3600
    except (TypeError, ValueError):
        return 6 * 3600


def page_get(url: str, max_age: float | None = None, now: float | None = None) -> list[dict] | None:
    now = time.time() if now is None else now
    max_age = page_max_age() if max_age is None else max_age
    row = _c().execute("SELECT fetched_at, items FROM flat_pages WHERE url=?", (url,)).fetchone()
    if row is None or now - row["fetched_at"] > max_age:
        return None
    return json.loads(row["items"])


def page_put(url: str, items: list[dict], now: float | None = None) -> None:
    now = time.time() if now is None else now
    _c()
    with db.transaction() as c:
        c.execute("INSERT OR REPLACE INTO flat_pages VALUES (?, ?, ?)", (url, now, json.dumps(items)))
        c.execute("DELETE FROM flat_pages WHERE fetched_at < ?", (now - max(PAGE_KEEP, page_max_age()),))


def cache_get(table: str, key: str, now: float | None = None, max_age: float = CACHE_MAX_AGE):
    """The JSON stored under key if younger than max_age (30 days), else None."""
    assert table in CACHE_TABLES
    now = time.time() if now is None else now
    row = _c().execute(f"SELECT fetched_at, data FROM {table} WHERE key=?", (key,)).fetchone()
    if row is None or now - row["fetched_at"] > max_age:
        return None
    try:
        return json.loads(row["data"])
    except (TypeError, ValueError):  # a corrupt row is a miss, never a failed search
        return None


def cache_put(table: str, items: dict, now: float | None = None) -> None:
    """Store several key -> JSON value pairs in one transaction; drops rows past 30 days."""
    assert table in CACHE_TABLES
    now = time.time() if now is None else now
    _c()
    with db.transaction() as c:
        c.executemany(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?)",
                      [(k, now, json.dumps(v)) for k, v in items.items()])
        c.execute(f"DELETE FROM {table} WHERE fetched_at < ?", (now - CACHE_MAX_AGE,))


def geocode_get(key: str):
    """None = never asked; [] = asked and not found; [lat, lon] = found."""
    row = _c().execute("SELECT lat, lon FROM flat_geocode WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    return [] if row["lat"] is None else [row["lat"], row["lon"]]


def geocode_put(key: str, center) -> None:
    _c().execute("INSERT OR REPLACE INTO flat_geocode VALUES (?, ?, ?)",
                 (key, *(center if center else (None, None))))


IMAGE_FAIL_TTL = 86400  # a photo that would not download is tried again after a day


def image_hash_get(url: str, now: float | None = None) -> tuple[bool, int | None]:
    """(known, hash): known False = never hashed (or the failure is over a day old); hash None = failed."""
    now = time.time() if now is None else now
    row = _c().execute("SELECT hash, fetched_at FROM flat_image_hash WHERE url=?", (url,)).fetchone()
    if row is None or (row["hash"] is None and now - row["fetched_at"] > IMAGE_FAIL_TTL):
        return False, None
    return True, None if row["hash"] is None else int(row["hash"], 16)


def image_hash_put(hashes: dict[str, int | None], now: float | None = None) -> None:
    """Hex text: a 64-bit hash does not fit SQLite's signed integer. Never the image itself."""
    now = time.time() if now is None else now
    _c()
    with db.transaction() as c:
        c.executemany("INSERT OR REPLACE INTO flat_image_hash VALUES (?, ?, ?)",
                      [(u, None if h is None else f"{h:016x}", now) for u, h in hashes.items()])
        c.execute("DELETE FROM flat_image_hash WHERE fetched_at < ?", (now - IMAGE_HASH_DAYS * 86400,))
