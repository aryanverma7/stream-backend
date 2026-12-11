"""Our own count of billed Google requests per local day ("routes" = Routes API, "places" = Places Autocomplete),
kept in app.db so it survives restarts, plus the daily caps, a rupee spend ESTIMATE from those counts, the monthly spend limit and the stop switch. This is
what this server sent, not Google's billing: the owner should also set a hard daily quota in Google Cloud Console."""
from __future__ import annotations

import time

from core import db
from core.config import config
from core.logger import get_logger
from editor import notify_outbox

log = get_logger("flats")

_DDL = """CREATE TABLE IF NOT EXISTS flat_google_usage (day TEXT NOT NULL, api TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, api));"""
APIS = ("routes", "places", "geocode")
CAP_KEYS = {"routes": "flats_route_per_day", "places": "flats_google_suggest_per_day",
            "geocode": "flats_google_geocode_per_day"}
CAP_DEFAULTS = {"routes": 300, "places": 100, "geocode": 150}  # kept small: every request is billed
KEEP_DAYS = 120
_notified: set[str] = set()  # dedupe keys this process already queued a DM for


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


# Rupee estimates from our own counts (an API key cannot read Google's billing). Owner-editable in Settings.
PRICE_KEYS = {"routes": "google_price_routes_per_1000_inr", "places": "google_price_places_per_1000_inr",
              "geocode": "google_price_geocode_per_1000_inr"}
PRICE_DEFAULTS = {"routes": 880, "places": 250, "geocode": 440}
FREE_KEYS = {"routes": "google_free_routes_per_month", "places": "google_free_places_per_month",
             "geocode": "google_free_geocode_per_month"}
FREE_DEFAULTS = {"routes": 5000, "places": 10000, "geocode": 10000}
LIMIT_KEY, LIMIT_DEFAULT = "google_spend_limit_month_inr", 500
ENABLED_KEY = "flats_google_enabled"
NAMES = {"routes": "routes", "places": "type-ahead", "geocode": "locality lookup"}
PAUSED = {"routes": "Commute searches", "places": "Google type-ahead suggestions",
          "geocode": "Commute locality lookups"}


def _num(key: str, default):
    v = config.get(key, default)
    return default if v is None else v


def enabled() -> bool:
    return bool(_num(ENABLED_KEY, True))


def free(api: str) -> int:
    return int(_num(FREE_KEYS[api], FREE_DEFAULTS[api]))


def month_limit() -> float:
    return float(_num(LIMIT_KEY, LIMIT_DEFAULT))


def estimate(api: str, n: int) -> float:
    """Estimated INR for n requests in one month: the monthly free allowance first, then the per-1000 price."""
    return max(0, n - free(api)) * float(_num(PRICE_KEYS[api], PRICE_DEFAULTS[api])) / 1000


def spend_view(now: float | None = None) -> dict:
    per = {}
    for api in APIS:
        m, t = month(api, now), today(api, now)
        per[api] = (estimate(api, m), estimate(api, m) - estimate(api, m - t))  # (month, today)
    return {"today_inr": round(sum(v[1] for v in per.values()), 2),
            "month_inr": round(sum(v[0] for v in per.values()), 2),
            "routes_month_inr": round(per["routes"][0], 2), "places_month_inr": round(per["places"][0], 2),
            "geocode_month_inr": round(per["geocode"][0], 2),
            "month_limit_inr": month_limit()}


def blocked(api: str, now: float | None = None) -> str | None:
    """Why a request to api must not be sent now: "stopped" (switch off), "monthly" (estimated spend reached the
    monthly limit), "daily" (today's count reached the api's cap), or None."""
    if not enabled():
        return "stopped"
    limit = month_limit()
    if limit > 0 and sum(estimate(a, month(a, now)) for a in APIS) >= limit:
        return "monthly"
    if today(api, now) >= cap(api):
        return "daily"
    return None


def _notify(api: str, why: str, now: float | None) -> None:
    """One Discord DM to the streamer per api per day ("daily") or per month ("monthly"); the outbox's
    dedupe key makes a repeat harmless, and `_notified` (this process) skips even its DB work, since a refusal can come
    once per keystroke. A cap of 0 means "off", never a limit reached, so it sends nothing. Never raises: a broken
    outbox must not break a search."""
    if why == "daily" and cap(api) <= 0:
        return
    day = _day(now)
    key = f"google_cap:{api}:{day}" if why == "daily" else f"google_spend:{day[:7]}"
    if key in _notified:
        return
    spent = round(spend_view(now)["month_inr"])
    if why == "daily":
        text = (f"Flat finder: the daily Google {NAMES[api]} limit ({cap(api)}) was reached. Estimated spend this "
                f"month: Rs {spent}. {PAUSED[api]} are paused until tomorrow.")
    else:
        text = (f"Flat finder: the estimated Google spend this month (Rs {spent}) reached the limit of "
                f"Rs {month_limit():g}. Google requests are paused until next month or until the limit is raised.")
    try:
        notify_outbox.ensure_schema()
        notify_outbox.enqueue("streamer", text, key, now, channel="google")
        _notified.add(key)  # ponytail: grows by ~2 keys a day per process; prune if the process ever runs for years
    except Exception as e:
        log.warning("flats: Google limit DM not queued (%s)", type(e).__name__)


def refused(api: str, now: float | None = None) -> str | None:
    """blocked(), and a "daily"/"monthly" refusal queues the streamer's Discord DM."""
    why = blocked(api, now)
    if why in ("daily", "monthly"):
        _notify(api, why, now)
    return why


def allow(api: str, now: float | None = None) -> bool:
    """True when a request may be sent (see refused())."""
    return refused(api, now) is None
