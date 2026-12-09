"""Our own count of billed Google requests per local day ("routes" = Routes API, "places" = Places Autocomplete),
kept in app.db so it survives restarts, plus the daily caps from config. This is what this server sent, not Google's
billing: the owner should also set a hard daily quota in Google Cloud Console."""
from __future__ import annotations

import time

from core import db
from core.config import config

_DDL = """CREATE TABLE IF NOT EXISTS flat_google_usage (day TEXT NOT NULL, api TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, api));"""
APIS = ("routes", "places")
CAP_KEYS = {"routes": "flats_route_per_day", "places": "flats_google_suggest_per_day"}
CAP_DEFAULTS = {"routes": 300, "places": 100}  # kept small: every request is billed
KEEP_DAYS = 120


def _c():
    db.ensure(_DDL)
    return db.get()


def _day(now: float | None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() if now is None else now))


def cap(api: str) -> int:
    v = config.get(CAP_KEYS[api], CAP_DEFAULTS[api])
    return CAP_DEFAULTS[api] if v is None else int(v)


def add(api: str, n: int = 1, now: float | None = None) -> None:
    c, day = _c(), _day(now)
    cutoff = _day((time.time() if now is None else now) - KEEP_DAYS * 86400)
    with db.transaction():
        c.execute("INSERT INTO flat_google_usage (day, api, n) VALUES (?, ?, ?) "
                  "ON CONFLICT(day, api) DO UPDATE SET n = n + excluded.n", (day, api, n))
        c.execute("DELETE FROM flat_google_usage WHERE day < ?", (cutoff,))


def today(api: str, now: float | None = None) -> int:
    row = _c().execute("SELECT n FROM flat_google_usage WHERE day=? AND api=?", (_day(now), api)).fetchone()
    return row[0] if row else 0


def month(api: str, now: float | None = None) -> int:
    row = _c().execute("SELECT SUM(n) FROM flat_google_usage WHERE day LIKE ? AND api=?",
                       (_day(now)[:7] + "-%", api)).fetchone()
    return row[0] or 0


def allow(api: str, now: float | None = None) -> bool:
    """False once today's count has reached the cap (always False when the cap is 0)."""
    return today(api, now) < cap(api)
