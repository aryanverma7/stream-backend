"""Housing.com: refuses plain requests (406), so the hub reads it only through the browser fetcher (flats_browser).
The listings come from the page's own `bulkPropertyDetails` XHR, which the fetcher appends to the page as
hub-xhr script blocks; a page without them (what a real visit in a Chrome window gave, 2026-12-09) falls back to
its ld+json (imports.read_ld_json, also what a page the owner imports is read with): one Listing per project, price
the low end of its range, BHK and area unknown. A project from the XHR becomes one Listing per BHK configuration.
Each project's own page is never visited: a request per project for a BHK list is not worth it."""
from __future__ import annotations

import html as htmllib
import json
import re

from flats.browser import BrowserFetcher, BrowserUnavailable
from flats.models import Listing, Query
from flats.sources import NoAreaPage, area_url, cached_page, ensure_area_url, log, slug, to_int

NAME = "housing"
BROWSER = True
BASE = "https://housing.com"
DELAY = (10.0, 15.0)  # one person reading a results page (task 122)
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


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _has_items(data) -> bool:
    # ponytail: "any non-empty list" guesses that SEARCH_RESULTS holds results; the parser task replaces this
    if isinstance(data, list):
        return bool(data)
    return isinstance(data, dict) and any(_has_items(v) for v in data.values())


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


_RENT_URL = re.compile(r"https://housing\.com/rent/(\d+)-(?:(\d+)-sqft-)?(?:(\d+)-bhk-)?")  # anchored: .match only


def _https(v) -> str | None:
    return v if isinstance(v, str) and v.startswith("https://") else None


_PRICE_TOKEN = re.compile(r"\b\d+(?:\.\d+)?\s*(?:k|lakh|l|bhk|sqft)\b", re.I)
_TITLE_PLACE = re.compile(r"\bfor rent in\s+(.+)", re.I)


def _cap(s: str, n: int = 40) -> str:
    """At most n characters, cut at the last space (a single longer word is cut at n)."""
    s = s.strip()
    return s if len(s) <= n else (s[:n + 1].rsplit(" ", 1)[0] if " " in s[:n + 1] else s[:n]).strip()


def _rent_locality(x: dict, url: str) -> str | None:
    # the title's place ("2 BHK Flat for rent in Jyotipuram"); else the url slug after -on-rent-in- minus the city;
    # else the address, which may be a whole description ("Mahindra Eden Kanakpura Road 48k Include ..."): its first
    # part up to a price/size token. containedInPlace is not used: it is often a project or block ("Block 2").
    m = _TITLE_PLACE.search(str(x.get("name") or ""))
    if not m and "-on-rent-in-" in url:
        slug = url.split("-on-rent-in-", 1)[1].split("?")[0].strip("/").rsplit("-", 1)[0]
        place = slug.replace("-", " ").title()
    else:
        place = m.group(1) if m else _PRICE_TOKEN.split(str(x.get("address") or "").split(",")[0])[0]
    return _cap(place) or None


def _rent_card(x: dict, mode: str, types) -> Listing | None:
    m = _RENT_URL.match(str(x.get("url") or ""))
    if not m or not types(x) & {"Product", "Apartment"}:
        return None
    lid, url = m.group(1), str(x["url"])
    offer = x.get("offers") if isinstance(x.get("offers"), dict) else {}
    seller = offer.get("seller")
    seller = next((s for s in seller if isinstance(s, dict)), {}) if isinstance(seller, list) else \
        seller if isinstance(seller, dict) else {}
    geo = x.get("geo") if isinstance(x.get("geo"), dict) else {}
    try:
        lat, lon = float(geo["latitude"]), float(geo["longitude"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or lat == lon == 0:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        lat = lon = None
    name = str(seller.get("name") or "").strip()
    seller_url = str(seller.get("url") or "")
    seller_url = BASE + seller_url if seller_url.startswith("/") and not seller_url.startswith("//") else seller_url
    return Listing(
        source=NAME, id=lid, mode=mode, url=url, title=str(x.get("name") or ""),
        price=to_int(offer.get("price")), bhk=to_int(m.group(3)), builtup_sqft=to_int(m.group(2)),
        locality=_rent_locality(x, url),
        lat=lat, lon=lon,
        images=list(dict.fromkeys(u for u in (_https(x.get("photo")), _https(x.get("image"))) if u)),
        # never guess owner: only a RealEstateAgent seller is known to be an agent
        posted_by="agent" if "RealEstateAgent" in types(seller) else None,
        description=f"Posted by {name}." if name else "",
        # a seller link off housing.com (or not https) is dropped: a later reveal must only visit Housing
        site_ref={"listing_id": lid, "url": url,
                  **({"seller_url": seller_url} if seller_url.startswith(BASE + "/") else {})},
    )


def _rent_ld(page: str, mode: str) -> list[Listing]:
    """A rent search page's ld+json (seen 2026-12-09, Horamavu): one Product/Apartment block per card whose url is
    https://housing.com/rent/<id>-<sqft>-sqft-<n>-bhk-apartment-on-rent-in-<locality>-bengaluru; ItemList/Breadcrumb/FAQ
    are skipped, and one odd block never drops the rest of the page."""
    from flats.imports import _ld_blocks, _types, _walk  # imports.py imports the sources: read lazily
    out, seen = [], set()
    for block in _ld_blocks(page):
        try:
            doc = json.loads(htmllib.unescape(block.strip()))
        except ValueError:
            continue
        for x in _walk(doc):
            try:
                got = _rent_card(x, mode, _types)
            except Exception as e:
                log.info("flats: housing rent card skipped (%s)", type(e).__name__)
                continue
            if got and got.id not in seen:
                seen.add(got.id)
                out.append(got)
    return out


def parse(page: str, mode: str) -> list[Listing]:
    out = _rent_ld(page, mode)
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


def search_url(q: Query, area: str, page: int) -> str | None:
    """The stored link, else the guess for buy. None for rent: its pages carry an id only Housing's own search box
    gives (/rent/flats-for-rent-in-...-<id>; /in/rent/...-gid/ is a 404, seen 2026-12-19)."""
    city = _CITY.get(q.city.strip().lower(), slug(q.city))
    return area_url(NAME, q.city, area, {"page": page} if page > 1 else {}, q.mode) or (
        f"{BASE}/in/buy/{city}/{slug(area)}-gid/" + (f"?page={page}" if page > 1 else "") if q.mode != "rent" else None)


def _parse_page(url: str, mode: str, seen: dict | None = None):
    def read(body: str) -> list[Listing]:
        from flats.imports import read_ld_json  # imports.py imports the sources: read lazily
        if seen is not None:  # a captured XHR holding some list items: the page has results, its format is the gap
            seen["xhr"] = any(_has_items(_json(m.group(1))) for m in _XHR.finditer(body))
        # a shape this cannot read is an empty page (cached_page logs it, never caches it), never an error
        try:
            return parse(body, mode) or read_ld_json(body, url, mode)
        except Exception as e:
            log.info("flats: housing page %s unreadable (%s)", url.split("?")[0], type(e).__name__)
            return []
    return read


class UnreadableListings(NoAreaPage):
    """The page came back with its listings XHR, in a shape no parser reads: reported like NoAreaPage, worded apart."""


async def fetch(q: Query, area: str, center, http) -> list[Listing]:
    if not isinstance(http, BrowserFetcher):
        raise BrowserUnavailable("Housing.com needs flats_browser (camoufox or nodriver); send its pages by import")
    await ensure_area_url(http, NAME, q.city, area, q.mode)
    if search_url(q, area, 1) is None:
        raise NoAreaPage(f"Housing found no rent page for {area}; "
                         "if Housing has this area, add its link in Settings > Flat finder area links")
    out = []
    for page in range(1, q.max_pages + 1):
        url = search_url(q, area, page)
        seen = {}
        got = await cached_page(http, url, _parse_page(url, q.mode, seen), DELAY)
        if not got:  # no wall and no listings: the area is done
            if seen.get("xhr") and page == 1:
                # ponytail: SEARCH_RESULTS has no parser yet (no real body seen); parse it once the probe saves one
                raise UnreadableListings("Housing listings arrive in a format the hub cannot read yet")
            if page == 1 and area_url(NAME, q.city, area, {}, q.mode) is None:  # the guess: Housing has no such page
                raise NoAreaPage(f"Housing found nothing for {area} (no page there, or no listings); "
                                 "if Housing has this area, add its link in Settings > Flat finder area links")
            break
        out += got
    return out
