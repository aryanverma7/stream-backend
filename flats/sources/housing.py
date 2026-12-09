"""Housing.com: refuses plain requests (406), so the hub reads it only through the browser fetcher (flats_browser).
The listings come from the page's own `bulkPropertyDetails` XHR, which the fetcher appends to the page as
hub-xhr script blocks; a page without them (what a real visit in a Chrome window gave, 2026-12-09) falls back to
its ld+json (imports.read_ld_json, also what a page the owner imports is read with): one Listing per project, price
the low end of its range, BHK and area unknown. A project from the XHR becomes one Listing per BHK configuration.
Each project's own page is never visited: a request per project for a BHK list is not worth it."""
from __future__ import annotations

import json
import re

from flats.browser import BrowserFetcher, BrowserUnavailable
from flats.models import Listing, Query
from flats.sources import area_url, cached_page, log, slug, to_int

NAME = "housing"
BROWSER = True
BASE = "https://housing.com"
DELAY = (4.0, 9.0)
_XHR = re.compile(r'<script type="application/json" id="hub-xhr">(.*?)</script>', re.S)
_CITY = {"bangalore": "bengaluru", "gurgaon": "gurugram", "bombay": "mumbai"}
_POSTER = {"Owner": "owner", "Agent": "agent", "Seller": "agent", "Builder": "builder"}


def _items(page: str) -> list[dict]:
    out = []
    for m in _XHR.finditer(page):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        got = (data.get("data") or {}).get("bulkPropertyDetails") if isinstance(data, dict) else None
        out += [x for x in got or [] if isinstance(x, dict)]
    return out


def _feature(x: dict, label: str) -> str:
    return next((str(f.get("description") or "") for f in x.get("features") or []
                 if isinstance(f, dict) and f.get("label") == label), "")


def _images(x: dict) -> list[str]:
    out = [(x.get("coverImage") or {}).get("src")] if not (x.get("coverImage") or {}).get("videoUrl") else []
    for group in (x.get("details") or {}).get("images") or []:
        for i in (group or {}).get("images") or []:
            if isinstance(i, dict) and not i.get("videoUrl"):
                out.append(i.get("src"))
    return [u for u in dict.fromkeys(out) if isinstance(u, str) and u.startswith("https://") and "youtube" not in u]


def _names(rows) -> list[str]:
    return [n for r in rows or [] if isinstance(r, dict) and (n := str(r.get("name") or "").strip())]


def _bhk(name) -> int | None:
    """2 from "2 BHK", "2.5 BHK" (never 25)."""
    m = re.match(r"\s*(\d+)", str(name or ""))
    return to_int(m.group(1)) if m else None


def _per_sqft(x: dict) -> float | None:
    """Rupees per sq ft: the "Avg. Price" feature (₹13.09 K/sq.ft), else price over built-up area."""
    m = re.search(r"([\d.]+)\s*(K)?\s*/\s*sq", _feature(x, "Avg. Price"), re.I)
    if m:
        return float(m.group(1)) * (1000 if m.group(2) else 1)
    area = to_int((x.get("builtUpArea") or {}).get("value"))
    return to_int(x.get("price")) / area if area and to_int(x.get("price")) else None


def parse(page: str, mode: str) -> list[Listing]:
    out = []
    for x in _items(page):
        lid = str(x.get("listingId") or "")
        if not lid:
            continue
        poly = x.get("polygonsHash") or {}
        try:
            lat, lon = float(x["coords"][0]), float(x["coords"][1])
        except (KeyError, IndexError, TypeError, ValueError):
            lat = lon = None
        project = x.get("propertyType") == "project"
        builder = ", ".join(_names(x.get("brands")))
        sellers = [s for s in x.get("sellers") or [] if isinstance(s, dict)]
        seller_names = _names(sellers)
        notes = [f"By {builder}." if builder else "",
                 f"Possession {p}." if (p := _feature(x, "Possession Starts")) else "",
                 "RERA verified." if "rera_verified" in (x.get("tags") or []) else "",
                 "Sellers: " + ", ".join(seller_names) + "." if seller_names else ""]
        price = x.get("price") or (x.get("displayPrice") or {}).get("value")
        price = to_int(price[0] if isinstance(price, list) and price else price)
        configs = [c for c in ((x.get("meta") or {}).get("paymentPlanBreakup") or {}).get("data") or []
                   if isinstance(c, dict) and _bhk(c.get("apartment_group_name"))]
        rate = _per_sqft(x) if len(configs) > 1 else None
        base = dict(
            source=NAME, mode=mode, url=BASE + x["url"] if str(x.get("url") or "").startswith("/") else BASE,
            title=str(x.get("title") or ""), society_name=(x.get("title") or None) if project else None,
            project_id=lid if project else None,
            building_type="apartment" if "apartment" in str(x.get("subtitle") or "").lower() else None,
            locality=(poly.get("locality") or {}).get("name") or (poly.get("sublocality") or {}).get("name"),
            lat=lat, lon=lon, images=_images(x),
            posted_by="builder" if project else _POSTER.get(str((sellers[0] if sellers else {}).get("type"))),
            posted_at=str(x.get("postedDate") or "")[:10] or None,
            description=" ".join(n for n in notes if n),
            site_ref={"listing_id": lid, "type": str(x.get("propertyType") or "")},
        )
        if not configs:
            bhk = re.search(r"(\d+)\s*BHK", f"{x.get('subtitle')} {x.get('title')}", re.I)
            out.append(Listing(id=lid, price=price, bhk=to_int(bhk.group(1)) if bhk else None,
                               builtup_sqft=to_int((x.get("builtUpArea") or {}).get("value")), **base))
            continue
        seen = set()
        for c in configs:
            bhk = _bhk(c["apartment_group_name"])
            if bhk in seen:
                continue
            seen.add(bhk)
            area = to_int(c.get("area_information"))
            # ponytail: one price per project; the others are ₹/sq ft x area, an estimate the description says,
            # or unknown when there is no rate or area
            first = c is configs[0]
            est = round(rate * area) if not first and rate and area else None
            out.append(Listing(id=f"{lid}-{bhk}", bhk=bhk, builtup_sqft=area, price=price if first else est,
                               **{**base, "description": base["description"] + (" Price estimated from ₹/sq ft." if est else "")}))
    return out


def search_url(q: Query, area: str, page: int) -> str:
    kind = "rent" if q.mode == "rent" else "buy"
    city = _CITY.get(q.city.strip().lower(), slug(q.city))
    return area_url(NAME, q.city, area, {"page": page} if page > 1 else {}) or \
        f"{BASE}/in/{kind}/{city}/{slug(area)}-gid/" + (f"?page={page}" if page > 1 else "")


def _parse_page(url: str, mode: str):
    def read(body: str) -> list[Listing]:
        from flats.imports import read_ld_json  # imports.py imports the sources: read lazily
        # ponytail: rent pages (/rent/flats-for-rent-in-...) were never seen; a shape this cannot read is an
        # empty page (cached_page logs it), never an error
        try:
            return parse(body, mode) or read_ld_json(body, url, mode)
        except Exception as e:
            log.info("flats: housing page %s unreadable (%s)", url.split("?")[0], type(e).__name__)
            return []
    return read


async def fetch(q: Query, area: str, center, http) -> list[Listing]:
    if not isinstance(http, BrowserFetcher):
        raise BrowserUnavailable("Housing.com needs flats_browser (camoufox or nodriver); send its pages by import")
    out = []
    for page in range(1, q.max_pages + 1):
        url = search_url(q, area, page)
        got = await cached_page(http, url, _parse_page(url, q.mode), DELAY)
        if not got:  # no wall and no listings: the area is done, not an error
            break
        out += got
    return out
